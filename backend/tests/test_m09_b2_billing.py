import os
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.database import _engine
from app.modules.models.ledger import CallScope, DispatchBlocked, PostgresLedger
from app.modules.operations import recovery_billing as billing
from app.modules.operations.db import upgrade_database
from app.modules.operations.schema import migration_config


@pytest.mark.parametrize("kind", ["diagnosis", "question", "evaluation"])
def test_dispatch_fails_before_any_ledger_mutation_when_recovery_needs_billing(kind):
    class RecoveryConnection:
        def __enter__(self):
            return self

        def __exit__(self, *error):
            pass

        def execute(self, query, *parameters):
            if "pg_advisory_xact_lock" in query:
                return self
            if "to_regclass" in query:
                self.row = (True,)
            elif "FROM cxo_recovery.state" in query:
                self.row = (False,)
            else:
                raise AssertionError(f"Unexpected SQL before dispatch is blocked: {query}")
            return self

        def fetchone(self):
            return self.row

    with pytest.raises(DispatchBlocked, match="recovery_billing_pending"):
        PostgresLedger(connect=RecoveryConnection).dispatch(
            CallScope(uuid4(), "new", kind), 1, 5, 5
        )


def test_verified_provider_balance_limits_new_reservations_after_billing_review():
    now = datetime(2026, 12, 1, tzinfo=UTC)

    class ReconciledConnection:
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *error):
            pass

        def execute(self, query, *parameters):
            if "pg_advisory_xact_lock" in query or "UPDATE model_call_ledger" in query:
                return self
            if "to_regclass('cxo_recovery.state')" in query or "FROM cxo_recovery.state" in query:
                self.row = (True,)
            elif "to_regclass('cxo_deployment.retired')" in query:
                self.row = (False,)
            elif "SELECT status FROM model_call_ledger" in query:
                self.row = None
            elif "SELECT now" in query:
                self.row = (now, date(2026, 12, 1))
            elif "FROM model_price" in query:
                self.row = (1, None, Decimal(1), Decimal(1))
            elif "SELECT COALESCE(sum" in query:
                self.row = (Decimal("3.20"), Decimal(0), 0, Decimal(200), None)
            elif "FROM cxo_recovery.billing_month" in query:
                self.row = (Decimal("3.25"),)
            else:
                raise AssertionError(f"Unexpected SQL: {query}")
            return self

        def fetchone(self):
            return self.row

    ledger = PostgresLedger(connect=ReconciledConnection, clock=lambda: now)
    with pytest.raises(DispatchBlocked, match="monthly_budget_exceeded"):
        ledger.dispatch(CallScope(uuid4(), "query", "question"), 1, 50_000, 1)


def test_affected_periods_include_closed_months_elapsed_after_snapshot():
    months = billing._affected_months(
        datetime.fromisoformat("2026-10-31T18:00:00+00:00"), date(2027, 2, 1)
    )
    assert months == {date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)}


@pytest.mark.parametrize(
    ("billed", "available", "reserved", "message"),
    [
        ("1.50", "3", "1", "billed total"),
        ("1.25", "3", "0", "outstanding reserve"),
        ("1.25", "1.50", "1", "available balance"),
    ],
)
def test_reconciliation_requires_exact_ledger_totals_and_balance_for_all_reserves(
    billed, available, reserved, message
):
    previous, current = date(2026, 11, 1), date(2026, 12, 1)
    evidence = billing._parse_evidence(
        {
            "reference": "offline provider statement",
            "months": {
                "2026-11": {"billed": "4.75", "available": "2", "reserved": "1"},
                "2026-12": {"billed": billed, "available": available, "reserved": reserved},
            },
        }
    )
    with pytest.raises(billing.BillingReconciliationError, match=message):
        billing._verify_months(
            evidence.months,
            {previous: (Decimal("4.75"), Decimal(1)), current: (Decimal("1.25"), Decimal(1))},
            {previous, current},
            current,
        )


