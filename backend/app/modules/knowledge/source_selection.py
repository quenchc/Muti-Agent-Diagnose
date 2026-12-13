import re
from datetime import date
from types import SimpleNamespace
from unicodedata import normalize

from sqlalchemy import Text, column, or_, select, table

from app.modules.identity.access import project_scope
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.knowledge.citations import MAX_EXCERPT, DocumentCitations
from app.modules.knowledge.service import get_version, published_scope
from app.modules.knowledge.source_models import SourceRule, SourceStatement

DEFAULTS = {"capability": ["capability"], "field": ["catalog"], "access": ["policy"]}
DEFAULT_VERSION = "source-map-v1"
SENTENCE_BOUNDARY = re.compile(r"[。！？!?；;\n]|\.(?=\s|$)")
SINGLE_SOURCE_GUARDRAIL = "该说法在核实前不能用于认定必需条件满足、降低风险或跳过审核。"

asset_project_table = table(
    "asset_project",
    column("project_id", Text),
    column("project_type", Text),
    column("region", Text),
)


def statement_context(text: str, start: int, end: int) -> tuple[int, int]:
    left = max(
        (boundary.end() for boundary in SENTENCE_BOUNDARY.finditer(text, 0, start)), default=0
    )
    right = SENTENCE_BOUNDARY.search(text, end - 1)
    return left, right.end() if right else len(text)


def projects_for(session, actor_id):
    return {row.project_code for row in session.execute(project_scope(actor_id))}


def project_attributes(session, project_codes=None) -> dict[str, dict[str, str]]:
    query = select(
        asset_project_table.c.project_id,
        asset_project_table.c.project_type,
        asset_project_table.c.region,
    )
    if project_codes is not None:
        codes = list(project_codes)
        if not codes:
            return {}
        query = query.where(asset_project_table.c.project_id.in_(codes))
    return {
        row.project_id: {"project_type": row.project_type, "region": row.region}
        for row in session.execute(query)
    }


def applies(config, project, day, *, project_meta=None, fact_key=None):
    if config["valid_from"] > day:
        return False
    if config["valid_until"] is not None and day > config["valid_until"]:
        return False
    fact_keys = config.get("fact_keys") or []
    if fact_keys and fact_key is not None and fact_key not in fact_keys:
        return False
    codes = config.get("project_codes") or []
    if codes and project not in codes:
        return False
    if project in (config.get("exclude_project_codes") or []):
        return False
    meta = project_meta or {}
    types = config.get("project_types") or []
    if types and meta.get("project_type") not in types:
        return False
    excluded_types = config.get("exclude_project_types") or []
    if excluded_types and meta.get("project_type") in excluded_types:
        return False
    regions = config.get("regions") or []
    if regions and meta.get("region") not in regions:
        return False
    excluded_regions = config.get("exclude_regions") or []
    if excluded_regions and meta.get("region") in excluded_regions:
        return False
    return True


def statement_scope(actor_id, *, current=True, corpus_id=None):
    sources = published_scope(actor_id, current=current, corpus_id=corpus_id).subquery()
    return select(
        SourceStatement, sources.c.project_code, sources.c.system_code, sources.c.text
    ).join(
        sources,
        (sources.c.version_id == SourceStatement.version_id)
        & (sources.c.id == SourceStatement.region_id),
    )


