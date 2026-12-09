from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import StringConstraints

from app.modules.identity import admin
from app.modules.identity.api import PREFIX, Payload, _operation, require_same_origin
from app.modules.operations import business_retention

router = APIRouter(prefix=f"{PREFIX}/admin/retention", dependencies=[Depends(require_same_origin)])
Kind = Literal["requirement-version", "document-version", "report-version", "diagnosis"]
Action = Literal["mark", "undo", "purge"]


class Confirmation(Payload):
    token: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    reason: Annotated[str, StringConstraints(max_length=1000)]


@router.get("/storage")
def storage(request: Request):
    from app.modules.operations.technical_logs import storage_usage

    with _operation(request) as (session, actor):
        admin.require_admin(session, actor)
        return business_retention.storage(session) | {
            "technical_logs": {"bytes": storage_usage()},
        }


@router.get("/business/{kind}")
def business_rows(request: Request, kind: Kind, offset: Annotated[int, Query(ge=0)] = 0):
    with _operation(request) as (session, actor):
        admin.require_admin(session, actor)
        return business_retention.rows(session, kind, offset)


@router.get("/business/{kind}/{identifier}")
def business_preview(request: Request, kind: Kind, identifier: UUID):
    with _operation(request) as (session, actor):
        admin.require_admin(session, actor)
        return business_retention.preview(session, kind, identifier)


@router.post("/business/{kind}/{identifier}/{action}")
def business_apply(
    request: Request, kind: Kind, identifier: UUID, action: Action, data: Confirmation
):
    with _operation(request, admin_write=True, retention_confirmation=True) as (session, actor):
        admin.require_admin(session, actor)
        return business_retention.apply(
            session,
            actor.id,
            kind,
            identifier,
            action,
            data.token,
            data.reason,
        )
