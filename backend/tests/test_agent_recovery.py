import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import httpx2
import pytest
from sqlalchemy import func, select
from test_deepseek import completed, message
from test_diagnosis_lifecycle import _submit
from test_model_ledger import install_price
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.agent_contracts import CONFIG_KEY, REVISION_GRAPH, STATE_KEY
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.diagnosis.models import DiagnosisCall, DiagnosisTask
from app.modules.models.ledger import CallScope, DispatchBlocked, PostgresLedger
from app.modules.resources.models import ReportVersion


class Crash(BaseException):
    """Bypass normal worker error handling at a transaction boundary."""


@pytest.fixture
def job(workbench, monkeypatch, request):  # noqa: F811
    owner = workbench[0]["owner"]
    for flag in ("SOLUTION_AGENT", "DOMAIN_AGENTS", "AGENT_COLLABORATION", "AGENT_REVISIONS"):
        monkeypatch.setenv("CXO_" + flag, "1")
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    task_id = _submit(owner, title="完整项目覆盖及权限隔离")
    monkeypatch.delenv("CXO_AGENT_REVISIONS")
    monkeypatch.setattr(
        execution,
        "execute_tool",
        lambda *a, **k: ToolResult(status="no_result", scope=ToolScope(project_codes=["rd1"])),
    )
    url = f"{API}/diagnoses/{task_id}"
    trace = []
    request.node.user_properties.append(("trace", trace))

    def snapshot():
        with session_scope() as session:
            task = session.get(DiagnosisTask, task_id)
            assert task.progress[CONFIG_KEY]["graph_version"] == REVISION_GRAPH
            reports = session.scalar(
                select(func.count())
                .select_from(ReportVersion)
                .where(ReportVersion.requirement_version_id == task.requirement_version_id)
            )
            assert reports == 0 and not task.execution_report_version_id
            tools = session.scalar(
                select(func.count())
                .select_from(DiagnosisCall)
                .where(DiagnosisCall.task_id == task_id)
            )
            board = task.progress.get(STATE_KEY, {})
            with PostgresLedger().connect() as conn:
                ledger = conn.execute(
                    "SELECT status,count(*),sum(reserved),sum(actual) FROM model_call_ledger "
                    "WHERE task_or_batch_id=%s GROUP BY status",
                    (str(task_id),),
                ).fetchall()
            trace.append(
                dict(
                    state=task.state,
                    reason=task.progress.get("reason"),
                    messages=len(board.get("messages", [])),
                    reports=reports,
                    tools=tools,
                    ledger=ledger,
                    rounds=board.get("round_number"),
                )
            )
            return trace[-1], board

    return task_id, owner, url, snapshot


def gateway(monkeypatch, handler):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic")
    client = httpx2.AsyncClient
    monkeypatch.setattr(
        execution.httpx2,
        "AsyncClient",
        lambda **kw: client(transport=httpx2.MockTransport(handler), **kw),
    )


def test_redelivery_before_and_after_intent(job, monkeypatch):
    _, owner, url, snapshot = job
    install_price(PostgresLedger())
    sent = []

    reserve = PostgresLedger._reserve

    def crash(*args):
        reserve(*args)
        raise Crash()

    def send(req):
        sent.append(1)
        raise Crash()

    gateway(monkeypatch, send)
    with monkeypatch.context() as patch:
        patch.setattr(PostgresLedger, "_reserve", crash)
        with pytest.raises(Crash):
            queue.run_next()
    assert not snapshot()[0]["ledger"] and not sent
    with pytest.raises(Crash):
        queue.run_next()
    initial = snapshot()[0]["ledger"]
    assert initial[0][0] == "in_flight" and initial[0][2] > 0
    assert queue.run_next()
    state, board = snapshot()
    assert not board and state["state"] == "paused" and state["reason"] == "in_flight"
    assert state["ledger"][0][0] == "awaiting_receipt"
    with PostgresLedger().connect() as conn:
        conn.execute(
            "UPDATE model_call_ledger SET dispatch_intended_at=now()-interval '11 minutes'"
        )
    queue.expire_attempts()
    state, _ = snapshot()
    assert state["reason"] == "unknown_receipt"
    assert state["ledger"] == [("unknown", 1, initial[0][2], None)]
    assert owner.post(url + "/resume", json={}).is_success
    queue.run_next()
    assert snapshot()[0]["reason"] == "unknown_receipt" and sent == [1]


