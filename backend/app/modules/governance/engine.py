from dataclasses import dataclass
from datetime import date
from uuid import UUID

from app.modules.governance.schemas import (
    LEVEL_ORDER,
    PERMISSIONS_UNCHANGED_NOTE,
    ROLE_LABELS,
    BoundaryExposure,
    DqAnomalyImpact,
    EvidenceRef,
    ExtractedFacts,
    ManualTriageItem,
    QualityAnomalyFact,
    RequirementItemRef,
    ReviewRole,
    ReviewRuleConfig,
    ReviewRuleEvaluation,
    ReviewTriggerAssessment,
    RiskAssessment,
    RiskEvaluationItem,
    RiskLevel,
    RiskRuleConfig,
    RuleScope,
    RuleType,
    RuleVersionRef,
    TriggeredReviewRole,
)

KNOWN_ASSETS = frozenset(
    {
        "project",
        "source_project_mapping",
        "milestone",
        "delivery_history",
        "research_task",
        "production_batch",
        "quality_record",
    }
)
UNMAPPED_TOKENS = frozenset({"unknown", "待确认", "未知", "tbd", "unmapped"})
EXPOSURE_DISCLAIMER = "仅说明方案实施后可能产生的拟议暴露范围，不据此推定已经发生泄露。"


@dataclass(frozen=True)
class PublishedRule:
    id: UUID
    rule_type: RuleType
    rule_code: str
    version_no: int
    name: str
    scope: RuleScope
    config: RiskRuleConfig | ReviewRuleConfig

    def ref(self) -> RuleVersionRef:
        return RuleVersionRef(
            rule_id=self.id,
            rule_type=self.rule_type,
            rule_code=self.rule_code,
            version_no=self.version_no,
            name=self.name,
        )


def rule_applies(scope: RuleScope, facts: ExtractedFacts, as_of: date) -> bool:
    if as_of < scope.valid_from:
        return False
    if scope.valid_until is not None and as_of > scope.valid_until:
        return False
    if scope.project_codes:
        if not facts.project_codes or not set(scope.project_codes).intersection(
            facts.project_codes
        ):
            return False
    if scope.customer_codes:
        if not facts.customer_codes or not set(scope.customer_codes).intersection(
            facts.customer_codes
        ):
            return False
    return True


def _parse_asset_field_token(token: str) -> tuple[str | None, str | None, bool]:
    cleaned = token.strip()
    lowered = cleaned.casefold()
    if not cleaned or lowered in UNMAPPED_TOKENS:
        return None, None, True
    for sep in (".", ":", "/"):
        if sep in cleaned:
            asset_part, field_part = (part.strip() for part in cleaned.split(sep, 1))
            if (
                not asset_part
                or not field_part
                or asset_part.casefold() in UNMAPPED_TOKENS
                or field_part.casefold() in UNMAPPED_TOKENS
            ):
                return None, None, True
            return asset_part, field_part, False
    if cleaned in KNOWN_ASSETS:
        return cleaned, None, False
    return None, cleaned, False


def assess_dq_impact(
    anomalies: list[QualityAnomalyFact], requirement_items: list[RequirementItemRef]
) -> list[DqAnomalyImpact]:
    """Deterministic T-09/T-10 mapping from data quality anomalies to required item impact."""
    required_items = [item for item in requirement_items if item.priority == "required"]
    results: list[DqAnomalyImpact] = []

    for anomaly in anomalies:
        if anomaly.anomaly_count <= 0:
            continue
        anomaly_fields = set(anomaly.fields)
        matched_required: list[str] = []
        unmapped_items: list[str] = []

        if anomaly.field_mapping_missing or not anomaly_fields:
            unmapped_items.append(f"{anomaly.asset}:{anomaly.rule_id}（异常字段映射缺失）")

        if not required_items:
            unmapped_items.append("未提供必须满足需求项的资产与字段清单")
        else:
            for item in required_items:
                if not item.assets:
                    unmapped_items.append(f"{item.number}（未列出所需资产或字段）")
                    continue
                item_matched = False
                item_unmapped = False
                for token in item.assets:
                    asset_part, field_part, is_unmapped = _parse_asset_field_token(token)
                    if is_unmapped:
                        item_unmapped = True
                        continue
                    if asset_part is not None and asset_part != anomaly.asset:
                        continue
                    if field_part is None or field_part in anomaly_fields:
                        item_matched = True
                if item_matched:
                    matched_required.append(item.number)
                elif item_unmapped:
                    unmapped_items.append(f"{item.number}（字段映射缺失）")

        if matched_required:
            impact = "affects_required"
            triggers = True
            explanation = (
                f"资产 {anomaly.asset} 的异常字段（{', '.join(anomaly.fields)}）"
                f"命中必须满足需求项（{', '.join(matched_required)}），必须由数据负责人审核。"
            )
        elif unmapped_items:
            impact = "impact_unknown"
            triggers = True
            explanation = (
                f"无法确定资产 {anomaly.asset} 异常对必须满足需求项的影响"
                f"（{'；'.join(unmapped_items)}），按规则转数据负责人审核，不能默认无影响。"
            )
        else:
            impact = "does_not_affect_required"
            triggers = False
            explanation = (
                f"资产 {anomaly.asset} 的异常字段（{', '.join(anomaly.fields)}）"
                "未命中必须满足需求项（仅涉及可协商项或未引用字段），完整记录于报告中，"
                "不因本项触发数据负责人审核。"
            )

        results.append(
            DqAnomalyImpact(
                asset=anomaly.asset,
                asset_version=anomaly.asset_version,
                rule_id=anomaly.rule_id,
                fields=list(anomaly.fields),
                anomaly_count=anomaly.anomaly_count,
                anomaly_rate=anomaly.anomaly_rate,
                check_id=anomaly.check_id,
                project_codes=list(anomaly.project_codes),
                impact=impact,
                matched_required_items=matched_required,
                unmapped_items=unmapped_items,
                triggers_data_owner=triggers,
                risk_level=None,
                explanation=anomaly.explanation or explanation,
            )
        )
    return results


