from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.modules.resources.api import ProjectCode, Revision

RuleCode = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,79}$")]
ShortText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00]+$"),
]
LongText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000, pattern=r"^[^\x00]+$"),
]
OptionalText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=2_000, pattern=r"^[^\x00]*$"),
]

RuleType = Literal["risk", "review"]
RuleStatus = Literal["draft", "trial_passed", "published", "superseded"]
RiskLevel = Literal["high", "medium", "low"]
RiskItemStatus = Literal["hit", "no_risk", "pending", "incomplete"]
PendingReason = Literal[
    "insufficient_evidence", "rule_uncovered", "identifiability_unknown", "not_checked"
]
OverallRiskStatus = Literal[
    "no_risk_found", "assessed", "incomplete", "pending", "no_applicable_rules"
]
ReviewRole = Literal["architecture_reviewer", "data_owner", "security_reviewer"]
ReviewStatus = Literal["not_triggered", "pending_assignment", "pending_review"]
RiskRuleKind = Literal["cross_boundary_identifiability", "fact_match", "quality_operation_risk"]
ReviewRuleKind = Literal[
    "architecture_change_or_gap",
    "security_scope_check",
    "dq_required_impact",
    "asset_usage_condition",
    "uncovered_or_insufficient_manual",
]
DeliveryMode = Literal["direct_reuse", "adapt", "combine", "build", "unknown"]
AuthorizationStatus = Literal[
    "authorized_within_scope", "exceeds_authorization", "authorization_evidence_missing"
]
BoundaryKind = Literal["cross_customer", "cross_project", "any"]
DqImpactKind = Literal["affects_required", "impact_unknown", "does_not_affect_required"]
FactSourceKind = Literal["confirmed_requirement", "published_knowledge", "asset_data", "unknown"]

ROLE_LABELS: dict[str, str] = {
    "architecture_reviewer": "IT 架构审核人",
    "data_owner": "数据负责人",
    "security_reviewer": "安全合规审核人",
}
LEVEL_ORDER: dict[RiskLevel, int] = {"low": 1, "medium": 2, "high": 3}
PERMISSIONS_UNCHANGED_NOTE = (
    "触发及完成人工审核均不授予或扩大实际数据读取权限，检索、预览和报告引用仍按当前用户权限校验。"
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuthorityRef(StrictModel):
    """Official regulation or internal policy citation metadata (FR-06)."""

    document_name: ShortText
    issuing_authority: OptionalText = ""
    official_source: OptionalText = ""
    version: ShortText
    effective_info: OptionalText = ""
    checked_on: date | None = None
    clause_ref: OptionalText = ""
    applicability_conditions: list[ShortText] = Field(default_factory=list, max_length=20)
    pending_facts: list[ShortText] = Field(default_factory=list, max_length=20)


class RuleScope(StrictModel):
    project_codes: list[ProjectCode] = Field(default_factory=list, max_length=100)
    customer_codes: list[ShortText] = Field(default_factory=list, max_length=50)
    valid_from: date
    valid_until: date | None = None

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        if self.valid_until is not None and self.valid_until < self.valid_from:
            raise ValueError("规则截止日期不能早于生效日期")
        self.project_codes = sorted(set(self.project_codes))
        self.customer_codes = sorted(set(self.customer_codes))
        return self


class RiskRuleConfig(StrictModel):
    kind: RiskRuleKind
    severity: RiskLevel | None = None
    boundary: BoundaryKind = "any"
    fact_key: RuleCode | None = None
    trigger_values: list[ShortText] = Field(default_factory=list, max_length=20)
    required_evidence_keys: list[RuleCode] = Field(default_factory=list, max_length=20)
    quality_operations: list[
        Literal["read_summary", "copy_detail", "write_back", "replace", "other"]
    ] = Field(default_factory=list, max_length=5)
    mitigation: LongText
    authority_ref: AuthorityRef | None = None
    reason: LongText

    @model_validator(mode="after")
    def validate_kind(self) -> Self:
        if self.kind == "fact_match":
            if not self.fact_key or not self.trigger_values or self.severity is None:
                raise ValueError("事实匹配风险规则须填写 fact_key、trigger_values 和 severity")
        elif self.kind == "quality_operation_risk":
            if not self.quality_operations or self.severity is None:
                raise ValueError("质量用途风险规则须填写 quality_operations 和 severity")
        elif self.kind == "cross_boundary_identifiability":
            # Identifiability matrix deterministically maps to medium / high / pending.
            self.severity = None
        return self


class ReviewRuleConfig(StrictModel):
    kind: ReviewRuleKind
    target_role: ReviewRole | None = None
    trigger_modes: list[Literal["adapt", "combine", "build"]] = Field(
        default_factory=lambda: ["adapt", "combine", "build"], max_length=3
    )
    trigger_on_missing_capability_evidence: bool = True
    trigger_on_authorization_exceeded: bool = True
    trigger_on_authorization_missing: bool = True
    trigger_on_dq_required: bool = True
    trigger_on_dq_unknown: bool = True
    usage_operations: list[
        Literal["read_summary", "copy_detail", "write_back", "replace", "other"]
    ] = Field(default_factory=list, max_length=5)
    requires_cross_customer: bool = False
    authority_ref: AuthorityRef | None = None
    reason: LongText

    @model_validator(mode="after")
    def validate_role(self) -> Self:
        expected = {
            "architecture_change_or_gap": "architecture_reviewer",
            "security_scope_check": "security_reviewer",
            "dq_required_impact": "data_owner",
            "asset_usage_condition": "data_owner",
        }
        if self.kind in expected:
            role = expected[self.kind]
            if self.target_role is not None and self.target_role != role:
                raise ValueError(f"规则类型 {self.kind} 必须对应审核角色 {role}")
            self.target_role = role
        return self


class CreateRuleDraft(StrictModel):
    rule_code: RuleCode
    name: ShortText
    scope: RuleScope
    config: dict
    replaces: UUID | None = None


class EditRuleDraft(StrictModel):
    revision: Revision
    name: ShortText
    scope: RuleScope
    config: dict
    replaces: UUID | None = None


class EvidenceRef(StrictModel):
    evidence_no: ShortText
    label: ShortText
    version_id: UUID | None = None
    region_id: OptionalText = ""
    clause_ref: OptionalText = ""
    excerpt: OptionalText = ""
    source_kind: FactSourceKind = "published_knowledge"


class FactAttribution(StrictModel):
    fact: ShortText
    source_kind: FactSourceKind
    evidence_no: OptionalText = ""


class RequirementItemRef(StrictModel):
    number: ShortText
    text: OptionalText = ""
    priority: Literal["required", "negotiable"]
    assets: list[ShortText] = Field(default_factory=list, max_length=30)


class RiskFact(StrictModel):
    fact_key: RuleCode
    label: OptionalText = ""
    value: OptionalText = ""
    checked: bool = True
    evidence_sufficient: bool = True
    evidence_keys: list[RuleCode] = Field(default_factory=list, max_length=20)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=30)
    fact_attributions: list[FactAttribution] = Field(default_factory=list, max_length=20)
    missing_evidence: list[ShortText] = Field(default_factory=list, max_length=20)
    pending_conditions: list[ShortText] = Field(default_factory=list, max_length=20)
    explanation: OptionalText = ""