def add_statement(session, actor_id, version_id, data):
    source = get_version(session, actor_id, version_id, write=True)
    documents = DocumentCitations(session, actor_id, version_id)
    region = documents.published.get(data.region_id)
    if region is None or source.state.current_version_no != source.original.version_no:
        raise not_found()
    quote, value = data.quote.strip(), data.value.strip()
    if not quote or not value or value not in quote:
        raise invalid_input("具体说法应摘自所登记的原文")
    text = region["text"]
    start = data.quote_start if data.quote_start is not None else text.find(quote)
    if start < 0 or text[start : start + len(quote)] != quote:
        raise invalid_input("摘录与已发布的来源条款不符")
    if data.quote_start is None and text.find(quote, start + 1) != -1:
        raise invalid_input("摘录在条款中重复，请指定起始位置")
    if data.replaces:
        old = session.execute(
            statement_scope(actor_id, current=False).where(SourceStatement.id == data.replaces)
        ).one_or_none()
        if (
            old is None
            or old.project_code != source.document.project_code
            or old.system_code != source.version.system_code
            or (old[0].topic, old[0].fact_key, old[0].source_kind)
            != (data.topic, data.fact_key, data.source_kind)
            or old[0].valid_from > data.valid_from
        ):
            raise invalid_input("替代关系应指向可读、同事项、同来源类型及相同适用范围的声明")
    values = data.model_dump(exclude={"quote_start", "quote", "value"})
    statement = SourceStatement(
        version_id=version_id,
        registered_by=actor_id,
        quote_start=start,
        quote=quote,
        value=value,
        **values,
    )
    session.add(statement)
    session.flush()
    record(
        session,
        actor_id,
        "knowledge.source.register",
        "knowledge_source_statement",
        statement.id,
        "核实来源说明及适用期间",
    )
    return {
        "id": statement.id,
        "version_id": version_id,
        "region_id": data.region_id,
        "quote_start": start,
        "source_kind": data.source_kind,
    }


def unsuperseded_rules(rows, project, day, *, project_meta=None, fact_key=None):
    rules = [
        rule
        for rule in rows
        if applies(rule.config, project, day, project_meta=project_meta, fact_key=fact_key)
    ]
    superseded = {rule.config["replaces"] for rule in rules if rule.config.get("replaces")}
    return [rule for rule in rules if str(rule.id) not in superseded]


def active_rules(rows, project, day, *, project_meta=None, fact_key=None):
    rules = unsuperseded_rules(rows, project, day, project_meta=project_meta, fact_key=fact_key)
    if not rules:
        return []
    priority = min(rule.config["priority"] for rule in rules)
    return [rule for rule in rules if rule.config["priority"] == priority]


def _rule_ranks(session, topic, project, day, proposal, *, project_meta=None, fact_key=None):
    rules = list(
        session.scalars(
            select(SourceRule)
            .where(
                SourceRule.topic == topic,
                SourceRule.published_at.is_not(None),
            )
            .order_by(SourceRule.version_no)
        )
    )
    if proposal is not None and proposal.topic == topic:
        rules.append(proposal)
    meta = (
        project_meta
        if project_meta is not None
        else project_attributes(session, [project]).get(project)
    )
    active = active_rules(rules, project, day, project_meta=meta, fact_key=fact_key)
    if not active:
        ranks = {kind: i for i, kind in enumerate(DEFAULTS.get(topic, []))}
        return ranks, [DEFAULT_VERSION] if ranks else []
    ranks = {}
    for rule in active:
        for index, kind in enumerate(rule.config["order"]):
            ranks[kind] = min(index, ranks.get(kind, index))
    return ranks, [
        {
            "id": rule.id,
            "topic": rule.topic,
            "version_no": rule.version_no,
            "reason": rule.config.get("reason", ""),
            "published_by": rule.published_by,
            "published_at": rule.published_at,
        }
        for rule in active
    ]


def _single_source_claim(fact, item) -> dict:
    citation = item["citation"]
    basis = {
        "capability": "需核对目标系统版本的已审核能力说明",
        "field": "需核对当前已发布的资产数据目录",
        "access": "需核对当前生效的授权与访问制度",
    }.get(fact.topic, "需核对当前有效业务约定或权威资料")
    return {
        "status": "needs_verification",
        "status_label": "待核实",
        "statement": item["value"],
        "presentation": f"该资料记载：{item['value']}",
        "document_version": citation.get("version_no"),
        "version_id": citation.get("version_id"),
        "filename": citation.get("filename"),
        "location": {
            "region_id": citation.get("region_id"),
            "start": citation.get("start"),
            "end": citation.get("end"),
            "excerpt": citation.get("excerpt"),
            "read_url": citation.get("read_url"),
        },
        "applicable_scope": {
            "project_code": item["project_code"],
            "system_code": item["system_code"],
            "valid_from": item["valid_from"],
            "valid_until": item["valid_until"],
        },
        "verification_basis": basis,
        "verifier": None,
        "verifier_status": "unknown",
        "verifier_label": "核实人未知",
        "guardrails": SINGLE_SOURCE_GUARDRAIL,
    }


