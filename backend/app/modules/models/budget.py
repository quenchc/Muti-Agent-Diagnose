from datetime import date
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Integer,
    Numeric,
    Text,
    Uuid,
    cast,
    column,
    func,
    select,
    table,
)
from sqlalchemy.dialects.postgresql import JSONB, insert

from app.modules.diagnosis.models import DiagnosisTask
from app.modules.identity.access import has_permission
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.models.ledger import (
    MODEL_ID,
    MONTHLY_LIMIT,
    SCOPE_LIMITS,
    has_recovery_state,
    recovered_month_limit,
    recovery_billing_ready,
)
from app.modules.resources import access as resource_access
from app.modules.resources.models import RequirementVersion

MONTHLY = table("model_budget_month", column("month", Date), column("amount", Numeric))
TASK_LIMITS = table("diagnosis_budget_limit", column("task_id", Uuid), column("amount", Numeric))
LEDGER = table(
    "model_call_ledger",
    column("call_id", Uuid),
    column("attempt", Integer),
    column("task_or_batch_id", Text),
    column("scope", Text),
    column("price_id", BigInteger),
    column("dispatch_intended_at", DateTime(timezone=True)),
    column("month", Date),
    column("reserved", Numeric),
    column("actual", Numeric),
    column("status", Text),
    column("usage", JSONB),
    column("provider_response_id", Text),
)
PRICE_FIELDS = (
    "peak_cached",
    "peak_uncached",
    "peak_output",
    "off_peak_cached",
    "off_peak_uncached",
    "off_peak_output",
)
PRICES = table(
    "model_price",
    column("id", BigInteger),
    column("model", Text),
    column("source_url", Text),
    column("effective_from", DateTime(timezone=True)),
    column("effective_until", DateTime(timezone=True)),
    *(column(name, Numeric) for name in PRICE_FIELDS),
)
RECONCILABLE = ("awaiting_receipt", "awaiting_reconciliation", "unknown")
PAGE_SIZE = 50


def permissions(session, actor_id):
    return {
        key: has_permission(session, actor_id, key) for key in ("manage_budget", "raise_task_limit")
    }


def require(session, actor, permission):
    if not has_permission(session, actor, permission):
        raise not_found()


def month_now(session, at=None) -> date:
    stamp = func.clock_timestamp() if at is None else at
    return session.scalar(
        select(
            cast(
                func.date_trunc("month", func.timezone("Asia/Shanghai", stamp)),
                Date,
            )
        )
    )


def _month_text(month):
    return month.isoformat()[:7]


def parse_month(value: str) -> date:
    try:
        return date.fromisoformat(value + "-01")
    except ValueError:
        raise invalid_input("月份应为 YYYY-MM 格式") from None


def money(value: Decimal) -> str:
    return format(value, "f")


def _lock(session):
    session.execute(select(func.pg_advisory_xact_lock(731148, 102)))


def monthly_limit(session, month):
    override = session.scalar(
        select(MONTHLY.c.amount)
        .where(MONTHLY.c.month <= month)
        .order_by(MONTHLY.c.month.desc())
        .limit(1)
    )
    return MONTHLY_LIMIT if override is None else override


def _dispatch_limit(session, month, configured):
    connection = session.connection().connection.driver_connection
    if not has_recovery_state(connection):
        return configured
    if not recovery_billing_ready(connection):
        return Decimal(0)
    verified_limit = recovered_month_limit(connection, month)
    return configured if verified_limit is None else min(configured, verified_limit)


def task_limit(session, task_id):
    override = session.scalar(select(TASK_LIMITS.c.amount).where(TASK_LIMITS.c.task_id == task_id))
    return SCOPE_LIMITS["diagnosis"] if override is None else override


def _for_task(task_id):
    return LEDGER.c.scope == "diagnosis", LEDGER.c.task_or_batch_id == str(task_id)


