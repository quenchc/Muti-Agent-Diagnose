from datetime import date
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import Field, model_validator

from app.modules.identity.api import PREFIX, Payload, _operation, require_same_origin
from app.modules.knowledge import source_rules, source_selection
from app.modules.knowledge.api import RegionId, SystemCode
from app.modules.resources.api import ProjectCode, Revision

router = APIRouter(prefix=PREFIX, dependencies=[Depends(require_same_origin)])
RULES = "/admin/knowledge/source-rules"
Code = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,79}$")]
Authority = Literal["capability", "catalog", "policy", "other"]
ProjectType = Literal["research", "production", "handoff"]
RegionCode = Literal["CN", "overseas"]


class Interval(Payload):
    valid_from: date
    valid_until: date | None = None

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if self.valid_until is not None and self.valid_until < self.valid_from:
            raise ValueError("Effective period ends before the start date")
        return self


class Statement(Interval):
    region_id: RegionId
    topic: Code
    fact_key: Code
    source_kind: Authority | Literal["historical_report"]
    value: Annotated[str, Field(min_length=1, max_length=300)]
    quote: Annotated[str, Field(min_length=1, max_length=300)]
    quote_start: Annotated[int | None, Field(ge=0)] = None
    reviewed: bool = False
    replaces: UUID | None = None


class Fact(Payload):
    project_code: ProjectCode
    topic: Code
    fact_key: Code
    system_code: SystemCode | None = None


class Resolution(Payload):
    as_of: date
    facts: Annotated[list[Fact], Field(min_length=1, max_length=50)]


class Rule(Interval):
    topic: Code
    fact_keys: Annotated[list[Code], Field(max_length=50)] = Field(default_factory=list)
    project_codes: Annotated[list[ProjectCode], Field(max_length=100)] = Field(default_factory=list)
    project_types: Annotated[list[ProjectType], Field(max_length=3)] = Field(default_factory=list)
    regions: Annotated[list[RegionCode], Field(max_length=2)] = Field(default_factory=list)
    exclude_project_codes: Annotated[list[ProjectCode], Field(max_length=100)] = Field(
        default_factory=list
    )
    exclude_project_types: Annotated[list[ProjectType], Field(max_length=3)] = Field(
        default_factory=list
    )
    exclude_regions: Annotated[list[RegionCode], Field(max_length=2)] = Field(default_factory=list)
    priority: Annotated[int, Field(ge=1, le=100)] = 10
    order: Annotated[list[Authority], Field(min_length=1, max_length=4)]
    reason: Annotated[str, Field(min_length=1, max_length=500)]
    replaces: UUID | None = None


class Edit(Rule):
    revision: Revision


class Sample(Fact):
    as_of: date


class Trial(Payload):
    revision: Revision
    samples: Annotated[list[Sample], Field(min_length=1, max_length=20)]


class Publish(Payload):
    revision: Revision


@router.post("/admin/knowledge/versions/{version_id}/source-statements", status_code=201)
def register(request: Request, version_id: UUID, data: Statement):
    with _operation(request, admin_write=True) as (session, actor):
        return source_selection.add_statement(session, actor.id, version_id, data)


@router.post("/knowledge/sources/resolve")
def resolve(request: Request, data: Resolution):
    with _operation(request) as (session, actor):
        return source_selection.resolve(session, actor.id, data)


@router.get(RULES)
def list_rules(request: Request):
    with _operation(request) as (session, actor):
        return source_rules.list_rules(session, actor.id)


@router.post(RULES, status_code=201)
def draft(request: Request, data: Rule):
    with _operation(request, admin_write=True) as (session, actor):
        return source_rules.create(session, actor.id, data)


@router.patch(RULES + "/{rule_id}")
def edit(request: Request, rule_id: UUID, data: Edit):
    with _operation(request, admin_write=True) as (session, actor):
        return source_rules.edit(session, actor.id, rule_id, data)


@router.post(RULES + "/{rule_id}/trial")
def trial(request: Request, rule_id: UUID, data: Trial):
    with _operation(request, admin_write=True) as (session, actor):
        return source_rules.trial(session, actor.id, rule_id, data)


@router.post(RULES + "/{rule_id}/publish")
def publish(request: Request, rule_id: UUID, data: Publish):
    with _operation(request, admin_write=True) as (session, actor):
        return source_rules.publish(session, actor.id, rule_id, data.revision, Sample)