def _evaluate_identifiability(
    rule: PublishedRule, config: RiskRuleConfig, exposure: BoundaryExposure
) -> RiskEvaluationItem:
    boundary_label = "跨客户看板" if exposure.scope_kind == "cross_customer" else "同客户跨项目看板"
    if exposure.authorization_status == "authorized_within_scope":
        return RiskEvaluationItem(
            rule_id=rule.id,
            rule_code=rule.rule_code,
            rule_version=rule.version_no,
            rule_name=rule.name,
            status="no_risk",
            level=None,
            trigger_condition=f"{boundary_label}：{exposure.audience} 在现有授权范围内访问",
            authorized_scope=exposure.authorized_scope,
            proposed_exposure=exposure.proposed_exposure,
            exposure_disclaimer=EXPOSURE_DISCLAIMER,
            evidence_refs=list(exposure.evidence_refs),
            authority_ref=config.authority_ref,
            mitigation=config.mitigation,
            explanation=exposure.explanation or "有效依据已覆盖拟议人群、范围和数据粒度。",
        )

    if exposure.authorization_status == "authorization_evidence_missing":
        missing = list(exposure.missing_evidence) or ["缺少客户隔离条件、可见范围或有效授权依据"]
        return RiskEvaluationItem(
            rule_id=rule.id,
            rule_code=rule.rule_code,
            rule_version=rule.version_no,
            rule_name=rule.name,
            status="pending",
            level=None,
            pending_reason="insufficient_evidence",
            trigger_condition=f"{boundary_label}：{exposure.audience} 授权边界与隔离依据不足",
            authorized_scope=exposure.authorized_scope,
            proposed_exposure=exposure.proposed_exposure,
            exposure_disclaimer=EXPOSURE_DISCLAIMER,
            evidence_refs=list(exposure.evidence_refs),
            missing_evidence=missing,
            authority_ref=config.authority_ref,
            mitigation=config.mitigation,
            explanation=exposure.explanation
            or "授权依据或隔离条件无法确认，保留待判定并转人工核实。",
        )

    # authorization_status == "exceeds_authorization"
    if exposure.can_identify_individual is True:
        return RiskEvaluationItem(
            rule_id=rule.id,
            rule_code=rule.rule_code,
            rule_version=rule.version_no,
            rule_name=rule.name,
            status="hit",
            level="high",
            trigger_condition=(
                f"{boundary_label}越权且可识别未获授权单个客户或项目"
                + ("（即使页面仅展示汇总指标）" if exposure.summary_only_label else "")
            ),
            authorized_scope=exposure.authorized_scope,
            proposed_exposure=exposure.proposed_exposure,
            exposure_disclaimer=EXPOSURE_DISCLAIMER,
            evidence_refs=list(exposure.evidence_refs),
            authority_ref=config.authority_ref,
            mitigation=config.mitigation,
            explanation=exposure.explanation
            or (
                f"拟议接收方（{exposure.audience}）已获授权范围为「{exposure.authorized_scope}」，"
                f"方案实施后拟议暴露为「{exposure.proposed_exposure}」，"
                "可直接看到或间接推断出未获授权单个客户或项目的信息，判为高风险。"
            ),
        )

    all_verified = (
        exposure.can_identify_individual is False
        and exposure.definition_verified
        and exposure.filter_drilldown_verified
        and exposure.combinable_info_verified
    )
    if all_verified:
        return RiskEvaluationItem(
            rule_id=rule.id,
            rule_code=rule.rule_code,
            rule_version=rule.version_no,
            rule_name=rule.name,
            status="hit",
            level="medium",
            trigger_condition=f"{boundary_label}越权但已充分核验仅可见不可识别汇总值",
            authorized_scope=exposure.authorized_scope,
            proposed_exposure=exposure.proposed_exposure,
            exposure_disclaimer=EXPOSURE_DISCLAIMER,
            evidence_refs=list(exposure.evidence_refs),
            authority_ref=config.authority_ref,
            mitigation=config.mitigation,
            explanation=exposure.explanation
            or (
                f"拟议接收方（{exposure.audience}）已获授权范围为「{exposure.authorized_scope}」，"
                f"方案实施后拟议暴露为「{exposure.proposed_exposure}」。"
                "已核验指标定义、筛选下钻配置及可结合的已知信息，无法识别单个未获授权客户或项目，判为中风险。"
            ),
        )

    missing = list(exposure.missing_evidence)
    if not exposure.definition_verified:
        missing.append("缺少指标汇总定义核验依据")
    if not exposure.filter_drilldown_verified:
        missing.append("缺少筛选及下钻能力核验依据")
    if not exposure.combinable_info_verified:
        missing.append("缺少接收方可结合已知信息范围的核验依据")
    if exposure.summary_only_label and not all_verified:
        missing.append("仅有页面“汇总”标签不足以确认无法识别单个客户或项目")
    missing = list(dict.fromkeys(missing))
    return RiskEvaluationItem(
        rule_id=rule.id,
        rule_code=rule.rule_code,
        rule_version=rule.version_no,
        rule_name=rule.name,
        status="pending",
        level=None,
        pending_reason="identifiability_unknown",
        trigger_condition=f"{boundary_label}授权差距已确认，但可识别性依据不足",
        authorized_scope=exposure.authorized_scope,
        proposed_exposure=exposure.proposed_exposure,
        exposure_disclaimer=EXPOSURE_DISCLAIMER,
        evidence_refs=list(exposure.evidence_refs),
        missing_evidence=missing,
        authority_ref=config.authority_ref,
        mitigation=config.mitigation,
        explanation=exposure.explanation
        or (
            f"已确认拟议接收方（{exposure.audience}）的拟议暴露「{exposure.proposed_exposure}」"
            f"超出其现有授权范围「{exposure.authorized_scope}」，但对可用筛选、下钻或可结合信息掌握不足，"
            "风险等级保留待判定，并继续触发安全合规审核。"
        ),
    )


