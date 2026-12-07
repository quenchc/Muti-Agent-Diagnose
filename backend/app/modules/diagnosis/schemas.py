from datetime import date
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.modules.diagnosis.fit_types import DimensionName
from app.modules.resources.api import ProjectCode, Revision

Text = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=2_000, pattern=r"^[^\x00]*$")
]
Utterance = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000, pattern=r"^[^\x00]+$"),
]
Label = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=160, pattern=r"^[^\x00]*$")
]
Category = Literal["milestone", "research", "production", "quality", "catalog", "other"]
Output = Literal["reuse", "assets", "risks", "preview", "design"]
Operation = Literal["read_summary", "copy_detail", "write_back", "replace", "other"]
Grain = Literal["summary", "project_detail", "record_detail"]
Priority = Literal["required", "negotiable"]
Projects = Annotated[list[ProjectCode], Field(max_length=50)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Audience(Strict):
    id: UUID = Field(default_factory=uuid4)
    audience: Label = ""
    project_codes: Projects = Field(default_factory=list)
    customer_codes: list[Label] = Field(default_factory=list, max_length=50)
    scope: Label = ""
    grain: Grain | None = None
    priority: Priority | None = None
    suggested_priority: Priority = "negotiable"


class Item(Strict):
    id: UUID = Field(default_factory=uuid4)
    text: Text = ""
    priority: Priority | None = None
    suggested_priority: Priority = "negotiable"
    assets: list[Label] = Field(default_factory=list, max_length=30)
    fit_dimension: Label = ""
    min_sources: Literal[1, 2] = 1


class Quality(Strict):
    operations: list[Operation] = Field(default_factory=list, max_length=5)
    authoritative_system: Label = ""
    unknowns: Text = ""
    other: Text = ""


class Period(Strict):
    kind: Literal["month", "quarter", "custom"]
    value: Label = ""
    start: date | None = None
    end: date | None = None


class Card(Strict):
    goal: Text = ""
    audience_context: Text = ""
    scope_text: Text = ""
    project_codes: Projects = Field(default_factory=list)
    across_projects: bool | None = None
    data_categories: list[Category] = Field(default_factory=list, max_length=6)
    expected_outputs: list[Output] = Field(default_factory=list, max_length=5)
    audiences: list[Audience] = Field(default_factory=list, max_length=50)
    items: list[Item] = Field(default_factory=list, max_length=50)
    quality: Quality = Field(default_factory=Quality)
    multiple_customers: bool = False
    customer_codes: list[Label] = Field(default_factory=list, max_length=50)
    needs_quality_check: bool = False
    needs_delivery_rate: bool = False
    batch_id: Label | None = None
    period: Period | None = None
    fit_exclusions: list[DimensionName] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def unique_rows(self):
        for rows in (self.audiences, self.items):
            if len({row.id for row in rows}) != len(rows):
                raise ValueError("行编号重复")
        return self


class Start(Strict):
    qa_session_id: UUID | None = None
    text: Text = ""


class Recommendation(Strict):
    text: Utterance


class Change(Strict):
    revision: Revision
    changes: dict = Field(default_factory=dict, max_length=len(Card.model_fields))
    attachment_ids: list[UUID] | None = Field(default=None, max_length=10)


class SendMessage(Recommendation):
    revision: Revision


class Resolve(Strict):
    revision: Revision
    field: Label
    choice: Literal["keep", "replace", "audience_only", "include_projects"]


class Confirm(Strict):
    revision: Revision


class SubmitIntake(Confirm):
    intake_id: UUID


class ApplyReportDraft(Confirm):
    intake_id: UUID


class Attachment(Strict):
    version_id: UUID


class Reply(Recommendation):
    id: UUID
