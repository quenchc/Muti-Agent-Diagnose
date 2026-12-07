import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import httpx2
import pytest
from test_database_migrations import database, install_revision  # noqa: F401
from test_diagnosis_progress import submitted  # noqa: F401
from test_resources import workbench  # noqa: F401

from app.modules.models import ledger as billing
from app.modules.models.deepseek import DeepSeekGateway, GatewayError
from app.modules.models.ledger import MODEL_ID, CallScope, DispatchBlocked, PostgresLedger, Usage


@pytest.fixture
def ledger(database):  # noqa: F811
    install_revision("head")
    return PostgresLedger(database)


def install_price(ledger, *, flat=False):
    off_peak = (
        (Decimal(".04"), Decimal("2"), Decimal("8"))
        if flat
        else (Decimal(".02"), Decimal("1"), Decimal("4"))
    )
    with ledger.connect() as connection:
        connection.execute(
            """
            INSERT INTO model_price (model, source_url, effective_from, peak_cached, peak_uncached,
                peak_output, off_peak_cached, off_peak_uncached, off_peak_output)
            VALUES (%s, 'https://example.test/price', now() - interval '1 day',
                .04, 2, 8, %s, %s, %s)
            """,
            (MODEL_ID, *off_peak),
        )


def test_requires_an_active_price_before_registering_an_attempt(ledger):
    scope = CallScope(uuid4(), "test-question", "question")
    with pytest.raises(DispatchBlocked, match="missing_active_price"):
        ledger.dispatch(scope, 1, 1000, 1000)
    with ledger.connect() as connection:
        assert connection.execute("SELECT count(*) FROM model_call_ledger").fetchone() == (0,)


def test_diagnosis_model_cap_counts_retries_and_is_atomic(ledger):
    install_price(ledger)
    for call_index in range(20):
        scope = CallScope(uuid4(), "cap-test", "diagnosis")
        for attempt in range(1, 3 if call_index == 19 else 4):
            ledger.dispatch(scope, attempt, 1, 1)
            ledger.record(
                scope, attempt, usage=None, response_id=None, error_kind="timeout", retryable=True
            )

    def dispatch():
        try:
            ledger.dispatch(CallScope(uuid4(), "cap-test", "diagnosis"), 1, 1, 1)
        except DispatchBlocked as error:
            return str(error)
        return "dispatched"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(dispatch) for _ in range(2)]
    assert sorted(result.result() for result in results) == ["diagnosis_call_limit", "dispatched"]
    with ledger.connect() as connection:
        assert connection.execute("SELECT count(*) FROM model_call_ledger").fetchone() == (60,)


def test_gateway_registers_before_http_and_blocks_replay(ledger):
    scope = CallScope(uuid4(), "test-gateway", "question")
    sent = []

    def handler(request):
        sent.append(request.method)
        with ledger.connect() as connection:
            assert connection.execute(
                "SELECT status FROM model_call_ledger WHERE call_id = %s AND attempt = 1",
                (scope.call_id,),
            ).fetchone() == ("in_flight",)
        return httpx2.Response(
            200,
            json={
                "id": "regression-1",
                "model": MODEL_ID,
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 2,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            },
        )

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            gateway = DeepSeekGateway("test-key", ledger, client)
            with pytest.raises(DispatchBlocked, match="missing_active_price"):
                await gateway.respond(scope, "Synthetic probe", max_output_tokens=64)
            assert sent == []
            install_price(ledger)
            assert (
                await gateway.respond(scope, "Synthetic probe", max_output_tokens=64)
            ).text == "ok"
            with pytest.raises(DispatchBlocked, match="attempt_already_registered"):
                await gateway.respond(scope, "Synthetic probe", max_output_tokens=64)

    asyncio.run(run())
    assert sent == ["POST"]