def test_current_dispatch_cap_keeps_funds_for_previous_month_late_receipts():
    previous, current = date(2026, 11, 1), date(2026, 12, 1)
    evidence = billing._parse_evidence(
        {
            "reference": "offline provider statement",
            "months": {
                "2026-11": {"billed": "4.75", "available": "2", "reserved": "1"},
                "2026-12": {"billed": "1.25", "available": "3", "reserved": "1"},
            },
        }
    )
    limits = billing._verify_months(
        evidence.months,
        {previous: (Decimal("4.75"), Decimal(1)), current: (Decimal("1.25"), Decimal(1))},
        {previous, current},
        current,
    )
    assert limits == {previous: Decimal("6.75"), current: Decimal("3.25")}


@pytest.mark.parametrize("value", [float("nan"), 0.1, "NaN", "-1", "0.0000000000001"])
def test_evidence_rejects_invalid_financial_amounts(value):
    with pytest.raises(billing.BillingReconciliationError, match="billed"):
        billing._parse_evidence(
            {
                "reference": "offline provider statement",
                "months": {"2026-12": {"billed": value, "available": "3", "reserved": "0"}},
            }
        )


def attempt(**changes):
    row = billing.Attempt(
        call_id=uuid4(),
        attempt=1,
        task_or_batch_id="existing-diagnosis",
        scope="diagnosis",
        price_id=1,
        dispatch_intended_at=datetime(2026, 12, 1, tzinfo=UTC),
        month=date(2026, 12, 1),
        reserved=Decimal("0.35"),
        status="awaiting_receipt",
        actual=None,
        provider_response_id=None,
        usage=None,
        settlement_evidence=None,
    )
    return replace(row, **changes)


def test_a_post_snapshot_attempt_without_receipt_keeps_its_reserve_and_identity():
    retired = attempt()

    recovered = billing._merge_attempt(None, retired, 4, None, "statement")

    assert recovered.key == retired.key
    assert recovered.price_id == 4
    assert recovered.status == "unknown"
    assert billing._totals([recovered]) == {date(2026, 12, 1): (Decimal(0), Decimal("0.35"))}


def test_late_receipt_replaces_snapshot_reserve_with_one_actual_charge():
    snapshot = attempt(provider_response_id="receipt-7")
    retired = replace(snapshot, status="awaiting_reconciliation", price_id=2)
    settlement = billing.Settlement(Decimal("0.12"), "receipt-7")

    recovered = billing._merge_attempt(snapshot, retired, 1, settlement, "statement")

    assert recovered.key == snapshot.key
    assert recovered.status == "settled"
    assert recovered.settlement_evidence == "recovery: statement"
    assert billing._totals([recovered]) == {date(2026, 12, 1): (Decimal("0.12"), Decimal(0))}


def test_duplicate_paid_receipt_across_attempts_blocks_reconciliation():
    receipt = attempt(status="settled", actual=Decimal("0.12"), provider_response_id="receipt-7")
    other_attempt = replace(receipt, attempt=2)

    with pytest.raises(billing.BillingReconciliationError, match="receipt appears twice"):
        billing._totals([receipt, other_attempt])


def test_rollback_preserves_a_receipt_on_the_previous_database():
    successor = attempt()
    previous = replace(
        successor,
        price_id=2,
        actual=Decimal("0.17"),
        status="settled",
        settlement_evidence="verified",
        provider_response_id="provider-receipt",
    )
    chosen = billing._rollback_receipt(previous, successor)
    assert chosen.actual == Decimal("0.17") and chosen.price_id == successor.price_id
    assert billing._merge_attempt(previous, chosen, 2, None, "rollback") == previous
    conflict = replace(successor, provider_response_id="another-receipt")
    assert billing._rollback_receipt(previous, conflict) == conflict


