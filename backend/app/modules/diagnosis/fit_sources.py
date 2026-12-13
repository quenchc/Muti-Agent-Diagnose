import re
from collections.abc import Iterable
from functools import partial
from uuid import UUID

from sqlalchemy import Date, cast, func, or_, select, tuple_

from app.modules.assets import batch_store, batch_tools
from app.modules.assets.preview import list_asset_versions
from app.modules.assets.quality_admin_models import Snapshot
from app.modules.assets.quality_rule_validation import field_scopes
from app.modules.assets.quality_rules import RULE_VERSION, RULES, fields_for
from app.modules.diagnosis.execution_types import (
    AssetRef,
    CatalogCall,
    PreviewCall,
    QualityCall,
    QualityRef,
    StatisticsCall,
)
from app.modules.diagnosis.fit_types import (
    CandidateSources,
    FitEvidence,
    FitFact,
    FitMetric,
    FitRequirement,
    SolutionFit,
)
from app.modules.diagnosis.lookup import LookupReport, PolicyFinding, SourceProof, policy_targets
from app.modules.diagnosis.progress import ClauseRef
from app.modules.diagnosis.schemas import Card
from app.modules.diagnosis.solution_fit import fact_key, requirements, validate_snapshot
from app.modules.identity.errors import invalid_input, not_found
from app.modules.knowledge import source_selection
from app.modules.knowledge.citations import link
from app.modules.knowledge.service import published_scope
from app.modules.knowledge.source_api import Fact
from app.modules.knowledge.source_models import SourceStatement

SECTION = "solution_fit"
POLARITIES = {
    "支持": "supported",
    "部分支持": "partial",
    "不支持": "unsupported",
    "supported": "supported",
    "partial": "partial",
    "unsupported": "unsupported",
}
POLICY_UNCERTAIN = re.compile(r"草案|示例|拟议|拟定|计划|建议|待核实|待确认|未明确|是否|可能")
ACCESS_ACTION = re.compile(r"查看|查阅|访问|读取|可读|可见|开放|授权|权限|隔离")
ACCESS_RULE = re.compile(
    r"仅|只|必须|须|禁止|不得|限于|限.*可|无权|有权|允许|获准|批准|均可|可以|不可|不能|可查看|可访问|可读取|隔离"
)
ACCESS_AUDIENCE = re.compile(
    r"人员|成员|用户|访客|员工|经理|负责人|管理员|专员|账号|帐户|账户|角色|部门|岗位|团队|经办人|申请人|审批人|授权者|授权人|同事"
)
ACCESS_BOUNDARY = re.compile(
    r"授权|权限|隔离|登录|批准|许可|审批|白名单|公开|对外|对内|访问范围|访问限制|禁止访问|不得访问"
)
REVIEW_ACTION = re.compile(r"审核|审批|审查|评审|复核")
REVIEW_RULE = re.compile(r"应由|须由|须经|需经|必须|不得|通过|批准|确认后|无需|免于|提交|负责")
DETAIL = re.compile(r"明细|详情|逐条|逐记录")
UNCERTAIN = re.compile(
    r"拟\s*(?:不\s*)?支持|计划|尚未|待核实|未明确|可能|\b(?:intended|planned|unconfirmed)\b", re.I
)
SUPPORT_QUALIFIER = re.compile(
    r"(?:不(?:完全|明确)?|未(?:完全)?|无法|不能|部分|仅)\s*支持|\b(?:not|partially|unsupported)\b",
    re.I,
)
TIMES = {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}
HISTORY = {"月": 1, "个月": 1, "年": 12}


def _evidence(
    project_code, system_code, citation, *, statement_id=None, fact_key=None, source_origin=None
):
    if not system_code or citation.get("status") != "verified":
        return None
    return FitEvidence(
        project_code=project_code,
        system_code=system_code,
        statement_id=statement_id,
        fact_key=fact_key,
        source_origin=source_origin,
        **{
            key: citation[key]
            for key in (
                "document_id",
                "version_id",
                "version_no",
                "filename",
                "region_id",
                "start",
                "end",
                "excerpt",
            )
        },
    )


