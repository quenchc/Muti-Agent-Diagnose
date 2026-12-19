from collections.abc import Iterable
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

DimensionName = Literal["跨项目汇总", "研发任务", "生产批次", "质量记录", "权限隔离", "系统集成"]
DIMENSIONS: tuple[DimensionName, ...] = (
    "跨项目汇总",
    "研发任务",
    "生产批次",
    "质量记录",
    "权限隔离",
    "系统集成",
)
FitStatus = Literal["supported", "partial", "unsupported", "unknown"]


class FitModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FitScope(FitModel):
    project_code: str
    customer_code: str | None = None


class FitEvidence(FitModel):
    project_code: str
    system_code: str
    document_id: UUID
    version_id: UUID
    version_no: Annotated[int, Field(ge=1)]
    filename: str
    region_id: Annotated[str, Field(pattern=r"^r[1-9][0-9]*$", max_length=16)]
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(ge=1)]
    excerpt: Annotated[str, Field(min_length=1)]
    statement_id: UUID | None = None
    fact_key: str | None = None
    source_origin: str | None = None

    @property
    def key(self):
        position = f"{self.version_id}:{self.region_id}:{self.start}:{self.end}"
        return f"{position}:{self.statement_id}" if self.statement_id else position


class FitMetric(FitModel):
    amount: Annotated[int, Field(gt=0)]
    unit: Literal["seconds", "months"]


class FitFact(FitModel):
    key: str
    scope: FitScope
    status: FitStatus
    citations: list[FitEvidence]
    metric: FitMetric | None = None
    conflict: bool = False


class CandidateSources(FitModel):
    code: str
    citations: list[FitEvidence]
    facts: list[FitFact] = Field(default_factory=list)


class Condition(FitModel):
    key: str
    label: str
    dimension: str


class FitReference(FitModel):
    number: str
    dimension: str
    reason: str


class Dimension(FitModel):
    scope: Literal["included", "excluded", "unknown"]
    question: str | None = None
    requirements: list[str] = Field(default_factory=list)
    references: list[FitReference] = Field(default_factory=list)


class ScopeAssessment(FitModel):
    scope: FitScope
    status: FitStatus
    evidence: list[str]
    metric: FitMetric | None = None
    fact_status: FitStatus | None = None
    source_count: int = 0
    conflict: bool = False


class ConditionAssessment(Condition):
    status: FitStatus
    scopes: list[ScopeAssessment]


class FitCell(FitModel):
    status: FitStatus
    conditions: list[ConditionAssessment]


class FitRequirement(FitModel):
    number: str
    text: str
    priority: Literal["required", "negotiable"]
    dimension: str
    conditions: list[Condition]
    scopes: list[FitScope]
    min_sources: Literal[1, 2] = 1


class FitRow(FitRequirement):
    cells: dict[str, FitCell]


class Strength(FitModel):
    number: str
    key: str
    label: str
    evidence: list[str]
    measures: list[ScopeAssessment] = Field(default_factory=list)


class FitCandidate(FitModel):
    direct_reuse: bool
    sources: list[str]
    strengths: list[Strength]


class ReuseSuggestion(FitModel):
    technical_only: bool = False
    candidate: str
    reason: str
    required: list[str]
    advantages: list[Strength]


class FitGap(FitModel):
    key: str
    label: str
    status: FitStatus
    scopes: list[FitScope]
    numbers: list[str]
    candidates: list[str]
    evidence: list[str]


class Concept(FitModel):
    kind: Literal["combine", "adapt", "build"]
    label: Literal["建设建议，待验证"] = "建设建议，待验证"
    assumptions: list[str]
    verifications: list[str]
    reviews: list[str]
    requirements: list[str]


class SolutionFit(FitModel):
    pending_checks: list[str] = Field(default_factory=list)
    requirement_version_id: UUID
    dimensions: dict[str, Dimension]
    rows: list[FitRow]
    candidates: dict[str, FitCandidate]
    evidence: dict[str, FitEvidence]
    recommendations: list[ReuseSuggestion]
    gaps: list[FitGap]
    concepts: list[Concept]
    limitations: list[str]


def independent_source_count(sources: Iterable[tuple[UUID, str | None]]) -> int:
    proofs = list(sources)
    reviewed = [(document, origin) for document, origin in proofs if origin]
    if reviewed:
        first_document, first_origin = reviewed[0]
        if any(
            document != first_document and origin != first_origin for document, origin in reviewed
        ):
            return 2
        # A valid pair may exclude the first proof, if it shares one axis with each proof.
        if any(document != first_document for document, _ in reviewed) and any(
            origin != first_origin for _, origin in reviewed
        ):
            return 2
    return int(bool(proofs))