def evaluate_risk_rules(
    facts: ExtractedFacts, rules: list[PublishedRule], as_of: date
) -> RiskAssessment:
    """Deterministic risk grading engine (FR-06, Item 100A, AC-P6-02, AC-P7-05/11/12)."""
    applicable = [
        rule
        for rule in rules
        if rule.rule_type == "risk" and rule_applies(rule.scope, facts, as_of)
    ]
    facts_by_key: dict[str, list] = {}
    for fact in facts.risk_facts:
        facts_by_key.setdefault(fact.fact_key, []).append(fact)

    covered_fact_keys: set[str] = set()
    items: list[RiskEvaluationItem] = []
    checked_rule_count = 0

    for rule in applicable:
        config = rule.config
        assert isinstance(config, RiskRuleConfig)
        if config.kind == "cross_boundary_identifiability":
            checked_rule_count += 1
            matching = [
                exp
                for exp in facts.boundary_exposures
                if config.boundary == "any" or exp.scope_kind == config.boundary
            ]
            if not matching:
                items.append(
                    RiskEvaluationItem(
                        rule_id=rule.id,
                        rule_code=rule.rule_code,
                        rule_version=rule.version_no,
                        rule_name=rule.name,
                        status="no_risk",
                        level=None,
                        trigger_condition="未涉及越权跨客户或同客户跨项目暴露场景",
                        authority_ref=config.authority_ref,
                        mitigation=config.mitigation,
                        explanation="当前诊断事实未命中跨边界越权暴露条件。",
                    )
                )
            else:
                for exposure in matching:
                    items.append(_evaluate_identifiability(rule, config, exposure))
        elif config.kind == "fact_match":
            assert config.fact_key is not None
            covered_fact_keys.add(config.fact_key)
            matched_facts = facts_by_key.get(config.fact_key, [])
            if not matched_facts:
                items.append(
                    RiskEvaluationItem(
                        rule_id=rule.id,
                        rule_code=rule.rule_code,
                        rule_version=rule.version_no,
                        rule_name=rule.name,
                        status="incomplete",
                        level=None,
                        pending_reason="not_checked",
                        trigger_condition=(
                            f"规则 {rule.name} 尚未完成对应事实（{config.fact_key}）核查"
                        ),
                        missing_evidence=[f"尚未检查事实 {config.fact_key}"],
                        authority_ref=config.authority_ref,
                        mitigation=config.mitigation,
                        explanation="该适用规则尚未完成检查，不能纳入零命中结论。",
                    )
                )
                continue

            all_checked = all(fact.checked for fact in matched_facts)
            if all_checked:
                checked_rule_count += 1
            for fact in matched_facts:
                if not fact.checked:
                    items.append(
                        RiskEvaluationItem(
                            rule_id=rule.id,
                            rule_code=rule.rule_code,
                            rule_version=rule.version_no,
                            rule_name=rule.name,
                            status="incomplete",
                            level=None,
                            pending_reason="not_checked",
                            trigger_condition=f"规则 {rule.name} 尚未完成检查",
                            evidence_refs=list(fact.evidence_refs),
                            fact_attributions=list(fact.fact_attributions),
                            missing_evidence=list(fact.missing_evidence)
                            or [f"尚未完成 {fact.fact_key} 检查"],
                            pending_conditions=list(fact.pending_conditions),
                            authority_ref=config.authority_ref,
                            mitigation=config.mitigation,
                            explanation=fact.explanation or "检查未完成。",
                        )
                    )
                    continue

                missing_keys = [
                    key for key in config.required_evidence_keys if key not in fact.evidence_keys
                ]
                missing = list(
                    dict.fromkeys(
                        [
                            *fact.missing_evidence,
                            *(f"缺少必要证据项：{key}" for key in missing_keys),
                        ]
                    )
                )
                if not fact.evidence_sufficient or missing or fact.pending_conditions:
                    items.append(
                        RiskEvaluationItem(
                            rule_id=rule.id,
                            rule_code=rule.rule_code,
                            rule_version=rule.version_no,
                            rule_name=rule.name,
                            status="pending",
                            level=None,
                            pending_reason="insufficient_evidence",
                            trigger_condition=(
                                f"规则 {rule.name} 缺少决定适用性或风险定级的必要依据"
                            ),
                            evidence_refs=list(fact.evidence_refs),
                            fact_attributions=list(fact.fact_attributions),
                            missing_evidence=missing or ["缺少必要核验证据"],
                            pending_conditions=list(fact.pending_conditions),
                            authority_ref=config.authority_ref,
                            mitigation=config.mitigation,
                            explanation=fact.explanation
                            or "证据不足，保留待判定并转人工处理，不视作低风险。",
                        )
                    )
                    continue

                if fact.value in config.trigger_values:
                    items.append(
                        RiskEvaluationItem(
                            rule_id=rule.id,
                            rule_code=rule.rule_code,
                            rule_version=rule.version_no,
                            rule_name=rule.name,
                            status="hit",
                            level=config.severity,
                            trigger_condition=f"{fact.label or fact.fact_key} = {fact.value}",
                            evidence_refs=list(fact.evidence_refs),
                            fact_attributions=list(fact.fact_attributions),
                            authority_ref=config.authority_ref,
                            mitigation=config.mitigation,
                            explanation=fact.explanation
                            or (
                                f"已核实事实 {fact.fact_key} 命中规则 "
                                f"{rule.rule_code} v{rule.version_no}。"
                            ),
                        )
                    )
                else:
                    items.append(
                        RiskEvaluationItem(
                            rule_id=rule.id,
                            rule_code=rule.rule_code,
                            rule_version=rule.version_no,
                            rule_name=rule.name,
                            status="no_risk",
                            level=None,
                            trigger_condition=(
                                f"已检查 {fact.label or fact.fact_key}，未命中风险条件"
                            ),
                            evidence_refs=list(fact.evidence_refs),
                            fact_attributions=list(fact.fact_attributions),
                            authority_ref=config.authority_ref,
                            mitigation=config.mitigation,
                            explanation=fact.explanation or "证据充分且未命中该风险规则。",
                        )
                    )
        elif config.kind == "quality_operation_risk":
            checked_rule_count += 1
            matched_ops = sorted(
                set(facts.quality_operations).intersection(config.quality_operations)
            )
            if not matched_ops:
                items.append(
                    RiskEvaluationItem(
                        rule_id=rule.id,
                        rule_code=rule.rule_code,
                        rule_version=rule.version_no,
                        rule_name=rule.name,
                        status="no_risk",
                        level=None,
                        trigger_condition="未涉及该规则覆盖的质量数据操作类型",
                        evidence_refs=list(facts.quality_evidence_refs),
                        authority_ref=config.authority_ref,
                        mitigation=config.mitigation,
                        explanation="已确认的质量数据操作未命中该风险规则。",
                    )
                )
            elif facts.quality_authoritative_confirmed is None:
                items.append(
                    RiskEvaluationItem(
                        rule_id=rule.id,
                        rule_code=rule.rule_code,
                        rule_version=rule.version_no,
                        rule_name=rule.name,
                        status="pending",
                        level=None,
                        pending_reason="insufficient_evidence",
                        trigger_condition=(
                            f"涉及质量数据操作（{', '.join(matched_ops)}），"
                            "但权威记录系统与合规边界未确认"
                        ),
                        evidence_refs=list(facts.quality_evidence_refs),
                        missing_evidence=["缺少质量数据权威记录系统与合规适用性确认依据"],
                        authority_ref=config.authority_ref,
                        mitigation=config.mitigation,
                        explanation="质量数据用途关键事实不足，保留待判定并转人工处理。",
                    )
                )
            elif facts.quality_authoritative_confirmed is False:
                items.append(
                    RiskEvaluationItem(
                        rule_id=rule.id,
                        rule_code=rule.rule_code,
                        rule_version=rule.version_no,
                        rule_name=rule.name,
                        status="hit",
                        level=config.severity,
                        trigger_condition=(
                            f"质量数据操作（{', '.join(matched_ops)}）未经权威记录系统合规确认"
                        ),
                        evidence_refs=list(facts.quality_evidence_refs),
                        authority_ref=config.authority_ref,
                        mitigation=config.mitigation,
                        explanation="拟议质量数据操作触及受控记录修改或替代要求，命中风险规则。",
                    )
                )
            else:
                items.append(
                    RiskEvaluationItem(
                        rule_id=rule.id,
                        rule_code=rule.rule_code,
                        rule_version=rule.version_no,
                        rule_name=rule.name,
                        status="no_risk",
                        level=None,
                        trigger_condition=(
                            f"质量数据操作（{', '.join(matched_ops)}）已有权威系统合规依据"
                        ),
                        evidence_refs=list(facts.quality_evidence_refs),
                        authority_ref=config.authority_ref,
                        mitigation=config.mitigation,
                        explanation="经核验未命中该质量数据操作风险。",
                    )
                )

    # Uncovered risk facts extracted by model that no published rule matches
    for fact in facts.risk_facts:
        if fact.fact_key not in covered_fact_keys:
            items.append(
                RiskEvaluationItem(
                    rule_id=None,
                    rule_code=None,
                    rule_version=None,
                    rule_name=f"未覆盖风险事项：{fact.label or fact.fact_key}",
                    status="pending",
                    level=None,
                    pending_reason="rule_uncovered",
                    trigger_condition=(
                        f"模型识别风险事项 {fact.fact_key}，当前无适用已发布风险规则覆盖"
                    ),
                    evidence_refs=list(fact.evidence_refs),
                    fact_attributions=list(fact.fact_attributions),
                    missing_evidence=["当前无适用的已发布风险定级规则"],
                    explanation=fact.explanation or "规则未覆盖，转人工处理，不自动视作低风险。",
                )
            )

    for matter in facts.uncovered_matters:
        items.append(
            RiskEvaluationItem(
                rule_id=None,
                rule_code=None,
                rule_version=None,
                rule_name=f"未覆盖风险事项：{matter.title}",
                status="pending",
                level=None,
                pending_reason="rule_uncovered",
                trigger_condition="模型识别潜在风险事项，但未被现行已发布规则覆盖",
                evidence_refs=list(matter.evidence_refs),
                missing_evidence=["当前无适用的已发布风险定级规则"],
                explanation=matter.explanation,
            )
        )

    hit_levels = [item.level for item in items if item.status == "hit" and item.level is not None]
    highest: RiskLevel | None = (
        max(hit_levels, key=lambda lv: LEVEL_ORDER[lv]) if hit_levels else None
    )
    pending_count = sum(1 for item in items if item.status == "pending")
    incomplete_count = sum(1 for item in items if item.status == "incomplete")
    applicable_count = len(applicable)

    if applicable_count == 0 and not items:
        return RiskAssessment(
            overall_status="no_applicable_rules",
            overall_level=None,
            assessment_complete=False,
            applicable_rule_count=0,
            checked_rule_count=0,
            zero_hit_summary=None,
            pending_count=0,
            incomplete_count=0,
            items=[],
        )

    if (
        highest is None
        and pending_count == 0
        and incomplete_count == 0
        and applicable_count >= 1
        and checked_rule_count == applicable_count
    ):
        return RiskAssessment(
            overall_status="no_risk_found",
            overall_level=None,
            assessment_complete=True,
            applicable_rule_count=applicable_count,
            checked_rule_count=checked_rule_count,
            zero_hit_summary=f"本次检查未发现风险项，已检查 {checked_rule_count} 项适用规则",
            pending_count=0,
            incomplete_count=0,
            items=items,
        )

    if highest is None:
        return RiskAssessment(
            overall_status="pending" if pending_count > 0 else "incomplete",
            overall_level=None,
            assessment_complete=False,
            applicable_rule_count=applicable_count,
            checked_rule_count=checked_rule_count,
            zero_hit_summary=None,
            pending_count=pending_count,
            incomplete_count=incomplete_count,
            items=items,
        )

    complete = (
        pending_count == 0 and incomplete_count == 0 and checked_rule_count == applicable_count
    )
    return RiskAssessment(
        overall_status="assessed" if complete else "incomplete",
        overall_level=highest,
        assessment_complete=complete,
        applicable_rule_count=applicable_count,
        checked_rule_count=checked_rule_count,
        zero_hit_summary=None,
        pending_count=pending_count,
        incomplete_count=incomplete_count,
        items=items,
    )


