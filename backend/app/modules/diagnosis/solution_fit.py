import re
from collections import defaultdict
from collections.abc import Iterable
from hashlib import sha256
from uuid import UUID

from app.modules.diagnosis.fit_types import (
    DIMENSIONS,
    CandidateSources,
    Concept,
    Condition,
    ConditionAssessment,
    Dimension,
    FitCandidate,
    FitCell,
    FitFact,
    FitGap,
    FitReference,
    FitRequirement,
    FitRow,
    FitScope,
    FitStatus,
    ReuseSuggestion,
    ScopeAssessment,
    SolutionFit,
    Strength,
    independent_source_count,
)
from app.modules.diagnosis.schemas import Card

CAPABILITIES = {
    "cross_project_summary": ("跨项目汇总", "跨项目进度与延期汇总", r"汇总|跨项目.{0,8}进度"),
    "research_tasks": ("研发任务", "研发任务展示", r"研发任务|研发工单"),
    "production_batches": ("生产批次", "生产批次展示", r"生产批次|生产批号"),
    "quality_records": ("质量记录", "质量记录展示", r"质量记录|质量状态|放行状态"),
    "project_filter": (
        "权限隔离",
        "按查看人过滤授权项目",
        r"授权项目|项目级.{0,6}过滤|逐人.{0,6}过滤|有权.{0,8}项目",
    ),
    "summary_project_filter": ("权限隔离", "汇总时按查看人过滤授权项目", r"$^"),
    "customer_isolation": ("权限隔离", "客户间隔离", r"客户.{0,5}隔离|隔离.{0,5}客户"),
    "summary_customer_isolation": ("权限隔离", "汇总时隔离不同客户", r"$^"),
    "integration": ("系统集成", "系统集成", r"系统集成|系统对接|接口对接"),
    "update_frequency": ("跨项目汇总", "更新频率", r"更新频率|更新时效|更新及时"),
    "trend_history": ("跨项目汇总", "历史趋势", r"历史趋势|趋势历史|趋势周期|长期趋势"),
}
CATEGORIES = {
    "research": "research_tasks",
    "production": "production_batches",
    "quality": "quality_records",
}
QUESTIONS = {
    "跨项目汇总": "是否需要跨项目汇总进度或延期数量？",
    "研发任务": "是否需要展示研发任务或研发工单？",
    "生产批次": "是否需要展示生产批次？",
    "质量记录": "是否需要展示质量记录或状态？",
    "权限隔离": "有哪些需要验证的按查看人、项目或客户隔离条件？",
    "系统集成": "是否需要对接现有系统或接口？",
}
CONDITION_ALIASES = {
    "cross_project_summary": (
        r"(?:跨项目)?(?:进度汇总|进度与延期汇总|延期汇总|汇总进度|汇总延期(?:数量)?|进度展示)"
    ),
    "research_tasks": r"(?:展示|查看)?(?:研发任务|研发工单)(?:展示)?",
    "production_batches": r"(?:展示|查看)?生产批次(?:展示)?",
    "quality_records": r"(?:展示|查看)?(?:质量记录|质量状态)(?:展示)?",
    "project_filter": (
        r"按(?:当前)?查看人过滤授权项目|项目级(?:权限)?过滤|逐人(?:权限)?过滤|"
        r"(?:只|仅)(?:统计|展示|显示)(?:当前)?查看人(?:已获授权|有权访问)的?项目"
    ),
    "customer_isolation": r"(?:实行|实现|支持)?(?:客户间?隔离|隔离不同客户)",
    "integration": r"系统集成|系统对接|接口对接",
    "update_frequency": r"更新频率|更新时效|更新及时|更新更及时",
    "trend_history": r"历史趋势|趋势历史|趋势周期|长期趋势|更长时间的趋势",
}
FILTERED_SUMMARY = re.compile(
    r"(?:只|仅)汇总(?:当前)?查看人(?:已|所)?(?:获(?:得)?授权|有权访问)的?项目"
    r"(?:的?(?:进度|延期数量|延期进度|延期))?"
)
CLAUSE_SEPARATOR = re.compile(
    r"[，,。；;\n]|并且|以及|同时|还需|而且|且|并(?=按|仅|展示|发送|支持|允许|保留|能|可)"
)
QUALITY_OPERATIONS = {
    "read_summary": "只读质量摘要",
    "copy_detail": "复制质量记录明细",
    "write_back": "写回质量原记录",
    "replace": "替代质量原记录",
}
METRIC_ADVANTAGES = {
    "update_frequency": ("seconds", -1, "更新间隔较短"),
    "trend_history": ("months", 1, "可查询趋势期间较长"),
}


