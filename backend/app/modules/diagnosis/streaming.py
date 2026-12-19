import asyncio
import json
import re

from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from sqlalchemy import select, text
from starlette.concurrency import run_in_threadpool

from app.database import session_scope
from app.modules.diagnosis import progress, service
from app.modules.diagnosis.models import DiagnosisEvent
from app.modules.identity import security
from app.modules.identity.api import _cookie_token, _operation
from app.modules.identity.errors import IdentityError, invalid_input
from app.modules.resources import access
from app.modules.resources.models import RequirementVersion

POLL_SECONDS = 1
HEARTBEAT_SECONDS = 10
MAX_SEQUENCE = 2**63 - 1


def _cursor(request):
    value = request.headers.get("last-event-id", "0")
    if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) > MAX_SEQUENCE:
        raise invalid_input("进度序号格式无效")
    return int(value)


def _frame(name, data, sequence=None):
    event_id = f"id: {sequence}\n" if sequence is not None else ""
    encoded = json.dumps(jsonable_encoder(data), ensure_ascii=False, separators=(",", ":"))
    return f"{event_id}event: {name}\ndata: {encoded}\n\n"


def _read(token, task_id, after, check_history=False):
    with session_scope() as session:
        actor = security.authenticated(session, token, refresh_activity=False)
        task = service.task_by_id(session, task_id)
        view = service.task_view(session, actor.id, task)
        high = task.event_sequence
        effective_cursor = after if after <= high else 0
        next_event = session.scalar(
            select(DiagnosisEvent)
            .where(
                DiagnosisEvent.task_id == task.id,
                DiagnosisEvent.sequence > effective_cursor,
                DiagnosisEvent.sequence <= high,
            )
            .order_by(DiagnosisEvent.sequence)
            .limit(1)
        )
        snapshot = view | {
            "sequence": high,
            "progress": progress.visible_progress(session, actor.id, task),
        }
        event = None
        if next_event:
            payload = progress.project_payload(
                session, actor.id, task, next_event.payload, sequence=next_event.sequence
            )
            event = (next_event.sequence, next_event.created_at, payload)
        history = (
            progress.visible_history_keys(session, actor.id, task, effective_cursor)
            if check_history
            else None
        )
        return snapshot, event, history


def _cleaned_high(session, actor_id, task_id):
    row = session.execute(
        text("""
            SELECT intake_id, requirement_version_id, last_sequence
            FROM retention_diagnosis_gap WHERE task_id = :task_id
        """),
        {"task_id": task_id},
    ).first()
    if row is None:
        return None
    service.own_intake(session, actor_id, row.intake_id)
    version = session.get(RequirementVersion, row.requirement_version_id)
    if version is None:
        return None
    access.require_read(session, actor_id, access.scope_for(session, version))
    return row.last_sequence


def _read_cleaned(token, task_id):
    with session_scope() as session:
        try:
            actor = security.authenticated(session, token, refresh_activity=False)
            return _cleaned_high(session, actor.id, task_id)
        except IdentityError:
            return None


async def _cleaned_stream(cursor, high):
    if cursor > high:
        yield _frame("reset", {"cursor": 0})
        cursor = 0
    if high > cursor:
        yield _frame("gap", {"from": cursor + 1, "to": high}, high)
    yield _frame("retention_removed", {"last_sequence": high})


async def _stream(token, task_id, cursor):
    previous = None
    prefer_event = False
    history_through = 0
    history_keys = []
    sent_evidence = False
    uptime = asyncio.get_running_loop().time
    heartbeat = uptime() + HEARTBEAT_SECONDS
    history_check = 0
    while True:
        try:
            snapshot, event, allowed = await run_in_threadpool(
                _read, token, task_id, cursor, uptime() >= history_check
            )
        except IdentityError as error:
            if error.status not in {401, 403, 404}:
                raise
            if error.status == 404:
                high = await run_in_threadpool(_read_cleaned, token, task_id)
                if high is not None:
                    async for frame in _cleaned_stream(cursor, high):
                        yield frame
                    return
            yield _frame("access_revoked", {"message": "当前账号已无法读取任务进度"})
            return
        high = snapshot["sequence"]
        if cursor > high:
            cursor = 0
            previous = None
            prefer_event = False
            history_through, history_keys, sent_evidence, history_check = 0, [], False, 0
            yield _frame("reset", {"cursor": 0})
            continue
        if allowed is not None:
            history_check = uptime() + POLL_SECONDS
            if previous is None or allowed != history_keys or sent_evidence:
                history_through, history_keys, sent_evidence = cursor, allowed, False
        snapshot |= {"evidence_through": history_through, "visible_evidence_keys": history_keys}
        pending = event is not None or high > cursor
        if snapshot != previous and (not prefer_event or not pending):
            previous = snapshot
            prefer_event = True
            yield _frame("snapshot", snapshot)
            continue
        if event is not None:
            sequence, at, payload = event
            if sequence > cursor + 1:
                start = cursor + 1
                cursor = sequence - 1
                yield _frame("gap", {"from": start, "to": cursor}, cursor)
                continue
            if payload is None:
                yield _frame("cursor", {}, sequence)
            else:
                sent_evidence = sent_evidence or bool(payload.get("evidence"))
                name = "revision" if payload.get("kind") == "revision" else "progress"
                yield _frame(name, payload | {"created_at": at}, sequence)
            cursor = sequence
            prefer_event = False
            continue
        if high > cursor:
            yield _frame("gap", {"from": cursor + 1, "to": high}, high)
            cursor = high
            prefer_event = False
        if uptime() >= heartbeat:
            yield ": keep-alive\n\n"
            heartbeat = uptime() + HEARTBEAT_SECONDS
        await asyncio.sleep(POLL_SECONDS)


def response(request, task_id):
    after = _cursor(request)
    with _operation(request) as (session, actor):
        try:
            service.task_view(session, actor.id, service.task_by_id(session, task_id))
        except IdentityError as error:
            high = _cleaned_high(session, actor.id, task_id) if error.status == 404 else None
            if high is None:
                raise
            stream = _cleaned_stream(after, high)
        else:
            stream = _stream(_cookie_token(request), task_id, after)
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