def _interpreted(condition, entry):
    value = entry["value"].strip().casefold()
    excerpt = entry.get("quote_context") or entry["citation"]["excerpt"]
    if not entry["reviewed"] or entry["source_kind"] != "capability" or UNCERTAIN.search(excerpt):
        return "unknown", None
    status = POLARITIES.get(value, "unknown")
    if status == "supported" and SUPPORT_QUALIFIER.search(excerpt):
        return "unknown", None
    if condition in {"update_frequency", "trend_history"} and not SUPPORT_QUALIFIER.search(excerpt):
        metric = re.fullmatch(r"([1-9]\d{0,7})\s*(秒|分钟|小时|天|月|个月|年)", value)
        units, base = (TIMES, "seconds") if condition == "update_frequency" else (HISTORY, "months")
        if metric and metric[2] in units:
            return "supported", FitMetric(amount=int(metric[1]) * units[metric[2]], unit=base)
    return status, None


def _decision_value(decision, condition):
    if decision["state"] != "confirmed":
        return "unknown", None
    values = [_interpreted(condition, item) for item in decision["adopted"]]
    if values and all(value == values[0] for value in values):
        return values[0]
    return "unknown", None


def _today(session):
    return session.scalar(select(cast(func.timezone("Asia/Shanghai", func.now()), Date)))


def collect_candidates(
    session,
    actor_id,
    card: Card,
    passages,
    *,
    target=None,
    retrieved_only=False,
    corpus_id=None,
    input_capture=None,
) -> list[CandidateSources]:
    candidates = {}
    hits = set()
    for row in passages:
        if row["project_code"] not in card.project_codes:
            continue
        if target and (
            row["project_code"] != target.scope.project_code
            or (target.candidate and row.get("system_code") != target.candidate)
        ):
            continue
        proof = _evidence(row["project_code"], row.get("system_code"), row["citation"])
        if proof:
            hits.add((proof.version_id, proof.region_id))
            candidate = candidates.setdefault(
                proof.system_code, CandidateSources(code=proof.system_code, citations=[])
            )
            candidate.citations.append(proof)

    queries = {
        (scope.project_code, fact_key(condition.key, scope)): (condition.key, scope)
        for row in requirements(card)
        for scope in row.scopes
        for condition in row.conditions
    }
    if target:
        selected = (target.scope.project_code, fact_key(target.key, target.scope))
        queries = {selected: queries[selected]} if selected in queries else {}
    if not queries or (retrieved_only and not hits):
        return list(candidates.values())
    day = _today(session)
    statement = source_selection.statement_scope(actor_id, corpus_id=corpus_id)
    columns = statement.selected_columns
    matches = statement.with_only_columns(
        columns.project_code, columns.system_code, SourceStatement.fact_key
    )
    groups = session.execute(
        matches.where(
            tuple_(columns.project_code, SourceStatement.fact_key).in_(list(queries)),
            columns.system_code.is_not(None),
            columns.system_code == target.candidate if target and target.candidate else True,
            SourceStatement.topic == "capability",
            SourceStatement.valid_from <= day,
            or_(SourceStatement.valid_until.is_(None), SourceStatement.valid_until >= day),
        )
        .distinct()
        .order_by(columns.system_code, columns.project_code, SourceStatement.fact_key)
    ).all()
    documents = {}
    for project, system, key in groups:
        condition, scope = queries[(project, key)]
        decision = source_selection.decide(
            session,
            actor_id,
            Fact(project_code=project, system_code=system, topic="capability", fact_key=key),
            day,
            documents=documents,
            exact_system=True,
            corpus_id=corpus_id,
            input_capture=input_capture,
        )
        status, metric = _decision_value(decision, condition)
        picked = decision["adopted"] if status != "unknown" else decision["considered"]
        proofs = [
            proof
            for entry in picked
            if entry["replaced_by"] is None
            and (
                not retrieved_only
                or (entry["citation"]["version_id"], entry["citation"]["region_id"]) in hits
            )
            and (
                proof := _evidence(
                    project,
                    system,
                    entry["citation"],
                    statement_id=entry["id"],
                    fact_key=key,
                    source_origin=entry.get("source_origin"),
                )
            )
            is not None
        ]
        if proofs:
            candidate = candidates.setdefault(system, CandidateSources(code=system, citations=[]))
            candidate.citations.extend(proofs)
            candidate.facts.append(
                FitFact(
                    key=condition,
                    scope=scope,
                    status=status,
                    citations=proofs,
                    metric=metric,
                    conflict=decision["state"] == "conflict",
                )
            )

    return [candidates[code] for code in sorted(candidates)]


