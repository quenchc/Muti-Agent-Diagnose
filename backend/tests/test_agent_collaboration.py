import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest
from test_agent_decisions import observation, run, sample
from test_data_batches import data_workspace, register  # noqa: F401
from test_diagnosis_intake import create, edit
from test_resources import workbench  # noqa: F401

from app.database import session_scope
from app.modules.assets.batch_store import set_current_batch
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.agent_contracts import STATE_KEY
from app.modules.diagnosis.collaboration import Board, answer, consume, submit
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.diagnosis.models import DiagnosisTask


def setup_board():
    req = sample()
    hit = observation(req, name_only=True)
    result = run(req, hit, hit)
    board = Board(
        task_id=req.task_id, requirement_version_id=req.requirement_version_id, basis="one"
    )
    return req, board, next(m for m in result.shared.messages if m.subject == "coverage")


def test_duplicate_late_and_cross_task():
    req, board, msg = setup_board()
    ticket = submit(req, board, msg)
    duplicate = msg.model_copy(update=dict(message_id="other", correlation_id="other"))
    assert submit(req, board, duplicate) is ticket
    assert len(board.tickets) == 1
    with pytest.raises(ValueError):
        submit(sample("D06"), board, msg)
    ticket.status = "dispatched"
    assert not answer(req, board, ticket, "迟到", basis="old")
    assert ticket.status == "dispatched"
    assert answer(req, board, ticket, "未核实", basis="one")
    assert not answer(req, board, ticket, "重复", basis="one")
    assert consume(board) == ["solutions"]
    assert consume(board) == []


def test_cycle_stops_without_waiting():
    req, board, msg = setup_board()
    for i, (sender, receiver) in enumerate(
        [("solutions", "assets"), ("assets", "compliance"), ("compliance", "solutions")]
    ):
        name = f"edge-{i}"
        ticket = submit(
            req,
            board,
            msg.model_copy(
                update=dict(
                    sender=sender,
                    receiver=receiver,
                    subject=name,
                    message_id=name,
                    correlation_id=name,
                )
            ),
        )
    assert ticket.status == "unresolved"
    assert ticket.reason == "cycle"


@pytest.mark.parametrize("revoke", [True, False])
def test_worker_yields_and_resumes(data_workspace, monkeypatch, revoke):  # noqa: F811
    actors, ids = data_workspace
    register("confirmed")
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "confirmed")
    for key in ("CXO_SOLUTION_AGENT", "CXO_DOMAIN_AGENTS", "CXO_AGENT_COLLABORATION"):
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    owner = actors["owner"]
    url, draft = create(owner, text="诊断 rd1 里程碑能否复用")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="研发复盘",
        expected_outputs=["reuse"],
        items=[
            dict(text="完整项目覆盖", priority="required"),
            dict(text="员工级明细权限", priority="required"),
        ],
    )
    response = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert response.status_code == 201, response.text
    task_id = UUID(response.json()["task"]["id"])
    monkeypatch.delenv("CXO_AGENT_COLLABORATION")
    seen = []
    original = execution.execute_tool

    def tool(session, actor, req, manifest, expert, call, **kw):
        if call.tool == "knowledge":
            seen.append(expert)
            return ToolResult(status="no_result", scope=ToolScope(project_codes=["rd1"]))
        return original(session, actor, req, manifest, expert, call, **kw)

    monkeypatch.setattr(execution, "execute_tool", tool)

    def step():
        assert queue.run_next()
        with session_scope() as session:
            task = session.get(DiagnosisTask, task_id)
            assert not task.clarifications and not task.execution_report_version_id
            return task.state, task.progress[STATE_KEY]

    status, state = step()
    assert status == "running" and state["blocked"] == ["solutions"]
    assert {t["status"] for t in state["tickets"].values()} == {"pending"}
    assert seen == ["solutions", "solutions"]
    if revoke:
        from app.modules.identity import admin
        from app.modules.identity.models import Account

        with session_scope() as session:
            admin.create_field(
                session,
                session.get(Account, ids["operator"]),
                "rd1",
                "milestone_no",
                "编号",
                "restricted",
                "test",
            )
        assert not queue.run_next()
        with session_scope() as session:
            task = session.get(DiagnosisTask, task_id)
            assert task.state == "incomplete"
            board = task.progress[STATE_KEY]
            assert {t["status"] for t in board["tickets"].values()} == {"stale"}
            assert not board["receipts"] and seen == ["solutions", "solutions"]
        return
    # A fresh interpreter has no in-memory expert state, mocks or previous lease.
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.modules.diagnosis.queue import run_next; assert run_next()",
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=60,
    )
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert task.state == "running"
        dispatched = task.progress[STATE_KEY]
    assert {t["status"] for t in dispatched["tickets"].values()} == {"dispatched"}
    from app.modules.diagnosis.domain_agents import DomainRun

    def interrupt(*args):
        raise queue.maintenance.MaintenancePause()

    with monkeypatch.context() as patch:
        patch.setattr(DomainRun, "conclude", interrupt)
        status, recovered = step()
        assert status == "running" and recovered == dispatched
    assert seen.count("compliance") == 1
    for _ in range(10):
        status, state = step()
        if status == "incomplete":
            break
    assert status == "incomplete"
    assert len(state["tickets"]) == 2
    assert all(t["status"] == "consumed" for t in state["tickets"].values())
    assert seen.count("solutions") == 2
    assert seen.count("compliance") == 2
    assert state["round_number"] == 2
    assert state["receipts"].keys() == {"solutions"}
    assert not queue.run_next()


