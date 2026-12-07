import asyncio
from decimal import Decimal
from uuid import uuid4

import httpx2
import pytest
from test_database_migrations import database, install_revision  # noqa: F401
from test_deepseek import Code, completed, message
from test_model_ledger import install_price

from app.modules.models import deepseek
from app.modules.models.deepseek import DeepSeekGateway, GatewayError
from app.modules.models.ledger import CallScope, DispatchBlocked, PostgresLedger


@pytest.fixture
def durable_ledger(database):  # noqa: F811
    install_revision("head")
    ledger = PostgresLedger(database)
    install_price(ledger)
    return ledger


def call(ledger, scope, handler, *, on_retry=None):
    async def run():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            return await DeepSeekGateway("test-key", ledger, client).respond(
                scope,
                "Synthetic request",
                schema=Code,
                max_output_tokens=64,
                durable=True,
                on_retry=on_retry,
            )

    return asyncio.run(run())


def unexpected_request(_):
    pytest.fail("Provider request was replayed")


def test_worker_restart_resumes_only_failed_model_attempt(durable_ledger, monkeypatch):
    ledger = durable_ledger
    scope = CallScope(uuid4(), "resume-plan", "diagnosis")
    monkeypatch.setattr(deepseek.random, "uniform", lambda *_: 0.5)
    notifications = []
    for expected in (1, 2):

        def interrupt(next_attempt, error_kind):
            notifications.append((next_attempt, error_kind))
            if next_attempt == expected + 1:
                raise InterruptedError("worker lost during backoff")

        with pytest.raises(InterruptedError):
            call(ledger, scope, lambda _: httpx2.Response(429), on_retry=interrupt)
        with ledger.connect() as connection:
            status, outcome, was_retryable, seconds = connection.execute(
                """
                SELECT status, outcome, retryable,
                       extract(epoch FROM retry_not_before - clock_timestamp())
                FROM model_call_ledger WHERE call_id = %s AND attempt = %s
                """,
                (scope.call_id, expected),
            ).fetchone()
            assert (status, outcome, was_retryable) == (
                "awaiting_reconciliation",
                "rate_limit",
                True,
            )
            assert (1.5 if expected == 1 else 7.5) <= seconds <= (2.5 if expected == 1 else 8.5)
            connection.execute(
                """
                UPDATE model_call_ledger SET dispatch_intended_at = now() - interval '11 minutes',
                    retry_not_before = now() - interval '1 minute'
                WHERE call_id = %s AND attempt = %s
                """,
                (scope.call_id, expected),
            )

    assert notifications == [(2, "rate_limit"), (2, "rate_limit"), (3, "rate_limit")]

    def success(_):
        with ledger.connect() as connection:
            assert connection.execute(
                "SELECT attempt, status FROM model_call_ledger WHERE call_id = %s ORDER BY attempt",
                (scope.call_id,),
            ).fetchall() == [
                (1, "awaiting_reconciliation"),
                (2, "awaiting_reconciliation"),
                (3, "in_flight"),
            ]
        return httpx2.Response(200, json=completed(message('{"code":"A01"}')))

    result = call(ledger, scope, success)
    restarted = call(PostgresLedger(ledger.connect), scope, unexpected_request)
    assert restarted.structured == result.structured == Code(code="A01")
    assert restarted.response_id == result.response_id == "response-1"
    assert restarted.usage == result.usage
    with ledger.connect() as connection:
        assert connection.execute(
            "SELECT status, outcome, structured_result FROM model_call_ledger "
            "WHERE call_id = %s AND attempt = 3",
            (scope.call_id,),
        ).fetchone() == ("awaiting_reconciliation", "success", {"code": "A01"})


def test_redelivery_marks_pending_then_unknown_and_preserves_reservation(durable_ledger):
    ledger = durable_ledger
    scope = CallScope(uuid4(), "pending-plan", "diagnosis")
    ledger.dispatch(scope, 1, 1000, 1000)

    with pytest.raises(DispatchBlocked, match="attempt_already_registered:awaiting_receipt"):
        call(ledger, scope, unexpected_request)
    with ledger.connect() as connection:
        assert connection.execute(
            "SELECT status, reserved, actual FROM model_call_ledger WHERE call_id = %s",
            (scope.call_id,),
        ).fetchall() == [("awaiting_receipt", Decimal("0.01"), None)]
        connection.execute(
            "UPDATE model_call_ledger SET dispatch_intended_at = now() - interval '11 minutes' "
            "WHERE call_id = %s",
            (scope.call_id,),
        )

    with pytest.raises(DispatchBlocked, match="attempt_already_registered:unknown"):
        call(ledger, scope, unexpected_request)
    with ledger.connect() as connection:
        assert connection.execute(
            "SELECT status, reserved, actual FROM model_call_ledger WHERE call_id = %s",
            (scope.call_id,),
        ).fetchall() == [("unknown", Decimal("0.01"), None)]