def decide(
    session,
    actor_id,
    fact,
    as_of: date,
    *,
    proposal=None,
    documents=None,
    exact_system=False,
    include_context=False,
    accepts=None,
    project_meta=None,
    corpus_id=None,
    input_capture=None,
):
    documents = {} if documents is None else documents
    stmt = statement_scope(actor_id, corpus_id=corpus_id)
    source = stmt.selected_columns
    system = source.system_code.is_(None)
    if fact.system_code:
        named = source.system_code == fact.system_code.lower()
        system = named if exact_system else or_(system, named)
    rows = list(
        session.execute(
            stmt.where(
                source.project_code == fact.project_code,
                system,
                SourceStatement.topic == fact.topic,
                SourceStatement.fact_key == fact.fact_key,
                SourceStatement.valid_from <= as_of,
                or_(SourceStatement.valid_until.is_(None), SourceStatement.valid_until >= as_of),
            ).order_by(SourceStatement.id)
        )
    )
    ranks, rule_versions = _rule_ranks(
        session,
        fact.topic,
        fact.project_code,
        as_of.isoformat(),
        proposal,
        project_meta=project_meta,
        fact_key=fact.fact_key,
    )

    considered, superseded = [], {}
    for item, project, code, _ in rows:
        if item.version_id not in documents:
            documents[item.version_id] = DocumentCitations(
                session, actor_id, item.version_id, corpus_id=corpus_id
            )
        document = documents[item.version_id]
        start, end = item.quote_start, item.quote_start + len(item.quote)
        extra = {}
        if exact_system or include_context:
            region = document.published.get(item.region_id)
            if region is None:
                raise not_found()
            text = region["text"]
            left, right = statement_context(text, start, end)
            if input_capture is not None:
                input_capture.append(
                    {
                        "version_id": item.version_id,
                        "region_id": item.region_id,
                        "start": left,
                        "end": right,
                        "excerpt": text[left:right],
                    }
                )
            extra["quote_context"] = text[left:right]
            extra["source_origin"] = region["source_origin"]
            if right - left <= MAX_EXCERPT:
                start, end = left, right
        citation = document.cite(item.region_id, start, end)
        entry = {
            "id": item.id,
            "source_kind": item.source_kind,
            "value": item.value,
            "citation": citation,
            "project_code": project,
            "system_code": code,
            "valid_from": item.valid_from,
            "valid_until": item.valid_until,
            "reviewed": item.reviewed,
            **extra,
        }
        if accepts is not None and not accepts(entry):
            continue
        considered.append(entry)
        if item.replaces is not None and (item.source_kind != "capability" or item.reviewed):
            superseded[item.replaces] = item.id
    for entry in considered:
        entry["replaced_by"] = superseded.get(entry["id"])
    applicable = [item for item in considered if item["replaced_by"] is None]
    ranked = [
        item
        for item in applicable
        if item["source_kind"] in ranks
        and item["source_kind"] != "historical_report"
        and (item["source_kind"] != "capability" or item["reviewed"])
    ]
    adopted = []
    unverified_claim = None
    if ranked:
        top = min(ranks[item["source_kind"]] for item in ranked)
        preferred = [item for item in ranked if ranks[item["source_kind"]] == top]
        if _different(preferred):
            state, reason = "conflict", "同级适用来源记载矛盾，需人工核实"
        else:
            adopted = [item for item in preferred if item["citation"]["status"] == "verified"]
            if adopted:
                state, reason = "confirmed", "依据当前适用的来源规则和明确替代关系采用已核实出处"
            else:
                state, reason = "needs_verification", "优先资料的出处仍待核实"
    elif _different(applicable):
        state, reason = "conflict", "现有资料记载矛盾，缺少可消解冲突的适用规则"
    elif applicable:
        state = "needs_verification"
        reason = "未配置适用来源规则，该资料记载需人工核实，核实前不能作为确定结论"
        if len(applicable) == 1:
            unverified_claim = _single_source_claim(fact, applicable[0])
    else:
        state, reason = "no_result", "当前范围无适用的已发布来源"

    return {
        "fact_key": fact.fact_key,
        "topic": fact.topic,
        "project_code": fact.project_code,
        "state": state,
        "reason": reason,
        "requires_review": state != "confirmed",
        "verification_target": {
            "capability": "适用系统的负责人或该系统已审核的能力说明",
            "field": "数据负责人或当前已发布的数据目录",
            "access": "权限规则负责人或当前生效的制度和权限规则",
        }.get(fact.topic, "当前有效业务约定或权威资料（核实人未知）")
        if state != "confirmed"
        else None,
        "unverified_claim": unverified_claim,
        "rule_versions": rule_versions,
        "adopted": adopted,
        "considered": considered,
    }