def test_reconciliation_writes_once_with_post_snapshot_usage_and_late_receipts():
    url = os.getenv("CXO_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires an isolated PostgreSQL server")
    source_name = f"m09_bill_src_{uuid4().hex[:10]}"
    target_name = f"m09_bill_dst_{uuid4().hex[:10]}"
    source_url = make_conninfo(url, dbname=source_name)
    target_url = make_conninfo(url, dbname=target_name)
    snapshot = datetime.now(UTC)
    period = snapshot.astimezone(billing.SHANGHAI).date().replace(day=1)
    late, paid, pending = uuid4(), uuid4(), uuid4()
    with psycopg.connect(url, autocommit=True) as admin:
        for db in (source_name, target_name):
            admin.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(db))
            )
        try:
            for config in (source_url, target_url):
                engine = _engine(config)
                try:
                    upgrade_database(engine, migration_config())
                finally:
                    engine.dispose()
                with psycopg.connect(config) as conn:
                    price_id = conn.execute("""
                        INSERT INTO model_price (model, source_url, effective_from,
                            peak_cached, peak_uncached, peak_output,
                            off_peak_cached, off_peak_uncached, off_peak_output)
                        VALUES ('fixture', 'https://example.test/price', '2026-01-01',
                                1, 1, 1, 1, 1, 1) RETURNING id
                    """).fetchone()[0]
                    conn.execute(
                        """
                        INSERT INTO model_call_ledger (
                          call_id, attempt, task_or_batch_id, scope, price_id,
                          dispatch_intended_at, month, reserved, status)
                        VALUES (%s, 1, 'fixture', 'diagnosis', %s, %s, %s, 1, 'awaiting_receipt')
                    """,
                        (late, price_id, snapshot, period),
                    )
                    if config == source_url:
                        conn.execute("CREATE SCHEMA cxo_deployment")
                        conn.execute("CREATE TABLE cxo_deployment.retired(successor text NOT NULL)")
                        conn.execute(
                            "INSERT INTO cxo_deployment.retired VALUES (%s)", (target_name,)
                        )
                        conn.execute(
                            """
                            INSERT INTO model_call_ledger (
                              call_id, attempt, task_or_batch_id, scope, price_id,
                              dispatch_intended_at, month, reserved, status, actual,
                              provider_response_id, settlement_evidence)
                            VALUES (%s, 1, 'paid', 'question', %s, %s, %s,
                                    1, 'settled', 1, 'paid-1', 'platform')
                        """,
                            (paid, price_id, snapshot, period),
                        )
                        conn.execute(
                            """
                            INSERT INTO model_call_ledger (
                              call_id, attempt, task_or_batch_id, scope, price_id,
                              dispatch_intended_at, month, reserved, status)
                            VALUES (%s, 1, 'pending', 'evaluation', %s, %s, %s, 0.35, 'unknown')
                        """,
                            (pending, price_id, snapshot, period),
                        )
                    else:
                        conn.execute("CREATE SCHEMA cxo_recovery")
                        conn.execute("""
                            CREATE TABLE cxo_recovery.state (
                                id boolean PRIMARY KEY, source_db text, backup_at timestamptz,
                                activated_at timestamptz, billing_reviewed_at timestamptz,
                                access_reviewed_at timestamptz
                            )
                        """)
                        conn.execute(
                            """
                            INSERT INTO cxo_recovery.state VALUES
                                (true, %s, %s, now(), NULL, NULL)
                        """,
                            (source_name, snapshot),
                        )
                        billing.initialize_billing(conn)
            evidence = {
                "reference": "isolated provider-statement",
                "months": {
                    period.isoformat()[:7]: {
                        "billed": "1.25",
                        "available": "2.00",
                        "reserved": "0.35",
                    }
                },
                "settlements": [
                    {
                        "call_id": str(late),
                        "attempt": 1,
                        "actual": "0.25",
                        "provider_response_id": "late-1",
                    }
                ],
            }
            with psycopg.connect(target_url) as target, psycopg.connect(source_url) as source:
                missing = dict(evidence, settlements=[])
                with pytest.raises(billing.BillingReconciliationError, match="billed total"):
                    billing.reconcile_billing(target, source, missing)
                assert billing.reconcile_billing(target, source, evidence)["repeated"] is False
                assert billing.reconcile_billing(target, source, evidence)["repeated"] is True
                assert target.execute("""
                    SELECT count(*), sum(actual), sum(reserved) FILTER (WHERE actual IS NULL)
                    FROM model_call_ledger
                """).fetchone() == (3, Decimal("1.25"), Decimal("0.35"))
                assert target.execute("""
                    SELECT access_reviewed_at IS NULL FROM cxo_recovery.state
                """).fetchone() == (True,)
        finally:
            for db in (target_name, source_name):
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(db)))