class BoundaryExposure(StrictModel):
    scope_kind: Literal["cross_customer", "cross_project"]
    audience: ShortText
    authorized_scope: ShortText
    proposed_exposure: ShortText
    authorization_status: AuthorizationStatus
    summary_only_label: bool = False
    definition_verified: bool = False
    filter_drilldown_verified: bool = False
    combinable_info_verified: bool = False
    can_identify_individual: bool | None = None
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=30)
    missing_evidence: list[ShortText] = Field(default_factory=list, max_length=20)
    explanation: OptionalText = ""


class RequiredConditionEvidence(StrictModel):
    number: ShortText
    label: ShortText
    covered: bool
    reviewed: bool = True
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=20)
    gap: OptionalText = ""


class SolutionChangeFact(StrictModel):
    delivery_mode: DeliveryMode
    target_system: OptionalText = ""
    target_version: OptionalText = ""
    required_conditions: list[RequiredConditionEvidence] = Field(
        default_factory=list, max_length=50
    )
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=30)
    explanation: OptionalText = ""


class QualityAnomalyFact(StrictModel):
    asset: ShortText
    asset_version: OptionalText = ""
    rule_id: ShortText
    fields: list[ShortText] = Field(default_factory=list, max_length=20)
    anomaly_count: Annotated[int, Field(ge=0)] = 0
    anomaly_rate: float | None = None
    check_id: UUID | None = None
    project_codes: list[ProjectCode] = Field(default_factory=list, max_length=50)
    field_mapping_missing: bool = False
    explanation: OptionalText = ""


class AssetUsageFact(StrictModel):
    asset: ShortText
    project_codes: list[ProjectCode] = Field(default_factory=list, max_length=50)
    operations: list[Literal["read_summary", "copy_detail", "write_back", "replace", "other"]] = (
        Field(default_factory=list, max_length=5)
    )
    requires_owner_confirmation: bool = False
    reason: OptionalText = ""
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=20)


class UncoveredMatter(StrictModel):
    title: ShortText
    explanation: LongText
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=20)


