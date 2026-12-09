import os
from contextlib import ExitStack
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from sqlalchemy import text

from app.database import get_engine, session_scope
from app.modules.identity import admin
from app.modules.operations.db import upgrade_database
from app.modules.operations.schema import SchemaStatus, migration_config

API = "/api/v1/admin/retention/evaluations"
PASSWORD = "Only-retention-test-2026"


def test_evaluation_retention_requires_a_session(monkeypatch):
    from app.main import app

    monkeypatch.setattr("app.main.schema_status", lambda: SchemaStatus("ready", "test", "test"))
    with TestClient(app) as client:
        assert client.get(API).status_code == 401
        assert client.post(f"{API}/preview", json={"batch_ids": [str(uuid4())]}).status_code == 401


@pytest.fixture
def workbench(monkeypatch):
    from app.main import app

    url = os.getenv("CXO_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires an isolated PostgreSQL server")
    schema = f"test_eval_retention_{uuid4().hex}"
    with psycopg.connect(url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setenv(
        "CXO_DATABASE_URL", make_conninfo(url, options=f"-c search_path={schema},public")
    )
    try:
        upgrade_database(get_engine(), migration_config())
        with session_scope() as session:
            for username in ("maintainer", "second-admin", "member"):
                account = admin.create_account(
                    session, username, PASSWORD, actor=None, action="account.fixture", reason="test"
                )
                account.must_change_password = False
                if username != "member":
                    admin.set_grant(session, None, account.id, "role", "admin", True, None, "test")
        with ExitStack() as clients:
            actors = {}
            for username in ("maintainer", "second-admin", "member"):
                client = clients.enter_context(TestClient(app))
                response = client.post(
                    "/api/v1/auth/login", json={"username": username, "password": PASSWORD}
                )
                assert response.status_code == 200, response.text
                actors[username] = client
            yield actors
    finally:
        get_engine().dispose()
        with psycopg.connect(url) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def _batch(session, *, kind="development", state="ended", review=False, reconcile=False):
    batch, case = uuid4(), uuid4()
    session.execute(
        text("""
            INSERT INTO evaluation_batch
                (id, kind, state, ended_at, pending_review, pending_reconciliation,
                 versions, group_summary)
            VALUES (:id, :kind, :state,
                CASE WHEN :state = 'ended' THEN now() - interval '75 days' END,
                :review, :reconcile, '{"system":"fixture-v1"}'::jsonb,
                '{"question":{"samples": 1}}'::jsonb)
        """),
        {"id": batch, "kind": kind, "state": state, "review": review, "reconcile": reconcile},
    )
    session.execute(
        text("""
            INSERT INTO evaluation_batch_case (id, batch_id, case_key, case_version, metric_results)
            VALUES (:id, :batch, 'Q-01', 'v1', '{"fact":{"score": 0.7,"status":"valid"}}')
        """),
        {"id": case, "batch": batch},
    )
    session.execute(
        text("""
            INSERT INTO evaluation_case_detail (case_result_id, payload)
            VALUES (:id, '{"answer":"fixture answer","scoring_basis":"evidence"}')
        """),
        {"id": case},
    )
    return str(batch), case


def _ledger(session, batch):
    price = session.scalar(
        text("""
            INSERT INTO model_price (model, source_url, effective_from,
                peak_cached, peak_uncached, peak_output, off_peak_cached, off_peak_uncached,
                off_peak_output)
            VALUES ('fixture', 'https://example.test/price', '2026-01-01', 1, 1, 1, 1, 1, 1)
            RETURNING id
        """)
    )
    session.execute(
        text("""
            INSERT INTO model_call_ledger (call_id, attempt, task_or_batch_id, scope, price_id,
                dispatch_intended_at, month, reserved, status)
            VALUES (:call, 1, :batch, 'evaluation', :price, now(), '2026-01-01', 1, 'unknown')
        """),
        {"call": uuid4(), "batch": batch, "price": price},
    )


def test_preview_retains_old_details_and_purge_preserves_scores_and_official_details(workbench):
    client = workbench["maintainer"]
    with session_scope() as session:
        batch, case = _batch(session)
        _, official_case = _batch(session, kind="independent")

    listed = client.get(API)
    assert listed.status_code == 200, listed.text
    assert "fixture answer" not in listed.text
    assert "scoring_basis" not in listed.text
    assert next(item for item in listed.json()["items"] if item["id"] == batch)["blockers"] == []
    preview = client.post(f"{API}/preview", json={"batch_ids": [batch]})
    assert preview.status_code == 200, preview.text
    planned = preview.json()
    assert planned["affected_batch_ids"] == [batch]
    assert planned["batches"][0]["detail_case_count"] == 1
    assert planned["total_detail_bytes"] > 0
    cases = f"{API}/{batch}/cases"
    original = client.get(cases).json()["items"][0]
    assert original["payload"]["answer"] == "fixture answer"
    assert workbench["member"].get(cases).status_code == 404
    with session_scope() as session:
        assert (
            session.scalar(
                text(
                    "SELECT payload->>'answer' FROM evaluation_case_detail WHERE case_result_id=:id"
                ),
                {"id": case},
            )
            == "fixture answer"
        )

    data = {"preview_id": planned["preview_id"], "reason": "Confirmed developer detail cleanup"}
    assert workbench["second-admin"].post(f"{API}/purge", json=data).status_code == 409
    response = client.post(f"{API}/purge", json=data)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "purged_batch_ids": [batch],
        "purged_detail_bytes": planned["total_detail_bytes"],
        "purged_case_count": 1,
    }
    assert client.post(f"{API}/purge", json=data).status_code == 409
    historical = client.get(cases).json()
    assert historical["detail_purged_at"]
    assert historical["items"] == [original | {"payload": None}]
    with session_scope() as session:
        assert session.scalars(text("SELECT case_result_id FROM evaluation_case_detail")).all() == [
            official_case
        ]
        assert session.execute(
            text("""
                SELECT case_key, case_version, metric_results, b.versions, b.group_summary,
                       b.detail_purged_at IS NOT NULL
                FROM evaluation_batch_case c JOIN evaluation_batch b ON b.id=c.batch_id
                WHERE c.id=:id
            """),
            {"id": case},
        ).one() == (
            "Q-01",
            "v1",
            {"fact": {"score": 0.7, "status": "valid"}},
            {"system": "fixture-v1"},
            {"question": {"samples": 1}},
            True,
        )
        assert session.execute(
            text("""
                SELECT object_id, reason, after->'purged_case_count' FROM audit_log
                WHERE action='retention.evaluation.purge'
            """),
        ).one() == (batch, data["reason"], 1)