def test_price_preflight_and_recovery(job, monkeypatch):
    _, owner, url, snapshot = job
    sent = []

    def send(req):
        sent.append(1)
        choice = "initial" if len(sent) == 1 else "alternate"
        return httpx2.Response(200, json=completed(message(json.dumps({"strategy": choice}))))

    gateway(monkeypatch, send)
    assert queue.run_next()
    state, _ = snapshot()
    assert (state["state"], state["reason"]) == ("paused", "price_unavailable")
    assert not state["ledger"] and not sent
    assert owner.post(url + "/resume", json={}).json()["state"] == "paused"
    install_price(PostgresLedger())
    assert owner.post(url + "/resume", json={}).json()["state"] == "queued"
    assert queue.run_next()
    assert snapshot()[1]["solution"]["stop"] == "no_progress" and len(sent) == 2


def test_global_cap_survives_resume(job, monkeypatch):
    task_id, owner, url, snapshot = job
    ledger = PostgresLedger()
    install_price(ledger)
    gateway(monkeypatch, lambda req: pytest.fail("over cap"))
    for i in range(20):
        scope = CallScope(uuid4(), str(task_id), "diagnosis")
        for attempt in range(1, 4 if i < 19 else 3):
            ledger.dispatch(scope, attempt, 1, 1)
            ledger.record(
                scope, attempt, usage=None, response_id=None, error_kind="timeout", retryable=True
            )
    barrier = Barrier(2)

    def last(expert):
        barrier.wait(timeout=10)
        try:
            ledger.dispatch(CallScope(expert, str(task_id), "diagnosis"), 1, 1, 1)
        except DispatchBlocked as exc:
            return str(exc)
        return "sent"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(last, [uuid4(), uuid4()])) == ["diagnosis_call_limit", "sent"]
    assert queue.run_next()
    state, _ = snapshot()
    assert state["reason"] == "call_limit" and sum(row[1] for row in state["ledger"]) == 60
    assert owner.post(url + "/resume", json={}).json()["state"] == "paused"
    assert not queue.run_next()


@pytest.mark.parametrize("limit", ["expert_tool_limit", "lookup_round_limit"])
def test_limit_persists_across_resume(job, monkeypatch, limit):
    from app.modules.diagnosis.execution_types import QualityCall

    task_id, owner, url, snapshot = job
    if limit == "expert_tool_limit":
        monkeypatch.setattr(
            execution,
            "_asset_calls",
            lambda *a, **k: [QualityCall(asset="milestone", rule_id=f"check{i}") for i in range(9)],
        )
    for _ in range(3):
        assert queue.run_next()
    before, board = snapshot()
    if limit == "lookup_round_limit":
        assert board["phase"] == "route"
        with session_scope() as session:
            task = session.get(DiagnosisTask, task_id)
            task.progress = task.progress | {STATE_KEY: board | {"round_number": 4}}
        assert queue.run_next()
    else:
        assert len(board["domain"]["checks"]) == 8
        assert any("未执行" in gap for gap in board["domain"]["gaps"])
    state, board = snapshot()
    assert state["state"] == "paused" and board["resource_limit"] == limit
    assert state["tools"] == before["tools"]
    assert owner.post(url + "/resume", json={}).json()["state"] == "paused"
    assert not queue.run_next()
    assert snapshot() == (state, board)
    assert owner.post(url + "/cancel", json={}).json()["state"] == "cancelled"
    assert owner.post(url + "/resume", json={}).json()["state"] == "cancelled"
    assert not queue.run_next() and snapshot()[0]["tools"] == state["tools"]


