from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, select
from test_diagnosis_progress import submitted  # noqa: F401
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.main import app
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.diagnosis.progress import EXECUTION_ROUNDS_KEY
from app.modules.identity import admin
from app.modules.identity.models import AuditLog
from app.modules.models.ledger import CallScope, PostgresLedger

BASE = f"{API}/admin/budget"
PRICE = {
    "source_url": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
    "effective_from": "2026-01-01T00:00:00+08:00",
    "peak_cached": "0.04",
    "peak_uncached": "2",
    "peak_output": "8",
    "off_peak_cached": "0.02",
    "off_peak_uncached": "1",
    "off_peak_output": "4",
    "reason": "验收价格夹具",
}


def test_budget_admin_routes_are_registered():
    paths = app.openapi()["paths"]
    assert {"get", "patch"} <= paths["/api/v1/admin/budget"].keys()
    assert "post" in paths["/api/v1/admin/budget/reconcile/{call_id}/{attempt}"]


def grant(ids, code, allowed=True):
    with session_scope() as session:
        admin.set_grant(session, None, ids["operator"], "permission", code, allowed, None, "test")


def set_month(actor, limit, *, expected=None):
    overview = actor.get(BASE).json()
    updated = actor.patch(
        BASE,
        json={
            "month": overview["current_month"],
            "limit": limit,
            "expected_limit": expected or overview["limit"],
            "reason": "验收调额",
        },
    )
    return updated


def test_monthly_admin_thresholds_and_authorization(submitted):  # noqa: F811
    actors, ids, task = submitted
    owner, operator = actors["owner"], actors["operator"]
    assert operator.get(BASE).status_code == 404 and owner.get(BASE).status_code == 404
    denied = {"manage_budget": False, "raise_task_limit": False}
    assert operator.get(BASE + "/access").json() == denied
    grant(ids, "manage_budget")
    assert operator.get(BASE + "/access").json() == denied | {"manage_budget": True}
    assert operator.get(f"{BASE}/diagnoses/{task['id']}").status_code == 404
    assert set_month(operator, "0.01").status_code == 200
    assert (
        operator.patch(
            BASE,
            headers={"Origin": "https://evil.example"},
            json={
                "month": operator.get(BASE).json()["current_month"],
                "limit": "0.02",
                "expected_limit": "0.01",
                "reason": "跨站来源应被拒绝",
            },
        ).status_code
        == 403
    )
    before = operator.get(BASE).json()
    assert Decimal(before["limit"]) == Decimal("0.01") and before["alert"] is None
    assert set_month(operator, "1", expected="200").status_code == 409
    assert (
        operator.post(
            BASE + "/prices", json=PRICE | {"source_url": "https://example.invalid/price"}
        ).status_code
        == 422
    )
    assert operator.post(BASE + "/prices", json=PRICE).status_code == 201
    assert operator.post(BASE + "/prices", json=PRICE).status_code == 409
    ledger = PostgresLedger()
    ledger.dispatch(CallScope(uuid4(), "eval-batch", "evaluation"), 1, 4000, 1)
    assert operator.get(BASE).json()["alert"] == 80
    ledger.dispatch(CallScope(uuid4(), "eval-batch", "evaluation"), 1, 750, 1)
    assert operator.get(BASE).json()["alert"] == 95
    with session_scope() as session:
        audit = session.scalar(select(AuditLog).where(AuditLog.action == "budget.monthly.change"))
        assert (Decimal(audit.before["limit"]), Decimal(audit.after["limit"]), audit.reason) == (
            Decimal(200),
            Decimal("0.01"),
            "验收调额",
        )
    grant(ids, "manage_budget", False)
    assert operator.get(BASE).status_code == 404