def _totals(session, *criteria):
    columns = LEDGER.c
    actual, reserved, pending, attempts = session.execute(
        select(
            func.coalesce(func.sum(columns.actual), 0),
            func.coalesce(func.sum(columns.reserved).filter(columns.actual.is_(None)), 0),
            func.coalesce(func.sum(columns.reserved).filter(columns.status.in_(RECONCILABLE)), 0),
            func.count(),
        ).where(*criteria)
    ).one()
    return actual, reserved, pending, attempts


def _price_row(row):
    return dict(row) | {name: money(row[name]) for name in PRICE_FIELDS}


def overview(session, actor, period, offset):
    require(session, actor, "manage_budget")
    current = month_now(session)
    period = parse_month(period) if period else current
    limit = monthly_limit(session, period)
    actual, reserved, pending, _ = _totals(session, LEDGER.c.month == period)
    spent = actual + reserved
    alert = (
        95
        if (limit and spent * 100 >= limit * 95) or (not limit and spent)
        else (80 if limit and spent * 100 >= limit * 80 else None)
    )
    columns = LEDGER.c
    entries = (
        session.execute(
            select(
                columns.call_id,
                columns.attempt,
                columns.scope,
                columns.dispatch_intended_at.label("dispatched_at"),
                columns.status,
                columns.reserved,
                columns.provider_response_id,
                columns.usage,
            )
            .where(columns.month == period, columns.status.in_(RECONCILABLE))
            .order_by(columns.dispatch_intended_at.desc(), columns.call_id, columns.attempt)
            .offset(offset)
            .limit(PAGE_SIZE + 1)
        )
        .mappings()
        .all()
    )
    prices = session.execute(
        select(PRICES)
        .where(PRICES.c.model == MODEL_ID)
        .order_by(PRICES.c.effective_from.desc())
        .limit(50)
    ).mappings()
    return {
        "month": _month_text(period),
        "current_month": _month_text(current),
        "limit": money(limit),
        "actual": money(actual),
        "reserved": money(reserved),
        "pending": money(pending),
        "available": money(max(Decimal(0), _dispatch_limit(session, period, limit) - spent)),
        "alert": alert,
        "reconciliation": [
            dict(row) | {"reserved": money(row["reserved"])} for row in entries[:PAGE_SIZE]
        ],
        "next_offset": offset + PAGE_SIZE if len(entries) > PAGE_SIZE else None,
        "prices": [_price_row(row) for row in prices],
    }


def _expected(old, expected):
    if old != expected:
        raise IdentityError("budget_limit_changed", "额度已变更，请刷新后重试", 409)


def set_monthly(session, actor, data):
    require(session, actor, "manage_budget")
    _lock(session)
    period = month_now(session)
    if period != parse_month(data.month):
        raise IdentityError("budget_month_changed", "仅可调整当前月度额度，请刷新后重试", 409)
    old = monthly_limit(session, period)
    _expected(old, data.expected_limit)
    if old != data.limit:
        statement = insert(MONTHLY).values(month=period, amount=data.limit)
        session.execute(
            statement.on_conflict_do_update(
                index_elements=[MONTHLY.c.month], set_={"amount": data.limit}
            )
        )
        record(
            session,
            actor,
            "budget.monthly.change",
            "model_budget_month",
            _month_text(period),
            data.reason,
            before={"limit": money(old)},
            after={"limit": money(data.limit)},
        )
    return {"month": _month_text(period), "limit": money(data.limit)}


def _authorized_task(session, actor, task_id):
    require(session, actor, "raise_task_limit")
    task = session.get(DiagnosisTask, task_id)
    version = session.get(RequirementVersion, task.requirement_version_id) if task else None
    if version is None or not resource_access.project_access(session, actor, version.project_codes):
        raise not_found()
    return task


def _task_view(session, task):
    actual, reserved, _, attempts = _totals(session, *_for_task(task.id))
    return {
        "id": task.id,
        "state": task.state,
        "limit": money(task_limit(session, task.id)),
        "actual": money(actual),
        "reserved": money(reserved),
        "attempts": attempts,
    }