def _condition(key):
    dimension, label, _ = CAPABILITIES[key]
    return Condition(key=key, label=label, dimension=dimension)


def _exact(text, dimension):
    digest = sha256(" ".join(text.split()).encode()).hexdigest()[:20]
    return Condition(key=f"requirement-{digest}", label=text, dimension=dimension)


def _item_conditions(item):
    pieces = [part.strip() for part in CLAUSE_SEPARATOR.split(item.text) if part.strip()]
    matched = []
    for part in pieces or [item.text]:
        if FILTERED_SUMMARY.fullmatch(part):
            matched.extend(
                (_condition("cross_project_summary"), _condition("summary_project_filter"))
            )
            continue
        key = next(
            (key for key, pattern in CONDITION_ALIASES.items() if re.fullmatch(pattern, part)), None
        )
        if key:
            matched.append(_condition(key))
        else:
            route = next(
                (
                    dimension
                    for dimension, _, pattern in CAPABILITIES.values()
                    if re.search(pattern, part)
                ),
                "其他已确认需求",
            )
            matched.append(_exact(part, item.fit_dimension or route))
    primary = item.fit_dimension or next(
        (part.dimension for part in matched if part.dimension != "权限隔离"), matched[0].dimension
    )
    if any(part.key == "cross_project_summary" for part in matched):
        matched = [
            _condition(f"summary_{part.key}")
            if part.key in {"project_filter", "customer_isolation"}
            else part
            for part in matched
        ]
    matched.extend(_exact(f"使用资产或字段 {asset}", primary) for asset in item.assets if asset)
    return primary, list({part.key: part for part in matched}.values())


def _scopes(projects, customers):
    return [
        FitScope(project_code=project, customer_code=customer)
        for project in sorted(set(projects))
        for customer in (sorted(set(customers)) or [None])
    ]


def requirements(card: Card) -> list[FitRequirement]:
    rows = []
    full_scope = _scopes(card.project_codes, card.customer_codes)

    def add(text, priority, conditions, dimension, scopes, min_sources=1):
        rows.append(
            FitRequirement(
                number=f"R-{len(rows) + 1:02}",
                text=text,
                priority=priority,
                dimension=dimension,
                conditions=conditions,
                scopes=scopes,
                min_sources=min_sources,
            )
        )

    for item in card.items:
        if not item.text or not item.priority:
            continue
        primary, conditions = _item_conditions(item)
        add(item.text, item.priority, conditions, primary, full_scope, item.min_sources)
    for row in card.audiences:
        if not row.priority or not (row.scope or row.grain):
            continue
        grain = {"summary": "汇总", "project_detail": "逐项目明细", "record_detail": "逐记录明细"}
        text = " · ".join(
            part for part in (row.audience, row.scope, grain.get(row.grain, "")) if part
        )
        projects = set(row.project_codes or card.project_codes) & set(card.project_codes)
        row_scope = _scopes(projects, row.customer_codes or card.customer_codes)
        add(text, row.priority, [_exact(text, "权限隔离")], "权限隔离", row_scope)
    covered = {part.key for row in rows if row.priority == "required" for part in row.conditions}
    categories = [
        CATEGORIES[key] for key in dict.fromkeys(card.data_categories) if key in CATEGORIES
    ]
    if card.across_projects:
        categories.insert(0, "cross_project_summary")
    for key in categories:
        condition = _condition(key)
        if key not in covered:
            add(condition.label, "required", [condition], condition.dimension, full_scope)
    if "quality" in card.data_categories:
        quality = card.quality
        conditions = [
            Condition(
                key=f"quality_{operation}",
                label=QUALITY_OPERATIONS[operation],
                dimension="质量记录",
            )
            for operation in dict.fromkeys(quality.operations)
            if operation in QUALITY_OPERATIONS
        ]
        if "other" in quality.operations:
            conditions.append(_exact(quality.other or "核实其他质量用途", "质量记录"))
        if quality.authoritative_system:
            conditions.append(
                _exact(f"质量记录权威系统为{quality.authoritative_system}", "质量记录")
            )
        if conditions:
            add("质量数据用途与权威记录系统", "required", conditions, "质量记录", full_scope)
    return rows


