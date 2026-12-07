from datetime import date

from fastapi import APIRouter, Depends, Request

from app.modules.governance import calendar as service
from app.modules.governance.calendar import (
    DeleteExceptionRequest,
    UpdateSlaSettingsRequest,
    UpsertExceptionRequest,
)
from app.modules.identity.api import PREFIX, _operation, require_same_origin

calendar_router = APIRouter(
    prefix=f"{PREFIX}/admin/calendar", dependencies=[Depends(require_same_origin)]
)


@calendar_router.get("/access")
def calendar_access(request: Request):
    with _operation(request) as (session, actor):
        return service.calendar_access(session, actor.id)


@calendar_router.get("")
def read_calendar(request: Request):
    with _operation(request) as (session, actor):
        return service.get_calendar(session, actor.id)


@calendar_router.patch("/settings")
def update_settings(request: Request, payload: UpdateSlaSettingsRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.update_sla_days(session, actor.id, payload)


@calendar_router.put("/exceptions/{day}")
def upsert_exception(request: Request, day: date, payload: UpsertExceptionRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.upsert_exception(session, actor.id, day, payload)


@calendar_router.delete("/exceptions/{day}")
def delete_exception(request: Request, day: date, payload: DeleteExceptionRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.delete_exception(session, actor.id, day, payload.reason)