def _consider_policy(gap, entry: dict) -> bool:
    if entry["source_kind"] != "policy":
        return True
    value = entry["value"]
    if POLICY_UNCERTAIN.search(entry["quote_context"]):
        return False
    if gap.priority == "review":
        return bool(REVIEW_ACTION.search(value) and REVIEW_RULE.search(value))
    if not (ACCESS_ACTION.search(value) and ACCESS_RULE.search(value)):
        return False
    if DETAIL.search(gap.label) and not DETAIL.search(value):
        return False
    if "客户" in gap.label and "客户" not in value:
        return False
    return bool(ACCESS_AUDIENCE.search(value) or ACCESS_BOUNDARY.search(value))


def collect_policies(
    session,
    actor_id,
    card: Card,
    hits: list[ClauseRef],
    *,
    target=None,
    corpus_id=None,
    input_capture=None,
):
    applicable = {
        (gap.key, gap.scope.project_code, gap.scope.customer_code): gap
        for gap in policy_targets(card)
        if not target or gap == target
    }
    if not applicable:
        return []
    retrieved = {(ref.version_id, ref.region_id) for ref in hits}
    if not target and not retrieved:
        return []
    day, documents = _today(session), {}
    if not target:
        source = source_selection.statement_scope(actor_id, corpus_id=corpus_id)
        matched = set(
            session.execute(
                source.with_only_columns(
                    source.selected_columns.project_code,
                    SourceStatement.fact_key,
                ).where(
                    SourceStatement.topic == "access",
                    SourceStatement.source_kind == "policy",
                    tuple_(SourceStatement.version_id, SourceStatement.region_id).in_(retrieved),
                )
            )
        )
        applicable = {
            key: gap
            for key, gap in applicable.items()
            if (gap.scope.project_code, fact_key(gap.key, gap.scope)) in matched
        }
    findings = []
    for gap in applicable.values():
        decision = source_selection.decide(
            session,
            actor_id,
            Fact(
                project_code=gap.scope.project_code,
                topic="access",
                fact_key=fact_key(gap.key, gap.scope),
            ),
            day,
            documents=documents,
            include_context=True,
            accepts=partial(_consider_policy, gap),
            corpus_id=corpus_id,
            input_capture=input_capture,
        )
        picked = decision["adopted"] if decision["state"] == "confirmed" else decision["considered"]
        policies = [
            entry
            for entry in picked
            if entry["source_kind"] == "policy"
            and entry["replaced_by"] is None
            and entry["citation"]["status"] == "verified"
            and (
                target
                or (entry["citation"]["version_id"], entry["citation"]["region_id"]) in retrieved
            )
        ]
        if not policies:
            continue
        proofs = [
            SourceProof(
                document_id=entry["citation"]["document_id"],
                origin=entry.get("source_origin"),
                citation=entry["citation"],
                ref=ClauseRef(
                    version_id=entry["citation"]["version_id"],
                    region_id=entry["citation"]["region_id"],
                ),
            )
            for entry in policies
        ]
        status = {"confirmed": "verified", "conflict": "conflict"}.get(decision["state"], "unknown")
        findings.append(
            PolicyFinding(
                key=gap.key,
                scope=gap.scope,
                status=status,
                proofs=proofs,
                value=policies[0]["value"] if status == "verified" else None,
            )
        )
    return findings


