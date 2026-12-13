from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Group = Literal["qa", "diagnosis"]
Behavior = Literal["answered", "insufficient_evidence", "needs_clarification", "partial"]
Status = Literal["ok", "not_applicable", "scoring_failed", "subject_failed"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Span(Record):
    version_id: UUID
    region_id: str
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def nonempty(self):
        if self.end <= self.start:
            raise ValueError("Evidence span must be nonempty")
        return self

    @property
    def region(self):
        return self.version_id, self.region_id


class Evidence(Span):
    text: str
    title: str | None = None
    version_no: int | None = None
    project_code: str | None = None
    system_code: str | None = None

    @model_validator(mode="after")
    def exact_length(self):
        if len(self.text) != self.end - self.start:
            raise ValueError("Evidence text and offsets disagree")
        return self


class Citation(Record):
    id: str
    excerpt: str
    span: Span | None = None
    verified: bool | None = None


class RunSnapshot(Record):
    group: Group
    state: str
    source_id: UUID | None = None
    captured_at: datetime | None = None
    corpus_id: UUID | None = None
    requirement_version_id: UUID | None = None
    requirement_version_no: int | None = None
    evaluation_question: str | None = None
    requirement_fields: dict[str, str] = Field(default_factory=dict)
    requirement_constraints: dict[str, list[str]] = Field(default_factory=dict)
    subject_input: str | dict | None = None
    answer: str | dict | None = None
    behavior: Behavior | None = None
    context_kind: Literal["model", "report_builder"] | None = None
    generation_settings: dict = Field(default_factory=dict)
    context: list[Evidence] | None = None
    retrieval: list[dict[str, list[Span]]] | None = None
    citations: list[Citation] | None = None
    conclusions: set[str] | None = None
    dimensions: dict[str, str] | None = None
    fit_rows: list[dict] = Field(default_factory=list)
    subquestions: dict[str, Behavior] | None = None
    clarification_targets: set[str] | None = None
    diagnostics: dict = Field(default_factory=dict)
    extracted_fields: set[str] = Field(default_factory=set)
    scoring_versions: dict | None = None

    @property
    def actual_behavior(self):
        if self.behavior is not None:
            return self.behavior
        if self.state in ("answered", "insufficient_evidence", "needs_clarification", "partial"):
            return self.state
        return None


class Benchmark(Record):
    required_evidence: list[Span] = Field(default_factory=list)
    optional_evidence: list[Span] = Field(default_factory=list)
    required_conclusions: set[str] = Field(default_factory=set)
    forbidden_conclusions: set[str] | None = None
    dimensions: dict[str, str] = Field(default_factory=dict)
    expected_behavior: Behavior | None = None
    subquestions: dict[str, Behavior] = Field(default_factory=dict)
    clarification_targets: set[str] = Field(default_factory=set)
    rubric: dict[str, str] = Field(default_factory=dict)


class Result(Record):
    status: Status = "ok"
    value: float | int | None = Field(default=None, ge=0, allow_inf_nan=False)
    reason: str | None = None
    details: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_status(self):
        if self.status == "ok" and self.value is None and not self.details:
            raise ValueError("Successful metrics require a value or diagnostic details")
        if self.status != "ok" and (self.value is not None or not self.reason):
            raise ValueError("Non-success metrics require a reason and cannot have a score")
        return self
