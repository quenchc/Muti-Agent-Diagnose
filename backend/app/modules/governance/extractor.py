from uuid import UUID

from sqlalchemy.orm import Session

from app.modules.assets.quality_rules import RULES as BUILTIN_DQ_RULES
from app.modules.assets.quality_rules import fields_for
from app.modules.diagnosis.lookup import DiagnosisResult
from app.modules.diagnosis.schemas import Card
from app.modules.governance.schemas import (
    AssetUsageFact,
    BoundaryExposure,
    EvidenceRef,
    ExtractedFacts,
    QualityAnomalyFact,
    RequiredConditionEvidence,
    RequirementItemRef,
    SolutionChangeFact,
    UncoveredMatter,
)


def _dq_fields(asset: str, rule_id: str, data: dict) -> list[str]:
    if isinstance(data.get("fields"), list) and data["fields"]:
        return [str(item) for item in data["fields"]]
    if (asset, rule_id) in BUILTIN_DQ_RULES:
        return sorted(fields_for(asset, rule_id))
    return []


def _extract_quality_anomalies(result: DiagnosisResult, card: Card) -> list[QualityAnomalyFact]:
    anomalies: list[QualityAnomalyFact] = []
    seen: set[str] = set()
    assets_expert = result.initial.experts.get("assets")
    observations = list(assets_expert.tools) if assets_expert else []
    for obs in observations:
        if obs.tool != "quality" or not isinstance(obs.result.data, dict):
            continue
        data = obs.result.data
        summary = data.get("summary")
        if not isinstance(summary, dict):
            continue
        count = int(summary.get("anomaly_count") or 0)
        if count <= 0:
            continue
        check_id_raw = data.get("check_id")
        dedup_key = str(check_id_raw or f"{data.get('asset')}:{data.get('rule_id')}")
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        asset = str(data.get("asset") or obs.result.scope.asset or "")
        rule_id = str(data.get("rule_id") or "")
        fields = _dq_fields(asset, rule_id, data)
        check_id = UUID(str(check_id_raw)) if check_id_raw else None
        anomalies.append(
            QualityAnomalyFact(
                asset=asset,
                asset_version=str(
                    data.get("asset_version") or obs.result.scope.asset_version or ""
                ),
                rule_id=rule_id,
                fields=fields,
                anomaly_count=count,
                anomaly_rate=summary.get("anomaly_rate"),
                check_id=check_id,
                project_codes=list(data.get("project_codes") or card.project_codes),
                field_mapping_missing=not bool(fields),
            )
        )
    return anomalies


def _extract_solution_change(result: DiagnosisResult) -> SolutionChangeFact | None:
    fit = result.solution_fit
    if fit is None:
        return None
    required_conditions: list[RequiredConditionEvidence] = []
    for row in fit.rows:
        if row.priority != "required":
            continue
        covered = False
        evidence_refs: list[EvidenceRef] = []
        gaps: list[str] = []
        for candidate, cell in row.cells.items():
            if cell.status == "supported":
                covered = True
            for cond in cell.conditions:
                for sc in cond.scopes:
                    for key in sc.evidence:
                        ev = fit.evidence.get(key)
                        if ev is not None:
                            evidence_refs.append(
                                EvidenceRef(
                                    evidence_no=key[:80],
                                    label=f"{ev.filename} v{ev.version_no} {ev.region_id}",
                                    version_id=ev.version_id,
                                    region_id=ev.region_id,
                                    excerpt=ev.excerpt[:300],
                                    source_kind="published_knowledge",
                                )
                            )
                if cond.status in {"unknown", "partial", "unsupported"}:
                    gaps.append(f"{candidate}：{cond.label}（{cond.status}）")
        required_conditions.append(
            RequiredConditionEvidence(
                number=row.number,
                label=row.text[:200] or row.number,
                covered=covered,
                reviewed=bool(evidence_refs),
                evidence_refs=evidence_refs[:10],
                gap=""
                if covered
                else ("；".join(dict.fromkeys(gaps))[:1500] or "缺少已审核的系统能力依据"),
            )
        )

    if fit.pending_checks:
        mode = "unknown"
        target_system = ""
    elif fit.recommendations:
        mode = "direct_reuse"
        target_system = fit.recommendations[0].candidate
    elif fit.concepts:
        kinds = {concept.kind for concept in fit.concepts}
        mode = "build" if "build" in kinds else ("combine" if "combine" in kinds else "adapt")
        target_system = ""
    elif any(not item.covered for item in required_conditions):
        mode = "unknown"
        target_system = ""
    else:
        mode = "direct_reuse" if fit.candidates else "unknown"
        target_system = next(iter(fit.candidates), "")

    return SolutionChangeFact(
        delivery_mode=mode,
        target_system=target_system,
        required_conditions=required_conditions,
    )


