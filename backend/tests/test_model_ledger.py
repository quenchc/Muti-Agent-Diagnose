import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx2
import psycopg
import pytest
from psycopg import sql

from app.modules.models import ledger as billing
from app.modules.models.deepseek import DeepSeekGateway
from app.modules.models.ledger import MODEL_ID, CallScope, DispatchBlocked, PostgresLedger, Usage


@pytest.fixture
def ledger():
    url = os.environ.get("CXO_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CXO_TEST_DATABASE_URL is required for PostgreSQL integration tests")
    schema = "test_m01b2_" + uuid4().hex
    with psycopg.connect(url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    def connect():
        return psycopg.connect(url, options=f"-c search_path={schema}")

    try:
        migration = (
            Path(__file__).resolve().parents[2] / "deploy/postgres/002-model-ledger.sql"
        ).read_text(encoding="utf-8")
        with connect() as connection:
            connection.autocommit = True
            connection.execute(migration)
        yield PostgresLedger(connect)
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def install_price(ledger):
    with ledger.connect() as connection:
        connection.execute(
            """
            INSERT INTO model_price (model, source_url, effective_from, peak_cached, peak_uncached,
                peak_output, off_peak_cached, off_peak_uncached, off_peak_output)
            VALUES (%s, 'https://example.test/price', now() - interval '1 day',
                .04, 2, 8, .02, 1, 4)
            """,
            (MODEL_ID,),
        )


def test_requires_an_active_price_before_registering_an_attempt(ledger):
    scope = CallScope(uuid4(), "test-question", "question")
    with pytest.raises(DispatchBlocked, match="missing_active_price"):
        ledger.dispatch(scope, 1, 1000, 1000)
    with ledger.connect() as connection:
        assert connection.execute("SELECT count(*) FROM model_call_ledger").fetchone() == (0,)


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