def test_retry_survives_redelivery_and_late_settlement_keeps_original_month(ledger):
    install_price(ledger)
    scope = CallScope(uuid4(), "test-diagnosis", "diagnosis")
    ledger.dispatch(scope, 1, 1000, 1000)
    with pytest.raises(DispatchBlocked, match="attempt_already_registered:in_flight"):
        ledger.dispatch(scope, 1, 1000, 1000)
    with pytest.raises(DispatchBlocked, match="previous_attempt_not_retryable"):
        ledger.dispatch(scope, 2, 1000, 1000)
    ledger.record(
        scope, 1, usage=None, response_id="provider-1", error_kind="timeout", retryable=True
    )
    ledger.dispatch(scope, 2, 2000, 1000)

    with ledger.connect() as connection:
        connection.execute(
            """
            UPDATE model_call_ledger SET dispatch_intended_at = '2026-11-01T00:00:00+08:00',
                month = '2026-11-01' WHERE call_id = %s AND attempt = 1
            """,
            (scope.call_id,),
        )
    assert ledger.expire_pending() == 1
    with pytest.raises(DispatchBlocked, match="attempt_already_registered:unknown"):
        ledger.dispatch(scope, 1, 1000, 1000)
    ledger.record(
        scope, 1, usage=Usage(100, 10, 2), response_id="wrong-id", error_kind=None, retryable=False
    )
    with ledger.connect() as connection:
        assert connection.execute(
            "SELECT status, usage FROM model_call_ledger WHERE call_id = %s AND attempt = 1",
            (scope.call_id,),
        ).fetchone() == ("unknown", None)
    ledger.record(
        scope,
        1,
        usage=Usage(100, 10, 2),
        response_id="provider-1",
        error_kind=None,
        retryable=False,
    )
    ledger.settle(scope.call_id, 1, Decimal("0.0001"), "statement-1")
    ledger.settle(scope.call_id, 1, Decimal("0.0001"), "statement-1")
    with pytest.raises(ValueError, match="conflicting settlement"):
        ledger.settle(scope.call_id, 1, Decimal("0.0002"), "statement-1")
    with ledger.connect() as connection:
        first, second = connection.execute(
            """
            SELECT month::text, status, reserved, actual, usage FROM model_call_ledger
            WHERE call_id = %s ORDER BY attempt
            """,
            (scope.call_id,),
        ).fetchall()
    assert first == (
        "2026-11-01",
        "settled",
        Decimal("0.01"),
        Decimal("0.0001"),
        {"input_tokens": 100, "cached_tokens": 10, "output_tokens": 2},
    )
    assert second[1:] == ("in_flight", Decimal("0.012"), None, None)


@pytest.mark.parametrize("limit", ["task", "month"])
def test_atomic_reservations_allow_only_one_concurrent_dispatch(ledger, monkeypatch, limit):
    install_price(ledger)
    if limit == "month":
        monkeypatch.setattr(billing, "MONTHLY_LIMIT", Decimal("0.50"))

    def dispatch(index):
        scope = (
            CallScope(uuid4(), "same-question", "question")
            if limit == "task"
            else CallScope(uuid4(), f"eval-{index}", "evaluation")
        )
        try:
            ledger.dispatch(scope, 1, 200_000, 1000)
        except DispatchBlocked as error:
            return str(error)
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(dispatch, range(2)))
    expected_error = "task_budget_exceeded" if limit == "task" else "monthly_budget_exceeded"
    assert sorted(results) == ["accepted", expected_error]


def test_a_monthly_override_allows_only_one_diagnosis_or_evaluation_reservation(ledger):
    install_price(ledger)
    with ledger.connect() as connection:
        connection.execute(
            """
            INSERT INTO model_budget_month VALUES
                (date_trunc('month', clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date, 0.01)
            """
        )
    start = Barrier(2, timeout=5)
    scopes = (
        CallScope(uuid4(), "shared-month-diagnosis", "diagnosis"),
        CallScope(uuid4(), "shared-month-evaluation", "evaluation"),
    )

    def dispatch(scope):
        start.wait()
        try:
            ledger.dispatch(scope, 1, 1000, 1000, durable=True)
        except DispatchBlocked as error:
            return str(error), error.required
        return "accepted", None

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(dispatch, scopes)) == [
            ("accepted", None),
            ("monthly_budget_exceeded", Decimal("0.01")),
        ]
    with ledger.connect() as connection:
        (winner,) = connection.execute("SELECT call_id, reserved FROM model_call_ledger").fetchall()
    assert winner[0] in {scope.call_id for scope in scopes}
    assert winner[1] == Decimal("0.01")


