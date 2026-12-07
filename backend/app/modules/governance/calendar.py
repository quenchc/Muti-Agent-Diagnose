from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field, StringConstraints
from sqlalchemy import Date, DateTime, ForeignKey, Integer, SmallInteger, Text, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.database import Base
from app.modules.governance.schemas import StrictModel
from app.modules.identity.access import has_permission
from app.modules.identity.audit import record
from app.modules.identity.errors import not_found

try:
    SHANGHAI = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - fallback when OS tzdata is absent
    SHANGHAI = timezone(timedelta(hours=8))

SECONDS_PER_WORKDAY = 86_400
DEFAULT_SLA_DAYS = 3
ExceptionKind = Literal["holiday", "workday"]
ReasonText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=500, pattern=r"^[^\x00]+$"),
]
NoteText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=200, pattern=r"^[^\x00]*$"),
]


class WorkCalendarConfig(Base):
    __tablename__ = "work_calendar_config"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    review_sla_days: Mapped[int] = mapped_column(Integer, default=DEFAULT_SLA_DAYS)
    updated_by: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkCalendarException(Base):
    __tablename__ = "work_calendar_exception"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, default="")
    updated_by: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UpdateSlaSettingsRequest(StrictModel):
    review_sla_days: Annotated[int, Field(ge=1, le=60)]
    reason: ReasonText


class UpsertExceptionRequest(StrictModel):
    kind: ExceptionKind
    note: NoteText = ""
    reason: ReasonText


class DeleteExceptionRequest(StrictModel):
    reason: ReasonText


def _to_shanghai(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC).astimezone(SHANGHAI)
    return moment.astimezone(SHANGHAI)


def is_workday(day: date, exceptions: Mapping[date, str]) -> bool:
    """Exception date overrides weekday rule; default Mon-Fri working, Sat-Sun off."""
    override = exceptions.get(day)
    if override is not None:
        return override == "workday"
    return day.weekday() < 5


def work_seconds_between(start: datetime, end: datetime, exceptions: Mapping[date, str]) -> int:
    """Count elapsed seconds strictly on enterprise working days in Asia/Shanghai."""
    s = _to_shanghai(start)
    e = _to_shanghai(end)
    if e <= s:
        return 0
    total = 0.0
    cursor = s
    while cursor < e:
        day = cursor.date()
        next_midnight = datetime.combine(day + timedelta(days=1), time.min, tzinfo=SHANGHAI)
        segment_end = min(e, next_midnight)
        if is_workday(day, exceptions):
            total += (segment_end - cursor).total_seconds()
        cursor = segment_end
    return int(round(total))


def add_work_seconds(start: datetime, seconds: int, exceptions: Mapping[date, str]) -> datetime:
    """Advance `start` by `seconds` of working-day wall time in Asia/Shanghai."""
    cursor = _to_shanghai(start)
    remaining = max(0, int(seconds))
    if remaining == 0:
        return cursor
    # Guard against absurd calendars (e.g., all holidays)
    for _ in range(365 * 10):
        day = cursor.date()
        next_midnight = datetime.combine(day + timedelta(days=1), time.min, tzinfo=SHANGHAI)
        if not is_workday(day, exceptions):
            cursor = next_midnight
            continue
        available = int(round((next_midnight - cursor).total_seconds()))
        if remaining <= available:
            return cursor + timedelta(seconds=remaining)
        remaining -= available
        cursor = next_midnight
    raise RuntimeError("Exceeded maximum calendar search window")


def compute_due_at(
    active_since: datetime | None,
    elapsed_work_seconds: int,
    sla_days: int,
    exceptions: Mapping[date, str],
) -> datetime | None:
    if active_since is None:
        return None
    remaining = max(0, sla_days * SECONDS_PER_WORKDAY - max(0, elapsed_work_seconds))
    return add_work_seconds(active_since, remaining, exceptions)