def fact_key(key: str, scope: FitScope) -> str:
    customer = scope.customer_code
    if customer is None:
        return key
    if not customer.startswith("h-") and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,23}", customer):
        return f"{key}.customer.{customer}"
    return f"{key}.customer.h-{sha256(customer.encode()).hexdigest()[:16]}"


def _aggregate(statuses: Iterable[FitStatus]) -> FitStatus:
    values = set(statuses)
    if len(values) == 1:
        return values.pop()
    if "supported" in values or "partial" in values:
        return "partial"
    return "unknown"


def _scope_key(scope):
    return scope.project_code, scope.customer_code


def _scoped(condition, scope, facts, min_sources):
    matching = facts.get((condition.key, _scope_key(scope)), [])
    statuses = {entry.status for entry in matching if entry.citations}
    conflict = len(statuses) > 1 or any(entry.conflict for entry in matching)
    status = next(iter(statuses)) if len(statuses) == 1 and not conflict else "unknown"
    count = (
        independent_source_count(
            (proof.document_id, proof.source_origin)
            for fact in matching
            for proof in fact.citations
        )
        if status != "unknown"
        else 0
    )
    metrics = {
        (entry.metric.amount, entry.metric.unit): entry.metric for entry in matching if entry.metric
    }
    metric = next(iter(metrics.values())) if status == "supported" and len(metrics) == 1 else None
    return ScopeAssessment(
        scope=scope,
        status="partial" if status == "supported" and count < min_sources else status,
        evidence=list(dict.fromkeys(proof.key for fact in matching for proof in fact.citations)),
        metric=metric,
        fact_status=status if status == "supported" and count < min_sources else None,
        source_count=count,
        conflict=conflict,
    )


def _cell(row, facts):
    conditions = []
    for condition in row.conditions:
        scopes = [_scoped(condition, scope, facts, row.min_sources) for scope in row.scopes]
        conditions.append(
            ConditionAssessment(
                **condition.model_dump(),
                scopes=scopes,
                status=_aggregate(scope.status for scope in scopes),
            )
        )
    return FitCell(
        status=_aggregate(condition.status for condition in conditions), conditions=conditions
    )


def _dimensions(card, rows):
    excluded = set(card.fit_exclusions)
    if card.across_projects is False:
        excluded.add("跨项目汇总")
    dimensions = {
        name: Dimension(
            scope="excluded" if name in excluded else "unknown",
            question=None if name in excluded else QUESTIONS[name],
        )
        for name in DIMENSIONS
    }
    for row in rows:
        primary = dimensions.setdefault(row.dimension, Dimension(scope="included"))
        primary.scope, primary.question = "included", None
        primary.requirements.append(row.number)
        for related in {part.dimension for part in row.conditions} - {row.dimension}:
            entry = dimensions.setdefault(related, Dimension(scope="included"))
            entry.scope, entry.question = "included", None
            entry.references.append(
                FitReference(
                    number=row.number,
                    dimension=row.dimension,
                    reason="同时涉及"
                    + "、".join(part.label for part in row.conditions if part.dimension == related),
                )
            )
    return dimensions