class ExtractedFacts(StrictModel):
    project_codes: list[ProjectCode] = Field(default_factory=list, max_length=100)
    customer_codes: list[ShortText] = Field(default_factory=list, max_length=50)
    as_of: date | None = None
    requirement_items: list[RequirementItemRef] = Field(default_factory=list, max_length=50)
    risk_facts: list[RiskFact] = Field(default_factory=list, max_length=100)
    boundary_exposures: list[BoundaryExposure] = Field(default_factory=list, max_length=50)
    solution_change: SolutionChangeFact | None = None
    quality_anomalies: list[QualityAnomalyFact] = Field(default_factory=list, max_length=50)
    asset_usage_facts: list[AssetUsageFact] = Field(default_factory=list, max_length=50)
    uncovered_matters: list[UncoveredMatter] = Field(default_factory=list, max_length=30)
    quality_operations: list[
        Literal["read_summary", "copy_detail", "write_back", "replace", "other"]
    ] = Field(default_factory=list, max_length=5)
    quality_authoritative_confirmed: bool | None = None
    quality_evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=20)


class RuleVersionRef(StrictModel):
    rule_id: UUID
    rule_type: RuleType
    rule_code: str
    version_no: int
    name: str


class RiskEvaluationItem(StrictModel):
    rule_id: UUID | None = None
    rule_code: str | None = None
    rule_version: int | None = None
    rule_name: str
    status: RiskItemStatus
    level: RiskLevel | None = None
    pending_reason: PendingReason | None = None
    trigger_condition: str
    authorized_scope: str | None = None
    proposed_exposure: str | None = None
    exposure_disclaimer: str | None = None
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    fact_attributions: list[FactAttribution] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    pending_conditions: list[str] = Field(default_factory=list)
    authority_ref: AuthorityRef | None = None
    mitigation: str = ""
    explanation: str = ""


class RiskAssessment(StrictModel):
    overall_status: OverallRiskStatus
    overall_level: RiskLevel | None = None
    assessment_complete: bool
    applicable_rule_count: int
    checked_rule_count: int
    zero_hit_summary: str | None = None
    pending_count: int = 0
    incomplete_count: int = 0
    items: list[RiskEvaluationItem] = Field(default_factory=list)


class DqAnomalyImpact(StrictModel):
    asset: str
    asset_version: str = ""
    rule_id: str
    fields: list[str] = Field(default_factory=list)
    anomaly_count: int = 0
    anomaly_rate: float | None = None
    check_id: UUID | None = None
    project_codes: list[str] = Field(default_factory=list)
    impact: DqImpactKind
    matched_required_items: list[str] = Field(default_factory=list)
    unmapped_items: list[str] = Field(default_factory=list)
    triggers_data_owner: bool
    risk_level: None = None
    explanation: str = ""


class ReviewRuleEvaluation(StrictModel):
    rule_id: UUID
    rule_code: str
    rule_version: int
    rule_name: str
    target_role: ReviewRole | None = None
    triggered: bool
    reason: str
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)


class AssigneeSuggestion(StrictModel):
    account_id: UUID
    username: str
    open_todo_count: int
    source: Literal["asset_catalog_owner", "workload_balanced"]


class TriggeredReviewRole(StrictModel):
    role: ReviewRole
    role_label: str
    asset_code: str | None = None
    project_codes: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    rule_refs: list[RuleVersionRef] = Field(default_factory=list)
    assignment_status: Literal["suggested", "unassigned"]
    suggested_assignee: AssigneeSuggestion | None = None
    unassigned_reason: str | None = None
    candidates_checked: int = 0


class ManualTriageItem(StrictModel):
    reason: Literal["insufficient_evidence", "rule_uncovered", "incomplete_check"]
    title: str
    detail: str
    rule_code: str | None = None
    rule_version: int | None = None
    missing_evidence: list[str] = Field(default_factory=list)


class ReviewTriggerAssessment(StrictModel):
    review_required: bool
    review_status: ReviewStatus
    permissions_unchanged_note: str = PERMISSIONS_UNCHANGED_NOTE
    dq_impacts: list[DqAnomalyImpact] = Field(default_factory=list)
    evaluations: list[ReviewRuleEvaluation] = Field(default_factory=list)
    triggered_roles: list[TriggeredReviewRole] = Field(default_factory=list)
    manual_triage_items: list[ManualTriageItem] = Field(default_factory=list)


class GovernanceEvaluation(StrictModel):
    risk: RiskAssessment
    review: ReviewTriggerAssessment
    evaluated_at: datetime
    rule_versions_used: list[RuleVersionRef] = Field(default_factory=list)


class TrialSample(StrictModel):
    name: ShortText
    facts: ExtractedFacts
    expected_overall_status: OverallRiskStatus | None = None
    expected_overall_level: RiskLevel | None = None
    expected_review_roles: list[ReviewRole] | None = None
    expected_triggered: bool | None = None


class RunTrialRequest(StrictModel):
    revision: Revision
    samples: list[TrialSample] = Field(min_length=1, max_length=20)


class PublishRuleRequest(StrictModel):
    revision: Revision
    trial_run_id: UUID


class EvaluateGovernanceRequest(StrictModel):
    facts: ExtractedFacts
    submitter_id: UUID | None = None