def require_fit_access(session, actor_id, fit: SolutionFit, projects: Iterable[str]):
    refs = list(fit.evidence.values())
    if not refs:
        return {}
    scope = published_scope(actor_id, current=False).subquery()
    current = {
        (row.version_id, row.id): row
        for row in session.execute(
            select(scope).where(
                scope.c.project_code.in_(projects),
                tuple_(scope.c.version_id, scope.c.id).in_(
                    {(ref.version_id, ref.region_id) for ref in refs}
                ),
            )
        )
    }
    for ref in refs:
        row = current.get((ref.version_id, ref.region_id))
        if (
            row is None
            or row.project_code != ref.project_code
            or row.system_code != ref.system_code
            or row.document_id != ref.document_id
            or row.version_no != ref.version_no
            or row.filename != ref.filename
            or (ref.source_origin is not None and row.source_origin != ref.source_origin)
            or not 0 <= ref.start < ref.end <= len(row.text)
            or row.text[ref.start : ref.end] != ref.excerpt
        ):
            raise not_found()
    return current


def _lookup_findings(lookup):
    findings = [(policy.target, policy.finding) for policy in lookup.verified_policies]
    findings.extend(
        (step.target, finding) for step in lookup.history for finding in (step.before, step.after)
    )
    return findings


def lookup_clause_links(session, actor_id, lookup, projects):
    scoped_refs = [
        (target, ref)
        for target, finding in _lookup_findings(lookup)
        for ref in finding.evidence
        if isinstance(ref, ClauseRef)
    ]
    scoped_refs.extend((step.target, ref) for step in lookup.history for ref in step.inspected)
    if not scoped_refs:
        return {}
    keys = {(ref.version_id, ref.region_id) for _, ref in scoped_refs}
    scope = published_scope(actor_id, current=False).subquery()
    visible = {
        (row.version_id, row.id): row
        for row in session.execute(
            select(scope).where(
                scope.c.project_code.in_(projects),
                tuple_(scope.c.version_id, scope.c.id).in_(keys),
            )
        )
    }
    if any(
        (row := visible.get((ref.version_id, ref.region_id))) is None
        or (target.scope and target.scope.project_code != row.project_code)
        for target, ref in scoped_refs
    ):
        raise not_found()
    return {
        f"{version}:{region}": {
            "label": f"{row.filename} · V{row.version_no} · {region}",
            "url": link(row._mapping),
        }
        for (version, region), row in visible.items()
    }


def require_lookup_access(
    session, actor_id, lookup: LookupReport, projects: Iterable[str], *, batch_id=None
):
    lookup_clause_links(session, actor_id, lookup, projects)
    assets = [
        (target.asset_call, finding, ref)
        for target, finding in _lookup_findings(lookup)
        for ref in finding.evidence
        if isinstance(ref, (AssetRef, QualityRef))
    ]
    if not assets:
        return
    manifest = (
        batch_store.read_manifest(session, actor_id, projects, batch_id) if batch_id else None
    )
    catalog = {}
    for call, finding, ref in assets:
        if isinstance(ref, QualityRef):
            if not isinstance(call, QualityCall) or call.rule_id != "unique" or not manifest:
                raise not_found()
            checks = batch_tools.checks
            record = session.scalar(
                select(checks.c.evidence).where(
                    checks.c.id == ref.check_id,
                    checks.c.requirement_version_id == lookup.requirement_version_id,
                )
            )
            asset = manifest["assets"].get(call.asset)
            if (
                not record
                or not asset
                or record.get("asset_code") != call.asset
                or record.get("asset_version") != asset["version"]
                or record.get("rule_id") != call.rule_id
                or record.get("rule_version") != RULE_VERSION
            ):
                raise not_found()
            batch_tools.require_batch_fields(
                session,
                actor_id,
                manifest,
                {call.asset: [*fields_for(RULES[call.asset][call.rule_id]), "project_id"]},
            )
            continue
        if (
            not isinstance(call, (CatalogCall, PreviewCall, StatisticsCall))
            or ref.project_code not in projects
            or ref.row_ref is not None
        ):
            raise not_found()
        if ref.project_code not in catalog:
            catalog[ref.project_code] = {
                entry["asset_code"]: entry["versions"]
                for entry in list_asset_versions(
                    session,
                    actor_id,
                    ref.project_code,
                    allow_quality_only=bool(manifest and manifest["kind"] == "anomaly"),
                )
            }
        if ref.asset_version not in catalog[ref.project_code].get(ref.asset, ()):
            raise not_found()
        if (
            manifest
            and (manifest["assets"].get(ref.asset) or {}).get("version") != ref.asset_version
        ):
            raise not_found()
        if isinstance(call, PreviewCall):
            snapshot = Snapshot(version=ref.asset_version, project_codes=[ref.project_code])
            allowed = field_scopes(session, actor_id, ref.asset, snapshot)[0].active
            if (
                not manifest
                or call.asset != ref.asset
                or call.project_code != ref.project_code
                or not finding.asset_fields
                or not set(finding.asset_fields) <= allowed
            ):
                raise not_found()
        if isinstance(call, StatisticsCall):
            if not manifest or not manifest["delivery_batch_id"] or ref.asset != "milestone":
                raise not_found()
            batch_tools.require_batch_fields(
                session, actor_id, manifest, batch_tools.statistics_fields(manifest)
            )


