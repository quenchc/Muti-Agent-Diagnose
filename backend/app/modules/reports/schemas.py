from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

ChapterKey = Literal[
    "diagnosis_summary",
    "confirmed_requirement",
    "solution_reuse",
    "data_assets",
    "risks_and_actions",
    "open_items_and_limitations",
    "next_steps_and_review",
    "evidence_and_versions",
]

ChapterStatus = Literal["populated", "no_result", "not_applicable", "incomplete"]

BlockOrigin = Literal["ai_analysis", "gap", "human_review", "system_record"]

SupplementKey = Literal[
    "quality_data_usage",
    "source_conflicts",
    "conceptual_design",
    "partial_statistics",
]

EvidenceKind = Literal["knowledge_clause", "document", "asset", "quality_check", "data_batch"]

CORE_CHAPTER_DEFINITIONS: tuple[tuple[ChapterKey, int, str], ...] = (
    ("diagnosis_summary", 1, "诊断摘要"),
    ("confirmed_requirement", 2, "已确认需求"),
    ("solution_reuse", 3, "现有方案与复用建议"),
    ("data_assets", 4, "数据资产与可用性"),
    ("risks_and_actions", 5, "风险与处理建议"),
    ("open_items_and_limitations", 6, "待确认事项与诊断局限"),
    ("next_steps_and_review", 7, "后续行动与人工审核"),
    ("evidence_and_versions", 8, "证据与版本记录"),
)

CHAPTER_STATUS_LABELS: dict[ChapterStatus, str] = {
    "populated": "有结果",
    "no_result": "未检索到",
    "not_applicable": "不适用",
    "incomplete": "未完成",
}

ORIGIN_LABELS: dict[BlockOrigin, str] = {
    "ai_analysis": "AI 分析",
    "gap": "缺口与待核实",
    "human_review": "人工意见",
    "system_record": "版本与记录",
}

DIAGNOSIS_STATUS_LABELS: dict[str, str] = {
    "complete": "诊断已完成",
    "completed": "诊断已完成",
    "incomplete": "诊断未完成",
    "draft": "草稿",
}

REVIEW_STATUS_LABELS: dict[str, str] = {
    "not_triggered": "未触发人工审核",
    "pending_assignment": "待分派审核人",
    "in_review": "人工审核中",
    "approved": "人工审核已通过",
    "returned": "已退回补充",
    "rejected": "人工审核驳回",
    "withdrawn": "审核已撤回",
    "closed": "审核已关闭（新版替代）",
    "paused": "审核已暂停（依据变化）",
}

SUPPLEMENT_TITLES: dict[SupplementKey, tuple[str, ChapterKey]] = {
    "quality_data_usage": ("质量数据用途与规范适用性", "data_assets"),
    "source_conflicts": ("资料冲突与采用理由", "risks_and_actions"),
    "conceptual_design": ("建设建议（待验证）", "solution_reuse"),
    "partial_statistics": ("统计口径与覆盖说明", "data_assets"),
}


class ReportModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClauseReference(ReportModel):
    region_id: str
    label: str
    kind: str = "table"
    read_url: str


class EvidenceEntry(ReportModel):
    code: str
    kind: EvidenceKind
    title: str
    version_label: str
    location_label: str = ""
    excerpt: str = ""
    status: Literal["verified", "needs_verification"] = "verified"
    document_id: UUID | None = None
    version_id: UUID | None = None
    version_no: int | None = None
    region_id: str | None = None
    start: int | None = None
    end: int | None = None
    headings: list[str] = Field(default_factory=list)
    pages: list[int] = Field(default_factory=list)
    read_url: str | None = None
    references: list[ClauseReference] = Field(default_factory=list)
    referenced_by: list[ChapterKey] = Field(default_factory=list)
    relation: str | None = None
    parent_evidence_code: str | None = None


class ExportEligibility(ReportModel):
    allowed: bool = True
    code: str | None = None
    message: str | None = None
    blocked_evidence_count: int = 0
    can_start_new_diagnosis: bool = False
    follow_up_intake_id: UUID | None = None


class ReportBlock(ReportModel):
    origin: BlockOrigin
    origin_label: str
    title: str
    summary: str = ""
    details: list[str] = Field(default_factory=list)
    evidence_codes: list[str] = Field(default_factory=list)
    metadata: dict = Field(default_factory=dict)


class ReportSupplement(ReportModel):
    key: SupplementKey
    title: str
    chapter_key: ChapterKey
    trigger_reason: str
    blocks: list[ReportBlock] = Field(default_factory=list)


class ReportChapter(ReportModel):
    key: ChapterKey
    order: int
    title: str
    status: ChapterStatus
    status_label: str
    empty_reason: str | None = None
    blocks: list[ReportBlock] = Field(default_factory=list)
    supplements: list[ReportSupplement] = Field(default_factory=list)


class HumanOpinionView(ReportModel):
    id: UUID
    role: str
    role_label: str
    asset_code: str | None = None
    author_id: UUID
    author_name: str
    action: str
    action_label: str
    comments: str
    missing_materials: list[str] = Field(default_factory=list)
    required_conditions: list[str] = Field(default_factory=list)
    evidence_basis: list[str] = Field(default_factory=list)
    created_at: datetime


class HumanReviewItemView(ReportModel):
    id: UUID
    role: str
    role_label: str
    assignee_id: UUID | None = None
    assignee_name: str | None = None
    project_codes: list[str] = Field(default_factory=list)
    status: str
    unassigned_reason: str | None = None
    reasons: list[str] = Field(default_factory=list)
    due_at: datetime | None = None
    closed_at: datetime | None = None


class HumanReviewSummary(ReportModel):
    task_id: UUID | None = None
    status: str = "not_triggered"
    status_label: str = REVIEW_STATUS_LABELS["not_triggered"]
    closed_at: datetime | None = None
    withdraw_reason: str | None = None
    close_reason: str | None = None
    items: list[HumanReviewItemView] = Field(default_factory=list)
    opinions: list[HumanOpinionView] = Field(default_factory=list)
    pause_reasons: list[dict] = Field(default_factory=list)


class StructuredReportSnapshot(ReportModel):
    schema_version: str = "1.0"
    chapters: list[ReportChapter]
    supplements: list[ReportSupplement] = Field(default_factory=list)
    evidence: list[EvidenceEntry] = Field(default_factory=list)
    requirement_summary: dict = Field(default_factory=dict)