@pytest.mark.parametrize(("case", "matched"), [("D02", 25), ("D10", 23)])
def test_parallel_domain_replies_and_durable_consumption(case, matched, request):
    from threading import Barrier

    from app.modules.diagnosis.collaboration import CollaborationRun
    from app.modules.diagnosis.domain_agents import DomainRun
    from app.modules.diagnosis.execution_types import AssetRef

    req = sample(case)
    hit = observation(req, name_only=True)
    board = Board(task_id=req.task_id, requirement_version_id=req.requirement_version_id)
    barrier = Barrier(2, timeout=5)
    calls = []

    def invoke(expert, call, target=None):
        calls.append((expert, call.tool))
        if call.tool == "catalog" or (expert == "compliance" and not target):
            barrier.wait()
        scope = ToolScope(project_codes=req.card.project_codes, data_batch_id=req.card.batch_id)
        if call.tool == "metadata":
            return ToolResult(status="ok", scope=scope, data={"restricted": case == "D10"})
        if call.tool == "mapping":
            scope.asset = call.asset
            scope.asset_version = "ms-v1"
            return ToolResult(
                status="ok" if matched == 25 else "insufficient",
                scope=scope,
                data=dict(
                    required=25, matched=matched, mapping_version="map-v1", missing=25 - matched
                ),
                evidence_refs=[
                    AssetRef(asset=name, asset_version=version, project_code=p)
                    for p in scope.project_codes
                    for name, version in [
                        (call.asset, "ms-v1"),
                        ("source_project_mapping", "map-v1"),
                    ]
                ],
            )
        return ToolResult(status="no_result", scope=scope)

    domains = DomainRun(
        execution.SolutionRun(req, lambda _: hit),
        execution._asset_calls(req.card, all_projects=True),
        invoke,
        8,
    )
    for _ in range(12):
        CollaborationRun(domains, board, {}).run()
        board = Board.model_validate_json(board.model_dump_json())
        if board.phase == "done":
            break
    assert board.phase == "done" and not board.blocked
    assert set(board.receipts) == {"solutions"}
    inbox = board.receipts["solutions"]
    assert f"{matched}/25" in inbox["coverage"]
    request.node.user_properties.extend(
        [
            ("coverage", inbox["coverage"]),
            ("permission", inbox["isolation"]),
            ("rounds", board.round_number),
            ("tools", len(calls) + len(board.solution.statuses)),
        ]
    )
    if case == "D10":
        assert "92.00%" in inbox["coverage"] and "部分" in inbox["coverage"]
        assert "字段限制" in inbox["isolation"] and not board.fit.recommendations
        assert inbox["coverage"] in board.fit.pending_checks
    else:
        assert "完整覆盖" in inbox["coverage"]
    assert board.round_number == 2 and len(board.targets) == 1
    assert board.targets[0].priority == "permission"
    assert calls.count(("assets", "mapping")) == 1
    replies = [m for m in board.messages if m.type == "RESPONSE"]
    assert len(replies) == len(board.tickets) == 2
    proof = next(m for m in replies if m.subject == "coverage")
    assert {board.evidence[k]["asset_version"] for k in proof.evidence_refs} == {"map-v1", "ms-v1"}
    original = board.model_dump()
    CollaborationRun(domains, board, {}).run()
    assert board.model_dump() == original


def test_expired_basis_blocks_consumption():
    from app.modules.diagnosis.collaboration import invalidate

    req, board, msg = setup_board()
    ticket = submit(req, board, msg)
    ticket.status = "dispatched"
    invalidate(board)
    assert not answer(req, board, ticket, "过期", basis="one")
    assert ticket.status == "stale" and board.late == [msg.correlation_id]
    assert consume(board) == [] and len(board.messages) == 1