def load_calendar(session: Session) -> tuple[int, dict[date, str]]:
    cfg = session.get(WorkCalendarConfig, 1)
    sla_days = cfg.review_sla_days if cfg is not None else DEFAULT_SLA_DAYS
    exceptions = {
        row.day: row.kind
        for row in session.scalars(
            select(WorkCalendarException).order_by(WorkCalendarException.day)
        )
    }
    return sla_days, exceptions


def calendar_access(session: Session, actor_id: UUID) -> dict[str, bool]:
    return {"manage_work_calendar": has_permission(session, actor_id, "manage_work_calendar")}


def _require_manager(session: Session, actor_id: UUID) -> None:
    if not has_permission(session, actor_id, "manage_work_calendar"):
        raise not_found()


def get_calendar(session: Session, actor_id: UUID) -> dict:
    _require_manager(session, actor_id)
    cfg = session.get(WorkCalendarConfig, 1)
    rows = list(session.scalars(select(WorkCalendarException).order_by(WorkCalendarException.day)))
    return {
        "review_sla_days": cfg.review_sla_days if cfg else DEFAULT_SLA_DAYS,
        "exceptions": [
            {
                "day": row.day.isoformat(),
                "kind": row.kind,
                "note": row.note,
                "updated_by": row.updated_by,
                "updated_at": row.updated_at,
            }
            for row in rows
        ],
    }


def update_sla_days(session: Session, actor_id: UUID, payload: UpdateSlaSettingsRequest) -> dict:
    _require_manager(session, actor_id)
    now = datetime.now(UTC)
    cfg = session.get(WorkCalendarConfig, 1, with_for_update=True)
    before = {"review_sla_days": cfg.review_sla_days if cfg else DEFAULT_SLA_DAYS}
    if cfg is None:
        cfg = WorkCalendarConfig(
            id=1, review_sla_days=payload.review_sla_days, updated_by=actor_id, updated_at=now
        )
        session.add(cfg)
    else:
        cfg.review_sla_days = payload.review_sla_days
        cfg.updated_by = actor_id
        cfg.updated_at = now
    session.flush()
    record(
        session,
        actor_id,
        "calendar.sla_days.update",
        "work_calendar_config",
        "1",
        payload.reason,
        before=before,
        after={"review_sla_days": cfg.review_sla_days},
    )
    return get_calendar(session, actor_id)


def upsert_exception(
    session: Session, actor_id: UUID, day: date, payload: UpsertExceptionRequest
) -> dict:
    _require_manager(session, actor_id)
    now = datetime.now(UTC)
    existing = session.get(WorkCalendarException, day, with_for_update=True)
    before = {"kind": existing.kind, "note": existing.note} if existing else None
    if existing is None:
        session.add(
            WorkCalendarException(
                day=day,
                kind=payload.kind,
                note=payload.note,
                updated_by=actor_id,
                updated_at=now,
            )
        )
    else:
        existing.kind = payload.kind
        existing.note = payload.note
        existing.updated_by = actor_id
        existing.updated_at = now
    session.flush()
    record(
        session,
        actor_id,
        "calendar.exception.upsert",
        "work_calendar_exception",
        day.isoformat(),
        payload.reason,
        before=before,
        after={"day": day.isoformat(), "kind": payload.kind, "note": payload.note},
    )
    return get_calendar(session, actor_id)


def delete_exception(session: Session, actor_id: UUID, day: date, reason: str) -> dict:
    _require_manager(session, actor_id)
    existing = session.get(WorkCalendarException, day, with_for_update=True)
    if existing is None:
        raise not_found()
    before = {"day": day.isoformat(), "kind": existing.kind, "note": existing.note}
    session.delete(existing)
    session.flush()
    record(
        session,
        actor_id,
        "calendar.exception.delete",
        "work_calendar_exception",
        day.isoformat(),
        reason,
        before=before,
        after=None,
    )
    return get_calendar(session, actor_id)