def _summary(rows, candidates):
    required = [row.number for row in rows if row.priority == "required"]
    gaps = {}
    recommendations = []
    for code, candidate in candidates.items():
        candidate.direct_reuse = bool(required) and all(
            row.cells[code].status == "supported" for row in rows if row.priority == "required"
        )
        advantages = []
        for row in rows:
            for condition in row.cells[code].conditions:
                if condition.status == "supported":
                    strength = Strength(
                        number=row.number,
                        key=condition.key,
                        label=condition.label,
                        evidence=list(
                            dict.fromkeys(
                                ref for result in condition.scopes for ref in result.evidence
                            )
                        ),
                        measures=condition.scopes
                        if all(result.metric for result in condition.scopes)
                        else [],
                    )
                    candidate.strengths.append(strength)
                    if row.priority == "negotiable":
                        advantages.append(strength)
                if row.priority != "required":
                    continue
                by_status = defaultdict(list)
                for result in condition.scopes:
                    if result.status != "supported":
                        by_status[result.status].append(result)
                if not condition.scopes:
                    by_status["unknown"] = []
                for status, missing in by_status.items():
                    signature = (
                        condition.key,
                        tuple(_scope_key(entry.scope) for entry in missing),
                        status,
                    )
                    gap = gaps.setdefault(
                        signature,
                        FitGap(
                            key=condition.key,
                            label=condition.label,
                            status=status,
                            scopes=[entry.scope for entry in missing],
                            numbers=[],
                            candidates=[],
                            evidence=[],
                        ),
                    )
                    if row.number not in gap.numbers:
                        gap.numbers.append(row.number)
                    if code not in gap.candidates:
                        gap.candidates.append(code)
                    gap.evidence = list(
                        dict.fromkeys(
                            gap.evidence + [ref for entry in missing for ref in entry.evidence]
                        )
                    )
        if candidate.direct_reuse:
            recommendations.append(
                ReuseSuggestion(
                    candidate=code,
                    required=required,
                    advantages=advantages,
                    reason="已有能力依据支持矩阵中的必需项，适用范围以所列项目和证据为准",
                )
            )
    for item in recommendations if len(recommendations) > 1 else ():
        alternatives = [entry for entry in recommendations if entry.candidate != item.candidate]
        preferences = [_advantage(strength, alternatives) for strength in item.advantages]
        distinct = [message for message in dict.fromkeys(preferences) if message]
        if distinct:
            item.reason += "，" + "。".join(distinct)
    return recommendations, list(gaps.values())


def _advantage(strength, alternatives):
    peers = [
        next(
            (
                peer
                for peer in other.advantages
                if (peer.number, peer.key) == (strength.number, strength.key)
            ),
            None,
        )
        for other in alternatives
    ]
    metric_rule = METRIC_ADVANTAGES.get(strength.key)
    if metric_rule and strength.measures:
        unit, direction, description = metric_rule

        def values(entry):
            return (
                {
                    _scope_key(result.scope): result.metric.amount
                    for result in entry.measures
                    if result.metric and result.metric.unit == unit
                }
                if entry
                else {}
            )

        ours = values(strength)
        comparable = [values(peer) for peer in peers]
        if ours and all(set(other) == set(ours) for other in comparable):
            differences = [
                (ours[key] - other[key]) * direction for other in comparable for key in ours
            ]
            if min(differences) >= 0 and max(differences) > 0:
                return f"{description}，适合优先考虑{strength.label}的场景"
    if any(peer is None for peer in peers):
        return f"已核实{strength.label}，适合优先考虑这项条件的场景"
    return None