def evaluate_review_rules(
    facts: ExtractedFacts,
    risk: RiskAssessment,
    rules: list[PublishedRule],
    as_of: date,
) -> ReviewTriggerAssessment:
    """Deterministic review trigger engine (FR-07, T-09, T-10, T-16, AC-P7-09..13)."""
    applicable = [
        rule
        for rule in rules
        if rule.rule_type == "review" and rule_applies(rule.scope, facts, as_of)
    ]
    dq_impacts = assess_dq_impact(facts.quality_anomalies, facts.requirement_items)
    evaluations: list[ReviewRuleEvaluation] = []
    # Group triggered review roles by (role, asset_code)
    role_buckets: dict[tuple[ReviewRole, str | None], dict] = {}
    manual_triage: list[ManualTriageItem] = []

    def add_trigger(
        role: ReviewRole,
        rule: PublishedRule,
        reason: str,
        *,
        asset_code: str | None = None,
        project_codes: list[str] | None = None,
        evidence_refs: list[EvidenceRef] | None = None,
        gaps: list[str] | None = None,
    ) -> None:
        key = (role, asset_code if role == "data_owner" else None)
        bucket = role_buckets.setdefault(
            key,
            {
                "project_codes": set(),
                "reasons": [],
                "evidence_refs": [],
                "gaps": [],
                "rule_refs": [],
            },
        )
        bucket["project_codes"].update(project_codes or facts.project_codes)
        if reason not in bucket["reasons"]:
            bucket["reasons"].append(reason)
        seen_ev = {(e.evidence_no, e.version_id, e.region_id) for e in bucket["evidence_refs"]}
        for ev in evidence_refs or []:
            sig = (ev.evidence_no, ev.version_id, ev.region_id)
            if sig not in seen_ev:
                seen_ev.add(sig)
                bucket["evidence_refs"].append(ev)
        for gap in gaps or []:
            if gap and gap not in bucket["gaps"]:
                bucket["gaps"].append(gap)
        ref = rule.ref()
        if all(existing.rule_id != ref.rule_id for existing in bucket["rule_refs"]):
            bucket["rule_refs"].append(ref)

    for rule in applicable:
        config = rule.config
        assert isinstance(config, ReviewRuleConfig)

        if config.kind == "architecture_change_or_gap":
            sol = facts.solution_change
            if sol is None:
                evaluations.append(
                    ReviewRuleEvaluation(
                        rule_id=rule.id,
                        rule_code=rule.rule_code,
                        rule_version=rule.version_no,
                        rule_name=rule.name,
                        target_role="architecture_reviewer",
                        triggered=False,
                        reason="未提供拟议方案变更或能力核验事实，本项不触发。",
                    )
                )
                continue
            reasons: list[str] = []
            gaps: list[str] = []
            ev_refs: list[EvidenceRef] = list(sol.evidence_refs)
            for cond in sol.required_conditions:
                ev_refs.extend(cond.evidence_refs)
            if sol.delivery_mode in config.trigger_modes:
                mode_labels = {
                    "adapt": "方案需要改造或新增接口",
                    "combine": "方案需要组合多个系统",
                    "build": "方案需要新建系统",
                }
                reasons.append(mode_labels[sol.delivery_mode])
            elif sol.delivery_mode == "unknown":
                reasons.append("方案交付方式尚未确认，无法认定可直接复用")
                gaps.append("缺少方案改造、组合或直接复用的确认依据")

            if config.trigger_on_missing_capability_evidence:
                for cond in sol.required_conditions:
                    if not cond.covered or not cond.reviewed or not cond.evidence_refs or cond.gap:
                        gap_text = (
                            cond.gap
                            or f"必需条件 {cond.number}（{cond.label}）缺少已审核的能力依据"
                        )
                        gaps.append(gap_text)
                required_numbers = {
                    item.number for item in facts.requirement_items if item.priority == "required"
                }
                covered_numbers = {cond.number for cond in sol.required_conditions}
                for missing_no in sorted(required_numbers - covered_numbers):
                    gaps.append(f"必需条件 {missing_no} 未提供目标系统版本的能力覆盖证明")
                if gaps:
                    reasons.append("目标系统版本关键能力证据不足")

            triggered = bool(reasons)
            if triggered:
                summary = "；".join(reasons)
                add_trigger(
                    "architecture_reviewer",
                    rule,
                    summary,
                    evidence_refs=ev_refs,
                    gaps=gaps,
                )
            else:
                summary = (
                    "现有系统版本的已审核能力说明已逐项覆盖全部必需条件，"
                    "启用既有功能即可直接复用，无需本项架构审核。"
                )
            evaluations.append(
                ReviewRuleEvaluation(
                    rule_id=rule.id,
                    rule_code=rule.rule_code,
                    rule_version=rule.version_no,
                    rule_name=rule.name,
                    target_role="architecture_reviewer",
                    triggered=triggered,
                    reason=summary,
                    evidence_refs=ev_refs,
                    gaps=gaps,
                )
            )

        elif config.kind == "security_scope_check":
            reasons = []
            gaps = []
            ev_refs = []
            for exposure in facts.boundary_exposures:
                ev_refs.extend(exposure.evidence_refs)
                if (
                    exposure.authorization_status == "exceeds_authorization"
                    and config.trigger_on_authorization_exceeded
                ):
                    reasons.append(
                        f"拟议暴露（{exposure.proposed_exposure}）超出 "
                        f"{exposure.audience} 的现有授权范围（{exposure.authorized_scope}）"
                    )
                    gaps.extend(exposure.missing_evidence)
                elif (
                    exposure.authorization_status == "authorization_evidence_missing"
                    and config.trigger_on_authorization_missing
                ):
                    reasons.append(f"{exposure.audience} 的授权依据或客户/项目隔离条件无法确认")
                    gaps.extend(
                        exposure.missing_evidence or ["缺少客户隔离条件、可见范围或适用授权依据"]
                    )
            triggered = bool(reasons)
            if triggered:
                summary = "；".join(dict.fromkeys(reasons))
                add_trigger(
                    "security_reviewer",
                    rule,
                    summary,
                    evidence_refs=ev_refs,
                    gaps=list(dict.fromkeys(gaps)),
                )
            else:
                summary = (
                    "有效制度已覆盖拟议用途、查看人群与数据粒度，均在现有授权范围内，本项安全合规审核不触发。"
                    if facts.boundary_exposures
                    else "当前未涉及跨项目或跨客户越权场景，本项不触发。"
                )
            evaluations.append(
                ReviewRuleEvaluation(
                    rule_id=rule.id,
                    rule_code=rule.rule_code,
                    rule_version=rule.version_no,
                    rule_name=rule.name,
                    target_role="security_reviewer",
                    triggered=triggered,
                    reason=summary,
                    evidence_refs=ev_refs,
                    gaps=list(dict.fromkeys(gaps)),
                )
            )

        elif config.kind == "dq_required_impact":
            triggered_any = False
            rule_reasons: list[str] = []
            rule_gaps: list[str] = []
            for impact in dq_impacts:
                should_trigger = (
                    impact.impact == "affects_required" and config.trigger_on_dq_required
                ) or (impact.impact == "impact_unknown" and config.trigger_on_dq_unknown)
                if should_trigger:
                    triggered_any = True
                    rule_reasons.append(impact.explanation)
                    rule_gaps.extend(impact.unmapped_items)
                    add_trigger(
                        "data_owner",
                        rule,
                        impact.explanation,
                        asset_code=impact.asset,
                        project_codes=impact.project_codes or facts.project_codes,
                        gaps=impact.unmapped_items,
                    )
            evaluations.append(
                ReviewRuleEvaluation(
                    rule_id=rule.id,
                    rule_code=rule.rule_code,
                    rule_version=rule.version_no,
                    rule_name=rule.name,
                    target_role="data_owner",
                    triggered=triggered_any,
                    reason="；".join(rule_reasons)
                    if triggered_any
                    else (
                        "已确认数据质量异常未影响必须满足需求项，"
                        "本项不触发数据负责人审核（异常仍完整记录于报告）。"
                    ),
                    gaps=list(dict.fromkeys(rule_gaps)),
                )
            )

        elif config.kind == "asset_usage_condition":
            triggered_any = False
            rule_reasons = []
            ev_refs = []
            for usage in facts.asset_usage_facts:
                op_hit = bool(
                    config.usage_operations
                    and set(usage.operations).intersection(config.usage_operations)
                )
                if usage.requires_owner_confirmation or op_hit:
                    triggered_any = True
                    reason_text = (
                        usage.reason or f"资产 {usage.asset} 的拟议使用条件需由数据负责人确认"
                    )
                    rule_reasons.append(reason_text)
                    ev_refs.extend(usage.evidence_refs)
                    add_trigger(
                        "data_owner",
                        rule,
                        reason_text,
                        asset_code=usage.asset,
                        project_codes=usage.project_codes or facts.project_codes,
                        evidence_refs=list(usage.evidence_refs),
                    )
            evaluations.append(
                ReviewRuleEvaluation(
                    rule_id=rule.id,
                    rule_code=rule.rule_code,
                    rule_version=rule.version_no,
                    rule_name=rule.name,
                    target_role="data_owner",
                    triggered=triggered_any,
                    reason="；".join(rule_reasons)
                    if triggered_any
                    else "资产使用条件无需额外触发数据负责人确认。",
                    evidence_refs=ev_refs,
                )
            )

        elif config.kind == "uncovered_or_insufficient_manual":
            pending_items = [
                item for item in risk.items if item.status in {"pending", "incomplete"}
            ]
            triggered = bool(pending_items)
            gaps = [gap for item in pending_items for gap in item.missing_evidence]
            if triggered and config.target_role is not None:
                add_trigger(
                    config.target_role,
                    rule,
                    "存在证据不足、检查未完成或规则未覆盖的风险事项，转人工审核处理",
                    gaps=gaps,
                )
            evaluations.append(
                ReviewRuleEvaluation(
                    rule_id=rule.id,
                    rule_code=rule.rule_code,
                    rule_version=rule.version_no,
                    rule_name=rule.name,
                    target_role=config.target_role,
                    triggered=triggered,
                    reason="存在待判定或规则未覆盖事项，转人工处理。"
                    if triggered
                    else "不存在证据不足或规则未覆盖的风险事项。",
                    gaps=list(dict.fromkeys(gaps)),
                )
            )

    # Always surface pending / uncovered / incomplete risk items for manual triage (FR-06)
    for item in risk.items:
        if item.status in {"pending", "incomplete"}:
            triage_reason = (
                "rule_uncovered"
                if item.pending_reason == "rule_uncovered"
                else "incomplete_check"
                if item.status == "incomplete"
                else "insufficient_evidence"
            )
            manual_triage.append(
                ManualTriageItem(
                    reason=triage_reason,
                    title=item.rule_name,
                    detail=item.explanation or item.trigger_condition,
                    rule_code=item.rule_code,
                    rule_version=item.rule_version,
                    missing_evidence=list(item.missing_evidence),
                )
            )

    triggered_roles = [
        TriggeredReviewRole(
            role=role,
            role_label=ROLE_LABELS[role],
            asset_code=asset_code,
            project_codes=sorted(bucket["project_codes"]),
            reasons=bucket["reasons"],
            evidence_refs=bucket["evidence_refs"],
            gaps=bucket["gaps"],
            rule_refs=bucket["rule_refs"],
            assignment_status="unassigned",
            suggested_assignee=None,
            unassigned_reason="待分派计算",
        )
        for (role, asset_code), bucket in sorted(
            role_buckets.items(), key=lambda entry: (entry[0][0], entry[0][1] or "")
        )
    ]

    review_required = bool(triggered_roles) or bool(manual_triage)
    review_status = (
        "pending_assignment"
        if triggered_roles
        else ("pending_review" if manual_triage else "not_triggered")
    )
    return ReviewTriggerAssessment(
        review_required=review_required,
        review_status=review_status,
        permissions_unchanged_note=PERMISSIONS_UNCHANGED_NOTE,
        dq_impacts=dq_impacts,
        evaluations=evaluations,
        triggered_roles=triggered_roles,
        manual_triage_items=manual_triage,
    )