def test_task_override_allows_more_task_spend_but_still_checks_month(submitted):  # noqa: F811
    from app.database import database_connection

    task_id = submitted[2]["id"]
    ledger = PostgresLedger(database_connection)
    install_price(ledger)
    scope = CallScope(uuid4(), task_id, "diagnosis")
    with pytest.raises(DispatchBlocked, match="task_budget_exceeded") as blocked:
        ledger.dispatch(scope, 1, 500_000, 750_000)
    assert blocked.value.required == Decimal("7")
    assert blocked.value.ceilings == (500_000, 750_000)

    with ledger.connect() as connection:
        connection.execute("INSERT INTO diagnosis_budget_limit VALUES (%s, 8)", (task_id,))
        connection.execute(
            """
            INSERT INTO model_budget_month VALUES
                (date_trunc('month', clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date, 6)
            """
        )
    with pytest.raises(DispatchBlocked, match="monthly_budget_exceeded") as blocked:
        ledger.dispatch(scope, 1, 500_000, 750_000)
    assert blocked.value.ceilings == (500_000, 750_000)
    with ledger.connect() as connection:
        assert connection.execute("SELECT count(*) FROM model_call_ledger").fetchone() == (0,)
        connection.execute("UPDATE model_budget_month SET amount = 7")
    ledger.dispatch(scope, 1, 500_000, 750_000)


def install_boundary_prices(ledger):
    with ledger.connect() as connection:
        connection.execute(
            """
            INSERT INTO model_price (model, source_url, effective_from, peak_cached, peak_uncached,
                peak_output, off_peak_cached, off_peak_uncached, off_peak_output)
            VALUES (%s, 'https://example.test/original', '2026-11-01T00:00:00+08:00',
                .04, 2, 8, .04, 2, 8),
                (%s, 'https://example.test/revised', '2026-12-01T00:00:00+08:00',
                .10, 4, 12, .10, 4, 12)
            """,
            (MODEL_ID, MODEL_ID),
        )


def test_intent_uses_the_time_after_waiting_for_the_task_lock(ledger):
    install_boundary_prices(ledger)
    intent = datetime(2026, 11, 30, 15, 58, tzinfo=UTC)

    def before_reservation():
        nonlocal intent
        intent = datetime(2026, 11, 30, 15, 59, tzinfo=UTC)

    def check_task(_):
        nonlocal intent
        intent = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)

    ledger = PostgresLedger(
        ledger.connect,
        clock=lambda: intent,
        before_reservation=before_reservation,
        connection_dispatch_guard=check_task,
    )
    scope = CallScope(uuid4(), "authorized-at-midnight", "diagnosis")
    ledger.dispatch(scope, 1, 1000, 1000)
    with ledger.connect() as connection:
        assert connection.execute(
            """
            SELECT l.dispatch_intended_at, l.month::text, l.reserved, p.source_url
            FROM model_call_ledger l JOIN model_price p ON p.id = l.price_id
            WHERE l.call_id = %s
            """,
            (scope.call_id,),
        ).fetchone() == (intent, "2026-12-01", Decimal("0.016"), "https://example.test/revised")


def test_budget_block_notification_holds_the_reservation_lock(ledger, monkeypatch):
    install_price(ledger)
    monkeypatch.setattr(billing, "MONTHLY_LIMIT", Decimal("0.001"))
    notifications = []

    def notified(error):
        with ledger.connect() as connection:
            assert connection.execute(
                "SELECT pg_try_advisory_xact_lock(731148, 102)"
            ).fetchone() == (False,)
        notifications.append(error)

    ledger = PostgresLedger(ledger.connect, on_budget_block=notified)
    scope = CallScope(uuid4(), "notify-budget", "diagnosis")
    with pytest.raises(DispatchBlocked, match="monthly_budget_exceeded") as blocked:
        ledger.dispatch(scope, 1, 1000, 1000)
    assert notifications == [blocked.value]