def _concepts(candidates, gaps, limitations):
    blockers = [gap for gap in gaps if gap.status in {"partial", "unsupported"}]
    blocked = {code for gap in blockers for code in gap.candidates}
    if not candidates or set(candidates) != blocked or limitations:
        return []
    needed = sorted({number for gap in gaps for number in gap.numbers})
    reviews = ["IT 架构评审", "安全合规评审", "数据负责人核验"]
    routes = [
        Concept(
            kind="build",
            requirements=needed,
            reviews=reviews,
            assumptions=["继续核实检索覆盖及企业已有能力，确认这些必需条件仍无法通过复用满足"],
            verifications=["验证拟建方案的必需能力、授权边界及数据来源"],
        )
    ]
    if any(candidate.strengths for candidate in candidates.values()):
        routes[0:0] = [
            Concept(
                kind="combine",
                requirements=needed,
                reviews=reviews,
                assumptions=["已有已核实能力可通过可授权的接口组合"],
                verifications=["核验接口合同、跨系统权限隔离及缺口条件的覆盖"],
            ),
            Concept(
                kind="adapt",
                requirements=needed,
                reviews=reviews,
                assumptions=["已有方案具备可维护的扩展点且得到负责人同意"],
                verifications=["验证改造可补齐编号所列条件，并回归原有业务和权限"],
            ),
        ]
    return routes


def assess(
    card: Card,
    version_id: UUID,
    sources: Iterable[CandidateSources],
    limitations: Iterable[str] = (),
) -> SolutionFit:
    rows = requirements(card)
    candidate_facts: dict[str, dict[tuple, list[FitFact]]] = {}
    evidence, candidates = {}, {}
    for source in sources:
        visible = [
            proof
            for proof in source.citations
            if proof.system_code == source.code and proof.project_code in card.project_codes
        ]
        if not visible:
            continue
        candidate = candidates.setdefault(
            source.code, FitCandidate(direct_reuse=False, sources=[], strengths=[])
        )
        candidate.sources = list(
            dict.fromkeys([*candidate.sources, *(proof.key for proof in visible)])
        )
        evidence.update((proof.key, proof) for proof in visible)
        by_fact = candidate_facts.setdefault(source.code, defaultdict(list))
        for fact in source.facts:
            citations = [
                proof
                for proof in fact.citations
                if proof.system_code == source.code
                and proof.project_code == fact.scope.project_code
                and proof.project_code in card.project_codes
            ]
            evidence.update((proof.key, proof) for proof in citations)
            if citations:
                by_fact[(fact.key, _scope_key(fact.scope))].append(
                    fact.model_copy(update={"citations": citations})
                )
    fitted = [
        FitRow(
            **row.model_dump(),
            cells={code: _cell(row, facts) for code, facts in candidate_facts.items()},
        )
        for row in rows
    ]
    notes = list(dict.fromkeys(limitations))
    if not candidates:
        notes.append("当前可核实资料中尚无候选方案，请补充适用的系统能力材料")
    recommendations, gaps = _summary(fitted, candidates)
    return SolutionFit(
        requirement_version_id=version_id,
        dimensions=_dimensions(card, rows),
        rows=fitted,
        candidates=candidates,
        evidence=evidence,
        recommendations=recommendations,
        gaps=gaps,
        concepts=_concepts(candidates, gaps, notes),
        limitations=notes,
    )


TECHNICAL_REASON = (
    "建议作为技术匹配候选。已核实必需能力，未确认数据落地条件，不能直接复用或据此授权"
)


def technical_suggestions(fit: SolutionFit) -> list[ReuseSuggestion]:
    required = [row for row in fit.rows if row.priority == "required"]
    if not required or not fit.pending_checks:
        return []
    return [
        ReuseSuggestion(
            technical_only=True,
            candidate=code,
            reason=TECHNICAL_REASON,
            required=[row.number for row in required],
            advantages=[],
        )
        for code in fit.candidates
        if all(row.cells[code].status == "supported" for row in required)
        and not any(
            scope.conflict
            for row in fit.rows
            for part in row.cells[code].conditions
            for scope in part.scopes
        )
    ]


