from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.database import database_connection

MODEL_ID = "deepseek-flash"
MONTHLY_LIMIT = Decimal("200.00")
SCOPE_LIMITS = {"diagnosis": Decimal("5.00"), "question": Decimal("0.50")}
MAX_LEDGER_AMOUNT = Decimal("10000000000000000")
BILLING_LOCK = "SELECT pg_advisory_xact_lock(731148, 102)"


@dataclass(frozen=True)
class CallScope:
    call_id: UUID
    task_or_batch_id: str
    kind: Literal["diagnosis", "question", "evaluation"]


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    cached_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class RecordedAttempt:
    attempt: int
    status: str
    outcome: str | None
    retryable: bool
    retry_delay: float | None
    response_id: str | None
    usage: Usage | None
    structured_result: dict | None


class DispatchBlocked(RuntimeError):
    """The attempt may not send a request to the provider."""

    def __init__(
        self,
        reason: str,
        *,
        required: Decimal | None = None,
        ceilings: tuple[int, int] | None = None,
    ):
        super().__init__(reason)
        self.required = required
        self.ceilings = ceilings


class SettlementNotFound(ValueError):
    """The attempt named in the settlement does not exist."""


def has_recovery_state(connection: Connection) -> bool:
    return connection.execute("SELECT to_regclass('cxo_recovery.state') IS NOT NULL").fetchone()[0]


def retired_successor(connection: Connection) -> str | None:
    exists = connection.execute(
        "SELECT to_regclass('cxo_deployment.retired') IS NOT NULL"
    ).fetchone()[0]
    if not exists:
        return None
    row = connection.execute("SELECT successor FROM cxo_deployment.retired").fetchone()
    return row[0] if row else None


def recovery_billing_ready(connection: Connection) -> bool:
    return connection.execute(
        """
        SELECT activated_at IS NOT NULL AND billing_reviewed_at IS NOT NULL
        FROM cxo_recovery.state WHERE id
        """
    ).fetchone() == (True,)


def recovered_month_limit(connection: Connection, month: date) -> Decimal | None:
    row = connection.execute(
        "SELECT dispatch_limit FROM cxo_recovery.billing_month WHERE month = %s", (month,)
    ).fetchone()
    return row[0] if row else None


def quote_reservation(
    connection: Connection, dispatched_at: datetime, input_ceiling: int, output_ceiling: int
) -> tuple[int, Decimal]:
    price = connection.execute(
        """
        SELECT id, effective_until, peak_uncached, peak_output
        FROM model_price WHERE model = %s AND effective_from <= %s
        ORDER BY effective_from DESC LIMIT 1
        """,
        (MODEL_ID, dispatched_at),
    ).fetchone()
    if price is None or (price[1] is not None and price[1] <= dispatched_at):
        raise DispatchBlocked("missing_active_price", ceilings=(input_ceiling, output_ceiling))
    price_id, _, input_rate, output_rate = price
    reserved = (input_ceiling * input_rate + output_ceiling * output_rate) / 1_000_000
    return price_id, reserved


def _write_settlement(
    connection: Connection, call_id: UUID, attempt: int, actual: Decimal, evidence: str
) -> None:
    connection.execute(
        """
        UPDATE model_call_ledger
        SET status = 'settled', actual = %s, settlement_evidence = %s
        WHERE call_id = %s AND attempt = %s
        """,
        (actual, evidence, call_id, attempt),
    )


def _provider_receipt_already_charged(
    connection: Connection, call_id: UUID, attempt: int, response_id: str
) -> bool:
    return (
        connection.execute(
            """
        SELECT 1 FROM model_call_ledger
        WHERE provider_response_id = %s AND actual > 0 AND (call_id, attempt) <> (%s, %s)
        LIMIT 1
        """,
            (response_id, call_id, attempt),
        ).fetchone()
        is not None
    )


