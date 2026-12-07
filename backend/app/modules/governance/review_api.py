from uuid import UUID

from fastapi import APIRouter, Depends, Request

from app.modules.governance import review_service as service
from app.modules.governance.review_service import (
    ReassignItemRequest,
    StartReviewRequest,
    SubmitOpinionRequest,
    WithdrawReviewRequest,
)
from app.modules.identity.api import PREFIX, _operation, require_same_origin

review_router = APIRouter(prefix=f"{PREFIX}/reviews", dependencies=[Depends(require_same_origin)])


@review_router.get("")
def list_reviews(request: Request):
    with _operation(request) as (session, actor):
        return service.list_reviews(session, actor.id)


@review_router.post("", status_code=201)
def start_review(request: Request, payload: StartReviewRequest):
    with _operation(request, admin_write=True) as (session, actor):
        task = service.start_review_for_report(
            session,
            actor.id,
            payload.report_version_id,
            triggers=payload.triggers,
            material_ids_by_role=payload.material_ids_by_role,
        )
        return service.serialize_task(session, actor.id, task)


@review_router.get("/{task_id}")
def get_review(request: Request, task_id: UUID):
    with _operation(request) as (session, actor):
        return service.get_review(session, actor.id, task_id)


@review_router.post("/{task_id}/items/{item_id}/opinion")
def submit_opinion(request: Request, task_id: UUID, item_id: UUID, payload: SubmitOpinionRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.submit_opinion(session, actor.id, task_id, item_id, payload)


@review_router.post("/{task_id}/items/{item_id}/reassign")
def reassign_item(request: Request, task_id: UUID, item_id: UUID, payload: ReassignItemRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.reassign_item(session, actor.id, task_id, item_id, payload)


@review_router.post("/{task_id}/withdraw")
def withdraw_review(request: Request, task_id: UUID, payload: WithdrawReviewRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.withdraw_review(session, actor.id, task_id, payload)