def validate_snapshot(fit: SolutionFit) -> None:
    rows = {row.number: row for row in fit.rows}
    codes = set(fit.candidates)
    required = {row.number for row in fit.rows if row.priority == "required"}

    def sources(ids, candidate=None, project=None, expected_fact=None):
        for key in ids:
            proof = fit.evidence.get(key)
            if (
                proof is None
                or proof.key != key
                or (candidate and proof.system_code != candidate)
                or (project and proof.project_code != project)
                or (expected_fact and (proof.fact_key != expected_fact or not proof.statement_id))
            ):
                raise ValueError("方案适配依据与候选或授权项目不一致")

    if len(rows) != len(fit.rows) or any(set(row.cells) != codes for row in fit.rows):
        raise ValueError("方案适配矩阵缺少需求或候选判断")
    for name, dimension in fit.dimensions.items():
        if set(dimension.requirements) != {row.number for row in fit.rows if row.dimension == name}:
            raise ValueError("方案适配主维度与需求编号不一致")
        for ref in dimension.references:
            row = rows.get(ref.number)
            if (
                row is None
                or row.dimension != ref.dimension
                or name == row.dimension
                or not any(condition.dimension == name for condition in row.conditions)
            ):
                raise ValueError("方案适配跨维度引用无效")
    for row in fit.rows:
        if row.dimension not in fit.dimensions or not row.conditions:
            raise ValueError("方案适配需求缺少主维度或待验证条件")
        for code, cell in row.cells.items():
            if [part.key for part in cell.conditions] != [part.key for part in row.conditions]:
                raise ValueError("方案适配判断与确认条件不一致")
            if cell.status != _aggregate(condition.status for condition in cell.conditions):
                raise ValueError("方案适配结论与逐条件判断不一致")
            for condition in cell.conditions:
                if [
                    entry.scope for entry in condition.scopes
                ] != row.scopes or condition.status != _aggregate(
                    entry.status for entry in condition.scopes
                ):
                    raise ValueError("方案适配判断与实际核验范围不一致")
                for entry in condition.scopes:
                    if entry.status != "unknown" and not entry.evidence:
                        raise ValueError("可采信的方案适配判断须有版本依据")
                    expected = (
                        fact_key(condition.key, entry.scope) if entry.status != "unknown" else None
                    )
                    sources(entry.evidence, code, entry.scope.project_code, expected)
                    if row.min_sources == 2 and (entry.fact_status or entry.status) == "supported":
                        count = independent_source_count(
                            (fit.evidence[ref].document_id, fit.evidence[ref].source_origin)
                            for ref in entry.evidence
                        )
                        if count != entry.source_count or (count == 2) != (
                            entry.status == "supported"
                        ):
                            raise ValueError("方案适配结论与独立来源数量不一致")
    for code, candidate in fit.candidates.items():
        if not candidate.sources:
            raise ValueError("候选方案须提供发现依据")
        sources(candidate.sources, code)
        direct = (
            not fit.pending_checks
            and bool(required)
            and all(rows[number].cells[code].status == "supported" for number in required)
        )
        if candidate.direct_reuse != direct:
            raise ValueError("直接复用必须核实全部必需条件")
        for strength in candidate.strengths:
            if strength.number not in rows or not strength.evidence:
                raise ValueError("推荐理由须对应需求和证据")
            sources(strength.evidence, code)
    recommended = {code for code, item in fit.candidates.items() if item.direct_reuse}
    technical = [item for item in fit.recommendations if item.technical_only]
    if technical and technical != technical_suggestions(fit):
        raise ValueError("技术推荐必须保留待核实条件并有完整能力依据")
    if {item.candidate for item in fit.recommendations if not item.technical_only} != recommended:
        raise ValueError("方案推荐与矩阵结论不一致")
    for item in fit.recommendations:
        if set(item.required) != required or any(
            advantage not in fit.candidates[item.candidate].strengths
            for advantage in item.advantages
        ):
            raise ValueError("方案推荐缺少已核实的需求或理由")
    for gap in fit.gaps:
        if not set(gap.numbers) <= rows.keys() or not set(gap.candidates) <= codes:
            raise ValueError("方案适配缺口引用无效")
        sources(gap.evidence)