def check_report_lookup(session, actor_id, sections, version_id, projects, *, batch_id=None):
    try:
        lookup = LookupReport.model_validate(sections["targeted_lookup"])
    except ValueError as exc:
        raise invalid_input("定向补查报告章节格式无效") from exc
    if lookup.requirement_version_id != version_id:
        raise invalid_input("定向补查章节与报告的需求版本不一致")
    require_lookup_access(session, actor_id, lookup, projects, batch_id=batch_id)


def _check_provenance(session, fit, current):
    judgments = [
        (condition.key, entry)
        for row in fit.rows
        for cell in row.cells.values()
        for condition in cell.conditions
        for entry in condition.scopes
        if entry.status != "unknown"
    ]
    ids = {fit.evidence[ref].statement_id for _, entry in judgments for ref in entry.evidence}
    statements = (
        {
            statement.id: statement
            for statement in session.scalars(
                select(SourceStatement).where(SourceStatement.id.in_(ids))
            )
        }
        if ids
        else {}
    )
    for condition, entry in judgments:
        for ref in entry.evidence:
            proof = fit.evidence[ref]
            statement = statements.get(proof.statement_id)
            if (
                statement is None
                or statement.fact_key != proof.fact_key
                or statement.topic != "capability"
                or (statement.version_id, statement.region_id)
                != (proof.version_id, proof.region_id)
            ):
                raise invalid_input("方案适配判断须引用对应条件及范围的能力声明")
            text = current[(proof.version_id, proof.region_id)].text
            start, end = statement.quote_start, statement.quote_start + len(statement.quote)
            if text[start:end] != statement.quote or not proof.start <= start < end <= proof.end:
                raise invalid_input("方案适配依据须覆盖登记的原文摘录")
            left, right = source_selection.statement_context(text, start, end)
            status, metric = _interpreted(
                condition,
                {
                    "value": statement.value,
                    "reviewed": statement.reviewed,
                    "source_kind": statement.source_kind,
                    "quote_context": text[left:right],
                },
            )
            if status != (entry.fact_status or entry.status) or metric != entry.metric:
                raise invalid_input("方案适配结论与所引用的能力声明不一致")


def check_report_fit(
    session, actor_id, sections: dict, version_id: UUID, projects: Iterable[str], *, card=None
):
    if SECTION not in sections:
        return
    try:
        fit = SolutionFit.model_validate(sections[SECTION])
        validate_snapshot(fit)
    except ValueError as exc:
        raise invalid_input("方案适配报告章节格式无效") from exc
    if fit.requirement_version_id != version_id:
        raise invalid_input("方案适配章节与报告的需求版本不一致")
    if card is not None and [
        FitRequirement.model_validate(row.model_dump(exclude={"cells"})) for row in fit.rows
    ] != requirements(card):
        raise invalid_input("方案适配章节与需求卡确认的条件或适用范围不一致")
    current = require_fit_access(session, actor_id, fit, projects)
    if card is not None:
        _check_provenance(session, fit, current)