def settle_attempt(
    connection: Connection, call_id: UUID, attempt: int, actual: Decimal, evidence: str
) -> tuple[bool, str]:
    """Settle in the caller's transaction and report whether the attempt changed."""
    if (
        not actual.is_finite()
        or not 0 <= actual < MAX_LEDGER_AMOUNT
        or actual != round(actual, 12)
        or not evidence.strip()
    ):
        raise ValueError("A representable, nonnegative amount and settlement evidence are required")
    connection.execute(BILLING_LOCK)
    row = connection.execute(
        """
        SELECT status, actual, provider_response_id FROM model_call_ledger
        WHERE call_id = %s AND attempt = %s FOR UPDATE
        """,
        (call_id, attempt),
    ).fetchone()
    if row is None:
        raise SettlementNotFound("No attempt matches the settlement")
    status, prior_amount, response_id = row
    if status == "settled" and prior_amount == actual:
        return False, status
    if status in {"settled", "in_flight"}:
        raise ValueError("No reconcilable attempt or conflicting settlement amount")
    if (
        actual > 0
        and response_id is not None
        and _provider_receipt_already_charged(connection, call_id, attempt, response_id)
    ):
        raise ValueError("The provider receipt is already charged to a different attempt")
    _write_settlement(connection, call_id, attempt, actual, evidence)
    return True, status


def _valid_usage(usage: Usage | None) -> bool:
    return (
        usage is not None
        and type(usage.input_tokens) is int
        and type(usage.cached_tokens) is int
        and type(usage.output_tokens) is int
        and 0 <= usage.cached_tokens <= usage.input_tokens
        and usage.output_tokens >= 0
    )


def _usage_amount(connection: Connection, price_id: int, usage: Usage) -> Decimal | None:
    price = connection.execute(
        """
        SELECT peak_cached, peak_uncached, peak_output
        FROM model_price WHERE id = %s AND peak_cached = off_peak_cached
            AND peak_uncached = off_peak_uncached AND peak_output = off_peak_output
        """,
        (price_id,),
    ).fetchone()
    if price is None:
        return None
    cached_rate, uncached_rate, output_rate = price
    actual = (
        usage.cached_tokens * cached_rate
        + (usage.input_tokens - usage.cached_tokens) * uncached_rate
        + usage.output_tokens * output_rate
    ) / 1_000_000
    return actual if actual < MAX_LEDGER_AMOUNT else None


def _expire_pending(connection: Connection) -> int:
    return connection.execute(
        """
        UPDATE model_call_ledger SET status = 'unknown'
        WHERE status IN ('in_flight', 'awaiting_receipt')
          AND dispatch_intended_at <= clock_timestamp() - interval '10 minutes'
        """
    ).rowcount


def _mark_pending(connection: Connection, call_id: UUID, attempt: int) -> str:
    return connection.execute(
        """
        UPDATE model_call_ledger SET status = CASE
            WHEN dispatch_intended_at <= clock_timestamp() - interval '10 minutes' THEN 'unknown'
            WHEN outcome IS NULL THEN 'awaiting_receipt'
            ELSE status END
        WHERE call_id = %s AND attempt = %s
        RETURNING status
        """,
        (call_id, attempt),
    ).fetchone()[0]