def test_late_charge_and_zero_release_keep_the_original_shanghai_month(ledger):
    intent = datetime(2026, 11, 30, 15, 59, tzinfo=UTC)
    ledger = PostgresLedger(ledger.connect, clock=lambda: intent)
    install_boundary_prices(ledger)
    with ledger.connect() as connection:
        connection.execute(
            "INSERT INTO model_budget_month VALUES ('2026-11-01', .02), ('2027-01-01', 0)"
        )
    late = CallScope(uuid4(), "november-first", "evaluation")
    zero = CallScope(uuid4(), "november-zero", "diagnosis")
    new = CallScope(uuid4(), "december-first", "evaluation")
    ledger.dispatch(late, 1, 1000, 1000, durable=True)
    ledger.dispatch(zero, 1, 1000, 1000)

    intent = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)
    ledger.dispatch(new, 1, 1000, 1000)
    with ledger.connect() as connection:
        assert connection.execute(
            """
            SELECT month::text, sum(COALESCE(actual, reserved))
            FROM model_call_ledger GROUP BY month ORDER BY month
            """
        ).fetchall() == [("2026-11-01", Decimal(".02")), ("2026-12-01", Decimal(".016"))]
    with pytest.raises(DispatchBlocked, match="monthly_budget_exceeded"):
        ledger.dispatch(CallScope(uuid4(), "december-next", "evaluation"), 1, 1000, 1000)

    ledger.latest_attempt(late)
    for _ in range(2):
        ledger.record(
            late,
            1,
            usage=Usage(100, 10, 2),
            response_id="november-provider",
            error_kind=None,
            retryable=False,
            durable=True,
            structured_result={"code": "A01"},
        )
    assert ledger.latest_attempt(late).structured_result == {"code": "A01"}
    ledger.latest_attempt(zero)
    ledger.settle(zero.call_id, 1, Decimal(0), "no-charge-statement")
    ledger.settle(zero.call_id, 1, Decimal(0), "duplicate statement")
    with ledger.connect() as connection:
        assert connection.execute(
            """
            SELECT month::text, sum(COALESCE(actual, reserved))
            FROM model_call_ledger GROUP BY month ORDER BY month
            """
        ).fetchall() == [("2026-11-01", Decimal(".0001964")), ("2026-12-01", Decimal(".016"))]
        assert connection.execute(
            "SELECT actual, settlement_evidence FROM model_call_ledger WHERE call_id = %s",
            (zero.call_id,),
        ).fetchone() == (Decimal(0), "no-charge-statement")


@pytest.mark.parametrize("response_id", [None, "flat-price-provider"])
def test_flat_rate_receipt_requires_a_provider_id_for_automatic_settlement(ledger, response_id):
    install_price(ledger, flat=True)
    scope = CallScope(uuid4(), "flat-price", "evaluation")
    ledger.dispatch(scope, 1, 1000, 1000)
    ledger.record(
        scope, 1, usage=Usage(0, 0, 0), response_id=response_id, error_kind=None, retryable=False
    )
    with ledger.connect() as connection:
        result = connection.execute(
            "SELECT status, actual FROM model_call_ledger WHERE call_id = %s", (scope.call_id,)
        ).fetchone()
    assert result == (
        ("settled", Decimal("0")) if response_id else ("awaiting_reconciliation", None)
    )


def test_gateway_does_not_automatically_charge_usage_for_a_different_model(ledger):
    install_price(ledger, flat=True)
    scope = CallScope(uuid4(), "wrong-model", "evaluation")

    def provider(_):
        return httpx2.Response(
            200,
            json={
                "id": "misidentified-model",
                "model": "different-model",
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 2,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            },
        )

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(provider)) as client:
            gateway = DeepSeekGateway("test-key", ledger, client)
            with pytest.raises(GatewayError, match="model_configuration"):
                await gateway.respond(scope, "Synthetic probe", max_output_tokens=64)

    asyncio.run(run())
    with ledger.connect() as connection:
        assert connection.execute(
            "SELECT status, actual FROM model_call_ledger WHERE call_id = %s", (scope.call_id,)
        ).fetchone() == ("awaiting_reconciliation", None)