def _extract_boundary_exposures(result: DiagnosisResult, card: Card) -> list[BoundaryExposure]:
    if not (card.across_projects or card.multiple_customers or len(card.project_codes) > 1):
        return []
    verified_policies = result.lookup.verified_policies
    policy_refs: list[EvidenceRef] = []
    for item in verified_policies:
        for ref in item.finding.evidence:
            if getattr(ref, "kind", None) == "clause":
                policy_refs.append(
                    EvidenceRef(
                        evidence_no=f"{ref.version_id}:{ref.region_id}"[:80],
                        label=item.target.label[:180],
                        version_id=ref.version_id,
                        region_id=ref.region_id,
                        source_kind="published_knowledge",
                    )
                )

    exposures: list[BoundaryExposure] = []
    for row in card.audiences:
        scope_kind = (
            "cross_customer"
            if card.multiple_customers or len(row.customer_codes) > 1
            else "cross_project"
        )
        audience = row.audience or "拟议查看人群"
        proposed_parts = []
        if row.customer_codes:
            proposed_parts.append(f"客户 {', '.join(row.customer_codes)}")
        if row.project_codes:
            proposed_parts.append(f"项目 {', '.join(row.project_codes)}")
        grain_label = {
            "summary": "汇总",
            "project_detail": "项目明细",
            "record_detail": "记录明细",
        }.get(row.grain or "", "未明确粒度")
        proposed_parts.append(grain_label)
        proposed_exposure = " / ".join(proposed_parts)
        auth_status = "authorized_within_scope" if policy_refs else "authorization_evidence_missing"
        exposures.append(
            BoundaryExposure(
                scope_kind=scope_kind,
                audience=audience,
                authorized_scope=row.scope or "按当前授权范围核验",
                proposed_exposure=proposed_exposure,
                authorization_status=auth_status,
                summary_only_label=(row.grain == "summary"),
                evidence_refs=policy_refs[:10],
                missing_evidence=[]
                if policy_refs
                else ["缺少针对拟议查看人群、范围和数据粒度的有效授权与隔离依据"],
            )
        )
    return exposures


def extract_facts_from_diagnosis(
    session: Session,
    card: Card,
    result: DiagnosisResult,
    *,
    source_resolutions: list[dict] | None = None,
) -> ExtractedFacts:
    """Build structured governance facts from a confirmed requirement card and diagnosis outputs."""
    del session
    req_items = [
        RequirementItemRef(
            number=f"R{index}",
            text=item.text[:1500],
            priority=item.priority or "negotiable",
            assets=list(item.assets),
        )
        for index, item in enumerate(card.items, start=1)
    ]

    usage_facts: list[AssetUsageFact] = []
    if card.quality.operations:
        needs_confirm = any(
            op in {"copy_detail", "write_back", "replace"} for op in card.quality.operations
        )
        usage_facts.append(
            AssetUsageFact(
                asset="quality_record",
                project_codes=list(card.project_codes),
                operations=list(card.quality.operations),
                requires_owner_confirmation=needs_confirm,
                reason="涉及质量数据受控操作，需数据负责人确认资产使用条件"
                if needs_confirm
                else "",
            )
        )

    quality_auth_confirmed = None
    if card.quality.operations:
        if card.quality.authoritative_system and not card.quality.unknowns:
            quality_auth_confirmed = True

    uncovered: list[UncoveredMatter] = []
    for decision in source_resolutions or []:
        claim = decision.get("unverified_claim")
        if decision.get("state") == "needs_verification" and isinstance(claim, dict):
            loc = claim.get("location") or {}
            ev = []
            if claim.get("version_id") and loc.get("region_id"):
                ev.append(
                    EvidenceRef(
                        evidence_no=f"{claim['version_id']}:{loc['region_id']}"[:80],
                        label=(
                            f"{claim.get('filename') or '已发布资料'} "
                            f"v{claim.get('document_version') or 1} {loc['region_id']}"
                        )[:180],
                        version_id=UUID(str(claim["version_id"])),
                        region_id=str(loc["region_id"]),
                        excerpt=str(loc.get("excerpt") or "")[:300],
                        source_kind="published_knowledge",
                    )
                )
            uncovered.append(
                UncoveredMatter(
                    title=f"单份资料待核实：{decision.get('fact_key') or decision.get('topic')}"[
                        :180
                    ],
                    explanation=(
                        f"{claim.get('presentation', '')}（{claim.get('status_label', '待核实')}；"
                        f"{claim.get('verification_basis', '')}；"
                        f"{claim.get('verifier_label', '核实人未知')}）。"
                        f"{claim.get('guardrails', '')}"
                    )[:1800],
                    evidence_refs=ev,
                )
            )

    return ExtractedFacts(
        project_codes=list(card.project_codes),
        customer_codes=list(card.customer_codes),
        requirement_items=req_items,
        boundary_exposures=_extract_boundary_exposures(result, card),
        solution_change=_extract_solution_change(result),
        quality_anomalies=_extract_quality_anomalies(result, card),
        asset_usage_facts=usage_facts,
        uncovered_matters=uncovered,
        quality_operations=list(card.quality.operations),
        quality_authoritative_confirmed=quality_auth_confirmed,
    )