class PostgresLedger:
    def __init__(
        self,
        connect: Callable[[], Connection] = database_connection,
        *,
        dispatch_guard: Callable[[], None] | None = None,
        connection_dispatch_guard: Callable[[Connection], None] | None = None,
        before_reservation: Callable[[], None] | None = None,
        clock: Callable[[], datetime] | None = None,
        on_budget_block: Callable[[DispatchBlocked], None] | None = None,
        evaluation_limit: Decimal | None = None,
        evaluation_ticket: int | None = None,
        evaluation_case_id: UUID | None = None,
    ):
        self.connect = connect
        self.dispatch_guard = dispatch_guard
        self.evaluation_limit = evaluation_limit
        self.evaluation_ticket = evaluation_ticket
        self.evaluation_case_id = evaluation_case_id
        self.connection_dispatch_guard = connection_dispatch_guard
        self.before_reservation = before_reservation
        self.clock = clock
        self.on_budget_block = on_budget_block

    def latest_attempt(self, scope: CallScope) -> RecordedAttempt | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT attempt, status, outcome, retryable,
                       CASE WHEN retry_not_before IS NOT NULL THEN
                           GREATEST(0, extract(epoch FROM retry_not_before - clock_timestamp()))
                       END::double precision,
                       provider_response_id, usage, structured_result
                FROM model_call_ledger WHERE call_id = %s AND task_or_batch_id = %s AND scope = %s
                ORDER BY attempt DESC LIMIT 1 FOR UPDATE
                """,
                (scope.call_id, scope.task_or_batch_id, scope.kind),
            ).fetchone()
            if row is None:
                return None
            attempt, status, outcome, retryable, delay, response_id, usage, structured = row
            if status in {"in_flight", "awaiting_receipt"}:
                status = _mark_pending(connection, scope.call_id, attempt)
            return RecordedAttempt(
                attempt,
                status,
                outcome,
                retryable,
                delay,
                response_id,
                Usage(**usage) if usage is not None else None,
                structured,
            )

    def dispatch(
        self,
        scope: CallScope,
        attempt: int,
        input_ceiling: int,
        output_ceiling: int,
        *,
        durable: bool = False,
    ):
        if not 1 <= attempt <= 3 or min(input_ceiling, output_ceiling) < 1:
            raise ValueError("Invalid attempt or token ceilings")
        with self.connect() as connection:
            # Serialize evaluation of application and task budgets with settlement.
            connection.execute(BILLING_LOCK)
            recovering = has_recovery_state(connection)
            if recovering and not recovery_billing_ready(connection):
                raise DispatchBlocked("recovery_billing_pending")
            if retired_successor(connection) is not None:
                raise DispatchBlocked("retired_database")
            _expire_pending(connection)
            existing = connection.execute(
                "SELECT status FROM model_call_ledger WHERE call_id = %s AND attempt = %s "
                "FOR UPDATE",
                (scope.call_id, attempt),
            ).fetchone()
            if existing is not None:
                blocked_status = existing[0]
                if durable and blocked_status in {"in_flight", "awaiting_receipt"}:
                    blocked_status = _mark_pending(connection, scope.call_id, attempt)
            else:
                if attempt > 1:
                    durable_checks = (
                        """
                        AND status <> 'unknown' AND (retry_not_before IS NULL OR
                            retry_not_before <= clock_timestamp())
                        """
                        if durable
                        else ""
                    )
                    previous = connection.execute(
                        """
                        SELECT retryable FROM model_call_ledger
                        WHERE call_id = %s AND attempt = %s AND task_or_batch_id = %s AND scope = %s
                        """
                        + durable_checks,
                        (scope.call_id, attempt - 1, scope.task_or_batch_id, scope.kind),
                    ).fetchone()
                    if previous != (True,):
                        raise DispatchBlocked("previous_attempt_not_retryable")
                # Wait for the task lock before recording the intent's time and price.
                if self.before_reservation is not None:
                    self.before_reservation()
                if self.connection_dispatch_guard is not None:
                    self.connection_dispatch_guard(connection)
                self._reserve(connection, scope, attempt, input_ceiling, output_ceiling, recovering)
                # A permission change during reservation must roll back the unsent attempt.
                if self.dispatch_guard is not None:
                    self.dispatch_guard()
                if scope.kind == "evaluation" and self.evaluation_ticket is not None:
                    # Hold the dispatch decision through reservation commit.
                    current = connection.execute(
                        "SELECT 1 FROM evaluation_batch WHERE id=%s AND ticket=%s "
                        "AND state='running' FOR SHARE",
                        (UUID(scope.task_or_batch_id), self.evaluation_ticket),
                    ).fetchone()
                    if current is None:
                        raise DispatchBlocked("evaluation_interrupted")
                    if self.evaluation_case_id is not None:
                        mapped = connection.execute(
                            "UPDATE model_call_ledger SET evaluation_case_id = c.id "
                            "FROM evaluation_batch_case c WHERE c.id=%s AND c.batch_id=%s "
                            "AND c.finished_at IS NULL AND call_id=%s AND attempt=%s",
                            (
                                self.evaluation_case_id,
                                UUID(scope.task_or_batch_id),
                                scope.call_id,
                                attempt,
                            ),
                        )
                        if mapped.rowcount != 1:
                            raise DispatchBlocked("evaluation_case_mismatch")
        if existing is not None:
            raise DispatchBlocked(f"attempt_already_registered:{blocked_status}")

    def _reserve(
        self,
        connection: Connection,
        scope: CallScope,
        attempt: int,
        input_ceiling: int,
        output_ceiling: int,
        recovering: bool,
    ):
        supplied_time = self.clock() if self.clock is not None else None
        if supplied_time is not None and supplied_time.utcoffset() is None:
            raise ValueError("Dispatch time must include a time zone")
        dispatched_at, month = connection.execute(
            "SELECT now, date_trunc('month', now AT TIME ZONE 'Asia/Shanghai')::date "
            "FROM (SELECT COALESCE(%s::timestamptz, clock_timestamp()) AS now) AS clock",
            (supplied_time,),
        ).fetchone()
        price_id, reserved = quote_reservation(
            connection, dispatched_at, input_ceiling, output_ceiling
        )
        monthly, task_total, task_attempts, month_override, task_override = connection.execute(
            """
            SELECT COALESCE(sum(COALESCE(actual, reserved)) FILTER (WHERE month = %s), 0),
                   COALESCE(sum(COALESCE(actual, reserved)) FILTER (WHERE scope = %s AND
                            task_or_batch_id = %s), 0),
                   count(*) FILTER (WHERE scope = %s AND task_or_batch_id = %s),
                   (SELECT amount FROM model_budget_month WHERE month <= %s
                    ORDER BY month DESC LIMIT 1),
                   (SELECT amount FROM diagnosis_budget_limit
                    WHERE %s = 'diagnosis' AND CAST(task_id AS text) = %s)
            FROM model_call_ledger WHERE month = %s OR (scope = %s AND task_or_batch_id = %s)
            """,
            (
                month,
                scope.kind,
                scope.task_or_batch_id,
                scope.kind,
                scope.task_or_batch_id,
                month,
                scope.kind,
                scope.task_or_batch_id,
                month,
                scope.kind,
                scope.task_or_batch_id,
            ),
        ).fetchone()
        monthly_limit = MONTHLY_LIMIT if month_override is None else month_override
        if recovering and (verified_limit := recovered_month_limit(connection, month)) is not None:
            monthly_limit = min(monthly_limit, verified_limit)
        scope_limit = SCOPE_LIMITS.get(scope.kind) if task_override is None else task_override
        if scope.kind == "evaluation":
            scope_limit = self.evaluation_limit
        ceilings = (input_ceiling, output_ceiling)
        blocked = None
        if monthly + reserved > monthly_limit:
            blocked = DispatchBlocked(
                "monthly_budget_exceeded", required=reserved, ceilings=ceilings
            )
        elif scope_limit is not None and task_total + reserved > scope_limit:
            blocked = DispatchBlocked("task_budget_exceeded", required=reserved, ceilings=ceilings)
        elif scope.kind == "diagnosis" and task_attempts >= 60:
            blocked = DispatchBlocked("diagnosis_call_limit")
        if blocked is not None:
            if self.on_budget_block is not None:
                self.on_budget_block(blocked)
            raise blocked
        connection.execute(
            """
            INSERT INTO model_call_ledger
                (call_id, attempt, task_or_batch_id, scope, price_id, dispatch_intended_at,
                 month, reserved, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'in_flight')
            """,
            (
                scope.call_id,
                attempt,
                scope.task_or_batch_id,
                scope.kind,
                price_id,
                dispatched_at,
                month,
                reserved,
            ),
        )

    def record(
        self,
        scope: CallScope,
        attempt: int,
        *,
        usage: Usage | None,
        response_id: str | None,
        error_kind: str | None,
        retryable: bool,
        durable: bool = False,
        retry_after: float | None = None,
        structured_result: dict | None = None,
    ):
        usage = usage if _valid_usage(usage) else None
        response_id = response_id or None
        durable_fields = ""
        durable_values = ()
        if durable:
            durable_fields = """,
                retry_not_before = CASE WHEN outcome IS NULL
                    AND status NOT IN ('unknown', 'settled') THEN
                    clock_timestamp() + %s::double precision * interval '1 second'
                    ELSE retry_not_before END,
                structured_result = CASE WHEN outcome IS NULL THEN %s ELSE structured_result END
                """
            result = Jsonb(structured_result) if structured_result is not None else None
            durable_values = (retry_after, result)

        with self.connect() as connection:
            connection.execute(BILLING_LOCK)
            row = connection.execute(
                f"""
                UPDATE model_call_ledger SET
                    status = CASE WHEN status = 'settled' THEN status
                                  WHEN %s THEN 'awaiting_reconciliation'
                                  WHEN status = 'unknown' THEN status
                                  WHEN %s THEN 'awaiting_reconciliation'
                                  ELSE 'awaiting_receipt' END,
                    provider_response_id = COALESCE(provider_response_id, %s),
                    usage = COALESCE(%s, usage),
                    outcome = COALESCE(outcome, %s),
                    retryable = CASE WHEN outcome IS NULL
                                     THEN %s AND NOT (%s AND status IN ('unknown', 'settled'))
                                     ELSE retryable END
                    {durable_fields}
                WHERE call_id = %s AND attempt = %s AND scope = %s AND task_or_batch_id = %s
                  AND (status IN ('in_flight', 'awaiting_receipt', 'unknown')
                       OR (%s AND status = 'awaiting_reconciliation'
                           AND (usage IS NULL OR provider_response_id IS NULL))
                       OR (%s AND status = 'settled' AND outcome IS NULL))
                  AND (provider_response_id IS NULL OR %s::text IS NULL
                       OR provider_response_id = %s)
                RETURNING price_id, status, provider_response_id
                """,
                (
                    usage is not None,
                    durable,
                    response_id,
                    Jsonb(asdict(usage)) if usage else None,
                    error_kind or "success",
                    retryable,
                    durable,
                    *durable_values,
                    scope.call_id,
                    attempt,
                    scope.kind,
                    scope.task_or_batch_id,
                    usage is not None,
                    durable,
                    response_id,
                    response_id,
                ),
            ).fetchone()
            # A model mismatch or malformed provider response cannot confirm this price.
            if row is None or usage is None or error_kind in {"model_configuration", "protocol"}:
                return
            price_id, status, recorded_response_id = row
            if status != "awaiting_reconciliation" or recorded_response_id is None:
                return
            actual = _usage_amount(connection, price_id, usage)
            if actual is None:
                return
            if not _provider_receipt_already_charged(
                connection, scope.call_id, attempt, recorded_response_id
            ):
                _write_settlement(
                    connection,
                    scope.call_id,
                    attempt,
                    actual,
                    f"provider_usage:{recorded_response_id}",
                )

    def expire_pending(self) -> int:
        with self.connect() as connection:
            return _expire_pending(connection)

    def settle(self, call_id: UUID, attempt: int, actual: Decimal, evidence: str):
        with self.connect() as connection:
            settle_attempt(connection, call_id, attempt, actual, evidence)