def test_preview_protects_batches_with_pending_work_and_requires_admin(workbench):
    with session_scope() as session:
        running, _ = _batch(session, state="running")
        review, _ = _batch(session, review=True)
        reconcile, _ = _batch(session, reconcile=True)
        ledger, _ = _batch(session)
        _ledger(session, ledger)
        official, _ = _batch(session, kind="independent")

    data = {"batch_ids": [running, review, reconcile, ledger, official]}
    assert workbench["member"].get(API).status_code == 404
    assert workbench["member"].post(f"{API}/preview", json=data).status_code == 404
    response = workbench["maintainer"].post(f"{API}/preview", json=data)
    assert response.status_code == 200, response.text
    planned = response.json()
    assert planned["preview_id"] is None
    assert planned["affected_batch_ids"] == []
    assert {row["id"]: row["blockers"] for row in planned["batches"]} == {
        running: ["not_ended"],
        review: ["pending_review"],
        reconcile: ["pending_reconciliation"],
        ledger: ["pending_reconciliation"],
        official: ["independent_acceptance"],
    }


@pytest.mark.parametrize("change", ["review", "ledger", "detail"])
def test_confirmation_rechecks_work_and_exact_payload_before_deleting_any_batch(workbench, change):
    client = workbench["maintainer"]
    with session_scope() as session:
        first, _ = _batch(session)
        second, case = _batch(session)
    response = client.post(f"{API}/preview", json={"batch_ids": [first, second]})
    assert response.status_code == 200, response.text
    planned = response.json()
    assert set(planned["affected_batch_ids"]) == {first, second}
    with session_scope() as session:
        if change == "review":
            session.execute(
                text("UPDATE evaluation_batch SET pending_review=true WHERE id=:id"), {"id": second}
            )
        elif change == "ledger":
            _ledger(session, second)
        else:
            session.execute(
                text("""
                    UPDATE evaluation_case_detail
                    SET payload = jsonb_set(payload, '{answer}', '"another answer"')
                    WHERE case_result_id=:id
                """),
                {"id": case},
            )
    response = client.post(
        f"{API}/purge", json={"preview_id": planned["preview_id"], "reason": "stale preview"}
    )
    assert response.status_code == 409, response.text
    with session_scope() as session:
        assert session.scalar(text("SELECT count(*) FROM evaluation_case_detail")) == 2
        assert (
            session.scalar(
                text("SELECT count(*) FROM audit_log WHERE action='retention.evaluation.purge'")
            )
            == 0
        )
