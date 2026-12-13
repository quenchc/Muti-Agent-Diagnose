from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field

from app.modules.identity import admin
from app.modules.identity.api import PREFIX, Payload, Reason, _operation, require_same_origin
from app.modules.operations import evaluation_retention

router = APIRouter(
    prefix=f"{PREFIX}/admin/retention/evaluations", dependencies=[Depends(require_same_origin)]
)


class EvaluationPreviewPayload(Payload):
    batch_ids: Annotated[list[UUID], Field(min_length=1)]


class EvaluationPurgePayload(Payload):
    preview_id: UUID
    reason: Reason


@router.get("")
def list_batches(request: Request):
    with _operation(request) as (session, actor):
        admin.require_admin(session, actor)
        return evaluation_retention.list_batches(session)


@router.get("/{batch_id}/cases")
def development_cases(request: Request, batch_id: UUID, offset: Annotated[int, Query(ge=0)] = 0):
    with _operation(request) as (session, actor):
        admin.require_admin(session, actor)
        from app.modules.evaluation import results
        from app.modules.evaluation.models import Batch

        batch = session.get(Batch, batch_id)
        if batch and batch.plan_id:
            results.read(session, actor.id, batch_id)
        return evaluation_retention.development_cases(session, batch_id, offset)


@router.post("/preview")
def preview(request: Request, data: EvaluationPreviewPayload):
    with _operation(request, admin_write=True) as (session, actor):
        admin.require_admin(session, actor)
        return evaluation_retention.preview(session, actor.id, data.batch_ids)


@router.post("/purge")
def purge(request: Request, data: EvaluationPurgePayload):
    with _operation(request, admin_write=True) as (session, actor):
        admin.require_admin(session, actor)
        return evaluation_retention.purge(session, actor.id, data.preview_id, data.reason)