def test_late_settlement_stays_in_original_shanghai_month(submitted):  # noqa: F811
    actors, ids, _ = submitted
    operator = actors["operator"]
    grant(ids, "manage_budget")
    assert operator.post(BASE + "/prices", json=PRICE).status_code == 201
    november = datetime(2026, 11, 30, 15, 59, tzinfo=UTC)
    december = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)
    old = CallScope(uuid4(), "old-evaluation", "evaluation")
    free = CallScope(uuid4(), "free-evaluation", "evaluation")
    new = CallScope(uuid4(), "new-evaluation", "evaluation")
    ledger = PostgresLedger(clock=lambda: november)
    ledger.dispatch(old, 1, 2000, 1)
    ledger.dispatch(free, 1, 1000, 1)
    PostgresLedger(clock=lambda: december).dispatch(new, 1, 500, 1)
    nov = operator.get(BASE, params={"month": "2026-11"}).json()
    dec = operator.get(BASE, params={"month": "2026-12"}).json()
    assert {row["call_id"] for row in nov["reconciliation"]} == {
        str(old.call_id),
        str(free.call_id),
    }
    assert Decimal(nov["pending"]) == Decimal("0.006016")
    assert Decimal(dec["reserved"]) == Decimal("0.001008")
    pay = f"{BASE}/reconcile/{old.call_id}/1"
    payload = {"actual": "0.001", "evidence": "可信十一月账单 01"}
    assert operator.post(pay, json=payload).status_code == 200
    assert operator.post(pay, json=payload | {"evidence": "重复账单附件"}).status_code == 200
    assert operator.post(pay, json=payload | {"actual": "0.002"}).status_code == 409
    assert (
        operator.post(
            f"{BASE}/reconcile/{free.call_id}/1",
            json={
                "actual": "0",
                "evidence": "供应商确认未计费",
            },
        ).status_code
        == 200
    )
    updated = operator.get(BASE, params={"month": "2026-11"}).json()
    assert Decimal(updated["actual"]) == Decimal("0.001")
    assert Decimal(updated["reserved"]) == Decimal(updated["pending"]) == 0
    assert operator.get(BASE, params={"month": "2026-12"}).json() == dec
    with session_scope() as session:
        entries = session.scalars(
            select(AuditLog).where(AuditLog.action == "budget.attempt.settle")
        ).all()
        assert len(entries) == 2
        assert {row.reason for row in entries} == {"可信十一月账单 01", "供应商确认未计费"}


def test_raise_preserves_ledger_and_resumes_only_with_both_balances(submitted, monkeypatch):  # noqa: F811
    actors, ids, task = submitted
    owner, operator = actors["owner"], actors["operator"]
    task_id = UUID(task["id"])
    path, adjustment = f"{API}/diagnoses/{task_id}", f"{BASE}/diagnoses/{task_id}"
    grant(ids, "manage_budget")
    assert operator.post(BASE + "/prices", json=PRICE).status_code == 201
    ledger = PostgresLedger()
    ledger.dispatch(CallScope(uuid4(), str(task_id), "diagnosis"), 1, 1000, 1)

    def plan(expert, request, default, dispatch_guard, **kwargs):
        ledger.dispatch(CallScope(uuid4(), str(task_id), "diagnosis"), 1, 3_000_000, 1)
        return default

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-fixture")
    monkeypatch.setattr(execution, "_model_plan", plan)
    assert queue.run_next()
    paused = owner.get(path).json()
    assert (paused["state"], paused["reason"]) == ("paused", "task_budget")
    payload = {"limit": "7", "expected_limit": "5", "reason": "核准本任务额度"}
    assert owner.patch(adjustment, json=payload).status_code == 404
    assert operator.patch(adjustment, json=payload).status_code == 404
    grant(ids, "raise_task_limit")
    assert operator.patch(adjustment, json=payload).status_code == 404
    with session_scope() as session:
        admin.set_grant(session, None, ids["operator"], "project", "rd1", True, "read", "test")
    assert operator.patch(adjustment, json=payload | {"limit": "4"}).status_code == 422
    raised = operator.patch(adjustment, json=payload)
    assert raised.status_code == 200, raised.text
    value = raised.json()
    assert value["state"] == "paused" and value["attempts"] == 1
    assert Decimal(value["reserved"]) == Decimal("0.002008")
    assert set_month(operator, "6").status_code == 200
    still = owner.post(path + "/resume", json={}).json()
    assert (still["state"], still["reason"]) == ("paused", "monthly_budget")
    assert operator.post(path + "/resume", json={}).status_code == 404
    with session_scope() as session:
        now = session.scalar(select(func.clock_timestamp()))
    expired = PRICE | {
        "effective_from": (now - timedelta(minutes=10)).isoformat(),
        "effective_until": (now - timedelta(minutes=1)).isoformat(),
    }
    assert operator.post(BASE + "/prices", json=expired).status_code == 201
    stale = owner.post(path + "/resume", json={}).json()
    assert (stale["state"], stale["reason"]) == ("paused", "price_unavailable")
    revised = PRICE | {"effective_from": now.isoformat(), "peak_uncached": "1"}
    assert operator.post(BASE + "/prices", json=revised).status_code == 201
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "project", "rd1", False, "contribute", "test")
    assert owner.post(path + "/resume", json={}).status_code == 404
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "project", "rd1", True, "contribute", "test")
    assert owner.post(path + "/resume", json={}).json()["state"] == "queued"
    assert operator.get(adjustment).json()["attempts"] == 1
    with session_scope() as session:
        saved = session.get(DiagnosisTask, task_id)
        assert saved.progress[EXECUTION_ROUNDS_KEY] == 1
        audit = session.scalar(select(AuditLog).where(AuditLog.action == "budget.diagnosis.raise"))
        assert (Decimal(audit.before["limit"]), Decimal(audit.after["limit"]), audit.reason) == (
            Decimal(5),
            Decimal(7),
            payload["reason"],
        )