def resolve_project_sources(
    session, actor_id, project_codes, as_of: date, *, corpus_id=None
) -> list[dict]:
    """Resolve every readable source statement within authorized project scope for a report."""
    allowed = projects_for(session, actor_id)
    scoped_projects = [code for code in project_codes if code in allowed]
    if not scoped_projects:
        return []
    stmt = statement_scope(actor_id, corpus_id=corpus_id)
    cols = stmt.selected_columns
    pairs = list(
        session.execute(
            stmt.with_only_columns(
                cols.project_code,
                SourceStatement.topic,
                SourceStatement.fact_key,
            )
            .where(
                cols.project_code.in_(scoped_projects),
                SourceStatement.valid_from <= as_of,
                or_(SourceStatement.valid_until.is_(None), SourceStatement.valid_until >= as_of),
            )
            .distinct()
            .order_by(cols.project_code, SourceStatement.topic, SourceStatement.fact_key)
        )
    )
    if not pairs:
        return []
    meta_by_project = project_attributes(session, scoped_projects)
    documents = {}
    return [
        decide(
            session,
            actor_id,
            SimpleNamespace(
                project_code=project_code,
                topic=topic,
                fact_key=fact_key,
                system_code=None,
            ),
            as_of,
            documents=documents,
            project_meta=meta_by_project.get(project_code),
            corpus_id=corpus_id,
        )
        for project_code, topic, fact_key in pairs
    ]


def _different(items):
    return (
        len({" ".join(normalize("NFKC", item["value"]).casefold().split()) for item in items}) > 1
    )


def resolve(session, actor_id, data):
    allowed = projects_for(session, actor_id)
    facts = [fact for fact in data.facts if fact.project_code in allowed]
    if not facts:
        raise not_found()
    meta_by_project = project_attributes(session, {fact.project_code for fact in facts})
    documents = {}
    decisions = [
        decide(
            session,
            actor_id,
            fact,
            data.as_of,
            documents=documents,
            project_meta=meta_by_project.get(fact.project_code),
        )
        for fact in facts
    ]
    ids = {item["id"] for decision in decisions for item in decision["considered"]}
    if ids:
        current = {
            row[0].id
            for row in session.execute(statement_scope(actor_id).where(SourceStatement.id.in_(ids)))
        }
        if ids != current:
            raise IdentityError("source_scope_changed", "来源范围已变化，请刷新后重试", 409)
    return {
        "as_of": data.as_of,
        "incomplete_scope": len(facts) != len(data.facts),
        "decisions": decisions,
    }
