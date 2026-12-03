from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import Field, StringConstraints, field_validator

from app.modules.identity import security
from app.modules.identity.api import (
    PREFIX,
    Payload,
    _expected_account,
    _operation,
    require_same_origin,
)
from app.modules.knowledge.api import SystemCode
from app.modules.qa import service
from app.modules.qa.generation import Preference
from app.modules.resources.api import ProjectCode

router = APIRouter(prefix=f"{PREFIX}/qa/sessions", dependencies=[Depends(require_same_origin)])


class NewSession(Payload):
    project_codes: list[ProjectCode] = Field(default_factory=list, max_length=50)


class SessionPreference(Payload):
    preference: Preference


class NewQuestion(Payload):
    id: UUID
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000)]

    @field_validator("query")
    @classmethod
    def reject_nul(cls, query):
        if "\x00" in query:
            raise ValueError("问题含有无效字符")
        return query


class Clarification(Payload):
    project_code: ProjectCode
    system_code: SystemCode


class Retry(Payload):
    after: Annotated[int, Field(ge=0, le=2_147_483_646, strict=True)]
    option: Clarification | None = None


@contextmanager
def _authenticated_write(request):
    with _operation(request) as (session, actor):
        security.verify_account_context(actor, _expected_account(request))
        yield session, actor


@router.get("")
def list_sessions(request: Request):
    with _operation(request) as (session, actor):
        return service.list_sessions(session, actor.id)


@router.post("", status_code=201)
def create_session(request: Request, data: NewSession):
    with _authenticated_write(request) as (session, actor):
        return service.summary(service.create_session(session, actor.id, data.project_codes))


@router.get("/{session_id}")
def read_session(request: Request, session_id: UUID):
    with _operation(request) as (session, actor):
        conversation = service.owned_session(session, actor.id, session_id)
        return service.detail(session, actor.id, conversation)


@router.put("/{session_id}/preference")
def preference(request: Request, session_id: UUID, data: SessionPreference):
    with _authenticated_write(request) as (session, actor):
        conversation = service.owned_session(session, actor.id, session_id)
        conversation.preference = data.preference
        return service.summary(conversation)


@router.post("/{session_id}/questions")
def ask(request: Request, session_id: UUID, data: NewQuestion):
    with _authenticated_write(request) as (session, actor):
        actor_id = actor.id
        conversation = service.owned_session(session, actor_id, session_id)
        created = service.submit(session, conversation, data.id, data.query)
    if created:
        service.run(actor_id, session_id, data.id, 0, None, lambda: _authenticated_write(request))
    return read_session(request, session_id)


@router.post("/{session_id}/questions/{question_id}/retry")
def retry(request: Request, session_id: UUID, question_id: UUID, data: Retry):
    with _authenticated_write(request) as (session, actor):
        actor_id = actor.id
        service.owned_session(session, actor_id, session_id)
    service.run(
        actor_id,
        session_id,
        question_id,
        data.after,
        data.option,
        lambda: _authenticated_write(request),
    )
    return read_session(request, session_id)