def test_duplicate_provider_receipts_only_settle_one_attempt(ledger):
    install_price(ledger, flat=True)
    scope = CallScope(uuid4(), "duplicate-receipt", "diagnosis")
    ledger.dispatch(scope, 1, 1000, 1000, durable=True)
    ledger.record(
        scope, 1, usage=None, response_id=None, error_kind="timeout", retryable=True, durable=True
    )
    ledger.dispatch(scope, 2, 1000, 1000, durable=True)
    start = Barrier(2, timeout=5)

    def receive(attempt):
        start.wait()
        ledger.record(
            scope,
            attempt,
            usage=Usage(12, 0, 2),
            response_id="same-provider-receipt",
            error_kind=None,
            retryable=False,
            durable=True,
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(receive, (1, 2)))
    with ledger.connect() as connection:
        assert connection.execute(
            """
            SELECT status, actual, COALESCE(actual, reserved), provider_response_id
            FROM model_call_ledger WHERE call_id = %s ORDER BY status
            """,
            (scope.call_id,),
        ).fetchall() == [
            ("awaiting_reconciliation", None, Decimal("0.01"), "same-provider-receipt"),
            ("settled", Decimal("0.00004"), Decimal("0.00004"), "same-provider-receipt"),
        ]
        pending_attempt = connection.execute(
            "SELECT attempt FROM model_call_ledger WHERE call_id = %s AND actual IS NULL",
            (scope.call_id,),
        ).fetchone()[0]
    with pytest.raises(ValueError, match="provider receipt is already charged"):
        ledger.settle(scope.call_id, pending_attempt, Decimal("0.00004"), "duplicate statement")
    ledger.settle(scope.call_id, pending_attempt, Decimal("0"), "verified duplicate receipt")


@pytest.mark.parametrize("manual_first", [False, True])
def test_duplicate_receipt_only_blocks_after_a_positive_charge(ledger, manual_first):
    install_price(ledger, flat=True)
    early = CallScope(uuid4(), "early-receipt", "evaluation")
    later = CallScope(uuid4(), "later-receipt", "evaluation")
    for scope in (early, later):
        ledger.dispatch(scope, 1, 1000, 1000, durable=True)
        ledger.record(
            scope,
            1,
            usage=None,
            response_id="shared-receipt",
            error_kind="timeout",
            retryable=True,
            durable=True,
        )
    if manual_first:
        ledger.settle(early.call_id, 1, Decimal("0.00004"), "provider statement")
    ledger.record(
        later,
        1,
        usage=Usage(12, 0, 2),
        response_id="shared-receipt",
        error_kind=None,
        retryable=False,
        durable=True,
    )
    with ledger.connect() as connection:
        result = connection.execute(
            "SELECT status, actual FROM model_call_ledger WHERE call_id = %s", (later.call_id,)
        ).fetchone()
    assert result == (
        ("awaiting_reconciliation", None) if manual_first else ("settled", Decimal("0.00004"))
    )


def test_manual_settlement_uses_the_callers_transaction(ledger):
    install_price(ledger)
    scope = CallScope(uuid4(), "rollback-statement", "evaluation")
    ledger.dispatch(scope, 1, 1000, 1000)
    assert ledger.latest_attempt(scope).status == "awaiting_receipt"
    with ledger.connect() as connection:
        with pytest.raises(billing.SettlementNotFound):
            billing.settle_attempt(connection, uuid4(), 1, Decimal("0.001"), "statement")
        assert billing.settle_attempt(
            connection, scope.call_id, 1, Decimal("0.001"), "statement"
        ) == (True, "awaiting_receipt")
        connection.rollback()
    assert ledger.latest_attempt(scope).status == "awaiting_receipt"