def read_task(session, actor, task_id):
    return _task_view(session, _authorized_task(session, actor, task_id))


def raise_limit(session, actor, task_id, data):
    _lock(session)
    task = _authorized_task(session, actor, task_id)
    old = task_limit(session, task.id)
    _expected(old, data.expected_limit)
    if data.limit <= old:
        raise invalid_input("新限额应高于当前任务额度")
    statement = insert(TASK_LIMITS).values(task_id=task.id, amount=data.limit)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[TASK_LIMITS.c.task_id], set_={"amount": data.limit}
        )
    )
    record(
        session,
        actor,
        "budget.diagnosis.raise",
        "diagnosis_task",
        task.id,
        data.reason,
        before={"limit": money(old)},
        after={"limit": money(data.limit)},
    )
    return _task_view(session, task)


def settle(session, actor, call_id, attempt, data):
    from app.modules.models.ledger import SettlementNotFound, settle_attempt

    require(session, actor, "manage_budget")
    _lock(session)
    connection = session.connection().connection.driver_connection
    if has_recovery_state(connection) and not recovery_billing_ready(connection):
        raise IdentityError("recovery_billing_pending", "请先通过本机维护命令完成恢复费用对账", 409)
    try:
        changed, old = settle_attempt(connection, call_id, attempt, data.actual, data.evidence)
    except SettlementNotFound:
        raise not_found() from None
    except ValueError:
        raise IdentityError(
            "settlement_conflict", "调用未到可核销状态或金额与既有账目不一致", 409
        ) from None
    if changed:
        record(
            session,
            actor,
            "budget.attempt.settle",
            "model_call_attempt",
            f"{call_id}:{attempt}",
            data.evidence,
            before={"status": old},
            after={"status": "settled", "actual": money(data.actual)},
        )
    return {"state": "settled", "actual": money(data.actual)}


def add_price(session, actor, data):
    require(session, actor, "manage_budget")
    _lock(session)
    values = data.model_dump(exclude={"reason"})
    price = (
        session.execute(
            insert(PRICES)
            .values(model=MODEL_ID, **values)
            .on_conflict_do_nothing(
                index_elements=[PRICES.c.model, PRICES.c.effective_from],
            )
            .returning(*PRICES.c)
        )
        .mappings()
        .one_or_none()
    )
    if price is None:
        raise IdentityError("model_price_exists", "该模型已有相同生效时间的单价记录", 409)
    result = _price_row(price)
    audit = result | {
        "effective_from": result["effective_from"].isoformat(),
        "effective_until": result["effective_until"].isoformat()
        if result["effective_until"]
        else None,
    }
    record(
        session,
        actor,
        "budget.price.add",
        "model_price",
        str(price["id"]),
        data.reason,
        after=audit,
    )
    return result


def resume_block(session, task_id, required, ceilings=None):
    """A read-only preflight; the ledger repeats both checks atomically before dispatch."""
    from app.modules.models.ledger import DispatchBlocked, quote_reservation

    actual, reserved, _, attempts = _totals(session, *_for_task(task_id))
    if attempts >= 60:
        return "call_limit"
    now = session.scalar(select(func.clock_timestamp()))
    if ceilings:
        try:
            _, required = quote_reservation(
                session.connection().connection.driver_connection, now, *ceilings
            )
        except DispatchBlocked:
            return "price_unavailable"
    period = month_now(session, now)
    month_actual, month_reserved, _, _ = _totals(session, LEDGER.c.month == period)
    cap = _dispatch_limit(session, period, monthly_limit(session, period))
    monthly_left = cap - month_actual - month_reserved
    task_left = task_limit(session, task_id) - actual - reserved
    if monthly_left < required:
        return "monthly_budget"
    if task_left < required:
        return "task_budget"
    return None