def test_old_plan_reply_is_audit_only():
    req, board, msg = setup_board()
    old = submit(req, board, msg)
    old.status = "dispatched"
    new = submit(
        req,
        board,
        msg.model_copy(update=dict(plan_version=2, message_id="second", correlation_id="v2")),
    )
    assert new.status == "pending" and old.status == "stale"
    assert not answer(req, board, old, "旧方案回复", basis="one")
    assert not consume(board) and board.late == ["coverage"]


def test_round_limit_prevents_additional_investigation():
    from app.modules.diagnosis.collaboration import CollaborationRun
    from app.modules.diagnosis.domain_agents import DomainRun
    from app.modules.diagnosis.lookup import MAX_LOOKUP_ROUNDS

    req, board, _ = setup_board()
    calls = []

    def miss(expert, call):
        calls.append(call.tool)
        return ToolResult(status="no_result", scope=ToolScope(project_codes=req.card.project_codes))

    domains = DomainRun(
        execution.SolutionRun(req, lambda _: observation(req, name_only=True)), [], miss, 8
    )
    graph = CollaborationRun(domains, board, {})
    graph.run()
    graph.run()
    graph.run()
    count = len(calls)
    board.round_number = MAX_LOOKUP_ROUNDS
    graph.run()
    assert board.phase == "done" and len(calls) == count
    assert not board.targets and any(t.reason == "round_limit" for t in board.tickets.values())


def test_two_concurrent_claims_cannot_consume_same_reply(data_workspace, monkeypatch):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from test_diagnosis_lifecycle import _submit

    from app.modules.diagnosis.collaboration import CollaborationRun

    actors, _ = data_workspace
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    for key in ("CXO_SOLUTION_AGENT", "CXO_DOMAIN_AGENTS", "CXO_AGENT_COLLABORATION"):
        monkeypatch.setenv(key, "1")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(
        execution,
        "execute_tool",
        lambda *a, **kw: ToolResult(status="no_result", scope=ToolScope()),
    )
    task_id = _submit(actors["owner"], title="完整项目覆盖")
    for _ in range(3):
        assert queue.run_next()
    with session_scope() as session:
        state = session.get(DiagnosisTask, task_id).progress[STATE_KEY]
        assert any(t["status"] == "answered" for t in state["tickets"].values())
    ready, release = Event(), Event()
    original = CollaborationRun.route

    def pause(self, req):
        original(self, req)
        ready.set()
        assert release.wait(10)

    monkeypatch.setattr(CollaborationRun, "route", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(queue.run_next)
        try:
            assert ready.wait(10)
            assert not queue.run_next()
        finally:
            release.set()
        assert first.result()
    with session_scope() as session:
        state = session.get(DiagnosisTask, task_id).progress[STATE_KEY]
        assert len(state["receipts"]["solutions"]) == 1


@pytest.mark.parametrize("cache_hit", [True, False])
def test_policy_reuse_or_targeted_investigation(cache_hit):
    from uuid import uuid4

    from app.modules.diagnosis.collaboration import CollaborationRun
    from app.modules.diagnosis.domain_agents import DomainRun
    from app.modules.diagnosis.lookup import policy_targets
    from app.modules.diagnosis.progress import ClauseRef

    req = sample()
    hit = observation(req, name_only=True)
    board = Board(task_id=req.task_id, requirement_version_id=req.requirement_version_id)
    calls = []

    def invoke(expert, call, target=None):
        scope = ToolScope(project_codes=req.card.project_codes)
        if expert == "assets":
            return ToolResult(status="no_result", scope=scope)
        calls.append(target)
        policies = []
        refs = []
        for gap in policy_targets(req.card):
            if (not target and not cache_hit) or (target and target != gap):
                continue
            ref = ClauseRef(version_id=uuid4(), region_id="r1")
            refs.append(ref)
            policies.append(
                dict(
                    key=gap.key,
                    scope=gap.scope.model_dump(),
                    status="verified",
                    value="授权范围内",
                    proofs=[dict(document_id=str(uuid4()), ref=ref.model_dump(mode="json"))],
                )
            )
        return ToolResult(status="ok", scope=scope, data={"policies": policies}, evidence_refs=refs)

    domains = DomainRun(execution.SolutionRun(req, lambda _: hit), [], invoke, 8)
    graph = CollaborationRun(domains, board, {})
    for _ in range(15):
        graph.run()
        if board.phase == "done":
            break
    assert board.phase == "done"
    assert len(calls) == (1 if cache_hit else 1 + len(list(policy_targets(req.card))))
    assert board.round_number == len(calls)
    assert not board.lookup.unresolved
    assert board.receipts["solutions"]["isolation"] == "已核实适用制度依据"
    assert board.evidence
    restored = Board.model_validate_json(board.model_dump_json())
    restored.check(req)
    restored.evidence.clear()
    with pytest.raises(ValueError):
        restored.check(req)
