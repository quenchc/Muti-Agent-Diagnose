from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, JsonValue

from app.modules.assets.delivery_models import Code
from app.modules.assets.template_schema import AssetCode
from app.modules.diagnosis.fit_types import SolutionFit
from app.modules.diagnosis.progress import ClauseRef, ExpertName, ToolStatus
from app.modules.diagnosis.schemas import Card, Strict, Utterance
from app.modules.resources.api import ProjectCode

ToolName = Literal["knowledge", "catalog", "preview", "quality", "statistics"]


class DiagnosisInput(Strict):
    task_id: UUID
    requirement_version_id: UUID
    card: Card
    clarification_replies: list[str] = Field(default_factory=list)

    @property
    def latest_reply(self) -> str:
        return self.clarification_replies[-1][:800] if self.clarification_replies else ""


class KnowledgeCall(Strict):
    tool: Literal["knowledge"] = "knowledge"
    query: Utterance


class CatalogCall(Strict):
    tool: Literal["catalog"] = "catalog"


class PreviewCall(Strict):
    tool: Literal["preview"] = "preview"
    asset: AssetCode
    project_code: ProjectCode


class QualityCall(Strict):
    tool: Literal["quality"] = "quality"
    asset: AssetCode
    rule_id: Code


class StatisticsCall(Strict):
    tool: Literal["statistics"] = "statistics"


ToolCall = Annotated[
    KnowledgeCall | CatalogCall | PreviewCall | QualityCall | StatisticsCall,
    Field(discriminator="tool"),
]


class ExpertPlan(Strict):
    calls: list[ToolCall] = Field(min_length=1, max_length=32)


class ToolScope(Strict):
    project_codes: list[ProjectCode] = Field(default_factory=list)
    system_code: str | None = None
    data_batch_id: str | None = None
    asset: AssetCode | None = None
    asset_version: str | None = None
    fields: list[str] = Field(default_factory=list)


class AssetRef(Strict):
    kind: Literal["asset"] = "asset"
    project_code: ProjectCode
    asset: AssetCode
    asset_version: str
    row_ref: str | None = None


class QualityRef(Strict):
    kind: Literal["quality_check"] = "quality_check"
    check_id: UUID


Reference = Annotated[ClauseRef | AssetRef | QualityRef, Field(discriminator="kind")]


class ToolResult(Strict):
    status: ToolStatus
    scope: ToolScope
    data: dict[str, JsonValue] = Field(default_factory=dict)
    evidence_refs: list[Reference] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    retryable: bool = False


class Observation(Strict):
    tool: ToolName
    result: ToolResult


class ExpertResult(Strict):
    status: ToolStatus
    tools: list[Observation] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    pause_reason: str | None = None
    permanent_failure: bool = False
    required_reservation: str | None = None
    reservation_ceilings: tuple[int, int] | None = None


class RoundResult(Strict):
    task_id: UUID
    requirement_version_id: UUID
    round_number: int
    status: Literal["ready", "insufficient", "paused"]
    pause_reason: str | None = None
    required_reservation: str | None = None
    reservation_ceilings: tuple[int, int] | None = None
    experts: dict[ExpertName, ExpertResult] = Field(default_factory=dict)
    solution_fit: SolutionFit | None = None
