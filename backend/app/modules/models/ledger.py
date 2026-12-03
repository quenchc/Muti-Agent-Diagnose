from collections.abc import Callable
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.database import database_connection

MODEL_ID = "deepseek-flash"
MONTHLY_LIMIT = Decimal("200.00")
SCOPE_LIMITS = {"diagnosis": Decimal("5.00"), "question": Decimal("0.50")}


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


class DispatchBlocked(RuntimeError):
    """The attempt may not send a request to the provider."""


def _expire_pending(connection: Connection) -> int:
    return connection.execute(
        """
        UPDATE model_call_ledger SET status = 'unknown'
        WHERE status IN ('in_flight', 'awaiting_receipt')
          AND dispatch_intended_at <= clock_timestamp() - interval '10 minutes'
        """
    ).rowcount


class PostgresLedger:
    def __init__(
        self,
        connect: Callable[[], Connection] = database_connection,
        *,
        dispatch_guard: Callable[[], None] | None = None,
    ):
        self.connect = connect
        self.dispatch_guard = dispatch_guard

    def dispatch(self, scope: CallScope, attempt: int, input_ceiling: int, output_ceiling: int):
        if not 1 <= attempt <= 3 or min(input_ceiling, output_ceiling) < 1:
            raise ValueError("Invalid attempt or token ceilings")
        with self.connect() as connection:
            # Serialize evaluation of application and task budgets with settlement.
            connection.execute("SELECT pg_advisory_xact_lock(731148, 102)")
            _expire_pending(connection)
            existing = connection.execute(
                "SELECT status FROM model_call_ledger WHERE call_id = %s AND attempt = %s",
                (scope.call_id, attempt),
            ).fetchone()
            if existing is None:
                if attempt > 1:
                    previous = connection.execute(
                        """
                        SELECT retryable FROM model_call_ledger
                        WHERE call_id = %s AND attempt = %s AND task_or_batch_id = %s AND scope = %s
                        """,
                        (scope.call_id, attempt - 1, scope.task_or_batch_id, scope.kind),
                    ).fetchone()
                    if previous != (True,):
                        raise DispatchBlocked("previous_attempt_not_retryable")
                self._reserve(connection, scope, attempt, input_ceiling, output_ceiling)
                if self.dispatch_guard is not None:
                    # If authorization changed while waiting for the budget lock, roll back
                    # the unsent reservation before returning to the gateway.
                    self.dispatch_guard()
        if existing is not None:
            raise DispatchBlocked(f"attempt_already_registered:{existing[0]}")

    def _reserve(
        self,
        connection: Connection,
        scope: CallScope,
        attempt: int,
        input_ceiling: int,
        output_ceiling: int,
    ):
        dispatched_at, month = connection.execute(
            "SELECT now, date_trunc('month', now AT TIME ZONE 'Asia/Shanghai')::date "
            "FROM (SELECT clock_timestamp() AS now) AS clock"
        ).fetchone()
        price = connection.execute(
            """
            SELECT id, effective_until, peak_uncached, peak_output
            FROM model_price WHERE model = %s AND effective_from <= %s
            ORDER BY effective_from DESC LIMIT 1
            """,
            (MODEL_ID, dispatched_at),
        ).fetchone()
        if price is None or (price[1] is not None and price[1] <= dispatched_at):
            raise DispatchBlocked("missing_active_price")
        price_id, _, input_rate, output_rate = price
        reserved = (input_ceiling * input_rate + output_ceiling * output_rate) / 1_000_000
        monthly, task_total, task_attempts = connection.execute(
            """
            SELECT COALESCE(sum(COALESCE(actual, reserved)) FILTER (WHERE month = %s), 0),
                   COALESCE(sum(COALESCE(actual, reserved)) FILTER (WHERE scope = %s AND
                            task_or_batch_id = %s), 0),
                   count(*) FILTER (WHERE scope = %s AND task_or_batch_id = %s)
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
            ),
        ).fetchone()
        if monthly + reserved > MONTHLY_LIMIT:
            raise DispatchBlocked("monthly_budget_exceeded")
        scope_limit = SCOPE_LIMITS.get(scope.kind)
        if scope_limit is not None and task_total + reserved > scope_limit:
            raise DispatchBlocked("task_budget_exceeded")
        if scope.kind == "diagnosis" and task_attempts >= 60:
            raise DispatchBlocked("diagnosis_call_limit")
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
    ):
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE model_call_ledger SET
                    status = CASE WHEN %s THEN 'awaiting_reconciliation'
                                  WHEN status = 'unknown' THEN status ELSE 'awaiting_receipt' END,
                    provider_response_id = COALESCE(provider_response_id, %s), usage = %s,
                    outcome = COALESCE(outcome, %s),
                    retryable = CASE WHEN outcome IS NULL THEN %s ELSE retryable END
                WHERE call_id = %s AND attempt = %s AND scope = %s AND task_or_batch_id = %s
                  AND status IN ('in_flight', 'awaiting_receipt', 'unknown')
                  AND (provider_response_id IS NULL OR %s::text IS NULL
                       OR provider_response_id = %s)
                """,
                (
                    usage is not None,
                    response_id,
                    Jsonb(asdict(usage)) if usage else None,
                    error_kind or "success",
                    retryable,
                    scope.call_id,
                    attempt,
                    scope.kind,
                    scope.task_or_batch_id,
                    response_id,
                    response_id,
                ),
            )

    def expire_pending(self) -> int:
        with self.connect() as connection:
            return _expire_pending(connection)

    def settle(self, call_id: UUID, attempt: int, actual: Decimal, evidence: str):
        if (
            not actual.is_finite()
            or actual < 0
            or actual != round(actual, 12)
            or not evidence.strip()
        ):
            raise ValueError("A finite, nonnegative amount and settlement evidence are required")
        with self.connect() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(731148, 102)")
            row = connection.execute(
                """
                SELECT status, actual, settlement_evidence FROM model_call_ledger
                WHERE call_id = %s AND attempt = %s FOR UPDATE
                """,
                (call_id, attempt),
            ).fetchone()
            if row == ("settled", actual, evidence):
                return
            if row is None or row[0] in {"settled", "in_flight"}:
                raise ValueError("No reconcilable attempt or conflicting settlement evidence")
            connection.execute(
                """
                UPDATE model_call_ledger
                SET status = 'settled', actual = %s, settlement_evidence = %s
                WHERE call_id = %s AND attempt = %s
                """,
                (actual, evidence, call_id, attempt),
            )