@pytest.mark.parametrize("revoke", [True, False])
def test_committed_reply_after_interruption(job, monkeypatch, workbench, revoke):  # noqa: F811
    from app.modules.diagnosis.domain_agents import DomainRun
    from app.modules.identity import admin

    _, owner, url, snapshot = job
    assert queue.run_next() and queue.run_next()

    def crash(*args):
        raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(DomainRun, "conclude", crash)
        with pytest.raises(Crash):
            queue.run_next()
    interrupted, board = snapshot()
    assert board["phase"] == "domains"
    assert queue.run_next()
    replied, board = snapshot()
    assert replied["tools"] == interrupted["tools"]
    assert any(t["status"] == "answered" for t in board["tickets"].values())
    assert owner.post(url + "/cancel", json={}).json()["state"] == "cancelled"
    assert not queue.run_next()
    if revoke:
        with session_scope() as session:
            admin.set_grant(
                session, None, workbench[1]["owner"], "project", "rd1", False, "contribute", "test"
            )
        assert owner.post(url + "/resume", json={}).status_code == 404
        assert owner.get(url).status_code == 404
        assert not queue.run_next()
        assert snapshot()[0]["state"] == "cancelled"
        return
    assert owner.post(url + "/resume", json={}).json()["state"] == "queued"
    assert queue.run_next()
    resumed, board = snapshot()
    assert resumed["tools"] == replied["tools"]
    assert any(t["status"] == "consumed" for t in board["tickets"].values())
    for _ in range(5):
        if not queue.run_next():
            break
    state, board = snapshot()
    assert state["state"] == "incomplete" and not queue.run_next()
    assert state["messages"] == len({m["message_id"] for m in board["messages"]})
    assert any(t["reason"] == "no_progress" for t in board["tickets"].values())
    assert STATE_KEY not in owner.get(url).text


def test_insufficient_balance_never_reaches_provider(job, monkeypatch):
    _, owner, url, snapshot = job
    ledger = PostgresLedger()
    install_price(ledger)
    with ledger.connect() as conn:
        conn.execute("UPDATE model_price SET peak_output=50000")
    gateway(monkeypatch, lambda req: pytest.fail("unfunded request"))
    assert queue.run_next()
    state, _ = snapshot()
    assert (state["state"], state["reason"]) == ("paused", "task_budget")
    assert not state["ledger"] and not state["tools"]
    assert owner.post(url + "/resume", json={}).json()["reason"] == "task_budget"
    assert not queue.run_next()


def test_revision_request_replay(job, monkeypatch):
    """Use the D04 graph fixture with real leases, committed calls and task JSONB."""
    from test_agent_revisions import scripted_domains

    from app.modules.diagnosis import revisions
    from tools.b0 import request

    task_id, _, _, snapshot = job
    req = request("D04", {"required": False})
    with session_scope() as session:
        req.task_id = task_id
        req.requirement_version_id = session.get(DiagnosisTask, task_id).requirement_version_id
    board = revisions.RevisionBoard(
        task_id=task_id, requirement_version_id=req.requirement_version_id
    )
    calls = []

    def step():
        nonlocal board
        with session_scope() as lease:
            claim = queue._claim(lease)
            assert claim.task_id == task_id
            _, saved = snapshot()
            if saved:
                board = revisions.RevisionBoard.model_validate(saved)
            domains = scripted_domains(req, "D04", calls)
            scripted = domains.invoke

            def invoke(expert, call, target=None):
                return claim.call(
                    expert,
                    call,
                    target,
                    board.round_number,
                    lambda *_: scripted(expert, call, target),
                )

            domains.invoke = invoke
            domains.solutions.lookup = lambda call: invoke("solutions", call)
            run = revisions.RevisionRun(domains, board, claim.inputs)
            run.run()
            board.check(req)
            with session_scope() as session:
                task, actor, version = claim.verify(session, lock=True)
                claim.check_inputs(session, task, actor, version)
                task.progress = task.progress | {STATE_KEY: board.model_dump(mode="json")}

    for _ in range(10):
        step()
        if board.revising:
            break
    assert board.revising and len(board.plans) == 1
    before, saved = snapshot()
    assert {t.request.subject for t in board.tickets.values() if t.status == "dispatched"} == {
        "revise",
        "aggregate",
    }

    def crash(*args, **kwargs):
        raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(revisions, "answer", crash)
        with pytest.raises(Crash):
            step()
    interrupted, pending = snapshot()
    assert pending == saved and interrupted["tools"] == before["tools"] + 2
    count = len(calls)
    step()
    final, _ = snapshot()
    assert len(calls) == count and final["tools"] == interrupted["tools"]
    assert board.phase == "done" and [p.version for p in board.plans] == [1, 2]
    assert final["messages"] == before["messages"] + 2
    assert all(t.status == "consumed" for t in board.tickets.values())