def test_late_success_commits_result_without_changing_prior_settlement(durable_ledger):
    ledger = durable_ledger
    scope = CallScope(uuid4(), "settled-plan", "diagnosis")

    def success(_):
        assert ledger.latest_attempt(scope).status == "awaiting_receipt"
        ledger.settle(scope.call_id, 1, Decimal("0.0001"), "statement-1")
        return httpx2.Response(200, json=completed(message('{"code":"A02"}')))

    assert call(ledger, scope, success).structured == Code(code="A02")
    assert call(ledger, scope, unexpected_request).structured == Code(code="A02")
    with ledger.connect() as connection:
        assert connection.execute(
            "SELECT status, actual, settlement_evidence, outcome FROM model_call_ledger "
            "WHERE call_id = %s AND attempt = 1",
            (scope.call_id,),
        ).fetchone() == ("settled", Decimal("0.0001"), "statement-1", "success")


@pytest.mark.parametrize(
    ("http_status", "error_kind", "attempts"),
    [
        (401, "authentication", 1),
        (429, "rate_limit", 3),
    ],
)
def test_redelivery_does_not_resend_terminal_or_exhausted_attempts(
    durable_ledger,
    monkeypatch,
    http_status,
    error_kind,
    attempts,
):
    ledger = durable_ledger
    scope = CallScope(uuid4(), "unrecoverable-plan", "diagnosis")
    monkeypatch.setattr(deepseek, "BACKOFF", (0, 0))
    monkeypatch.setattr(deepseek.random, "uniform", lambda *_: 0)
    with pytest.raises(GatewayError, match=error_kind):
        call(ledger, scope, lambda _: httpx2.Response(http_status))
    with pytest.raises(GatewayError, match=error_kind):
        call(PostgresLedger(ledger.connect), scope, unexpected_request)

    with ledger.connect() as connection:
        assert connection.execute(
            "SELECT count(*) FROM model_call_ledger WHERE call_id = %s",
            (scope.call_id,),
        ).fetchone() == (attempts,)


def test_transactional_dispatch_guard_prevents_unsent_reservation(durable_ledger):
    scope = CallScope(uuid4(), "cancelled-plan", "diagnosis")

    def cancel(connection):
        assert (
            connection.execute(
                "SELECT status FROM model_call_ledger WHERE call_id = %s",
                (scope.call_id,),
            ).fetchone()
            is None
        )
        raise DispatchBlocked("task_state_changed")

    ledger = PostgresLedger(durable_ledger.connect, connection_dispatch_guard=cancel)
    with pytest.raises(DispatchBlocked, match="task_state_changed"):
        call(ledger, scope, unexpected_request)

    with ledger.connect() as connection:
        assert connection.execute(
            "SELECT count(*) FROM model_call_ledger WHERE call_id = %s",
            (scope.call_id,),
        ).fetchone() == (0,)


def test_cancel_during_provider_request_keeps_receipt_and_stops_retry(durable_ledger, monkeypatch):
    scope = CallScope(uuid4(), "cancel-retry", "diagnosis")
    with durable_ledger.connect() as connection:
        connection.execute("CREATE TABLE test_dispatch_gate (canceled boolean NOT NULL)")
        connection.execute("INSERT INTO test_dispatch_gate VALUES (false)")

    def guard(connection):
        if connection.execute("SELECT canceled FROM test_dispatch_gate FOR UPDATE").fetchone()[0]:
            raise DispatchBlocked("task_state_changed")

    def provider(_):
        with ledger.connect() as connection:
            connection.execute("SET LOCAL lock_timeout = '2s'")
            connection.execute("UPDATE test_dispatch_gate SET canceled = true")
        return httpx2.Response(429)

    ledger = PostgresLedger(durable_ledger.connect, connection_dispatch_guard=guard)
    monkeypatch.setattr(deepseek, "BACKOFF", (0, 0))
    monkeypatch.setattr(deepseek.random, "uniform", lambda *_: 0)
    with pytest.raises(DispatchBlocked, match="task_state_changed"):
        call(ledger, scope, provider)

    with ledger.connect() as connection:
        assert connection.execute(
            """
            SELECT attempt, outcome, status, reserved > 0, actual
            FROM model_call_ledger WHERE call_id = %s
            """,
            (scope.call_id,),
        ).fetchall() == [(1, "rate_limit", "awaiting_reconciliation", True, None)]
