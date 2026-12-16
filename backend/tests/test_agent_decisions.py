import json
from uuid import uuid4

import httpx2
import pytest
from test_deepseek import completed, message
from test_diagnosis_lifecycle import _submit
from test_knowledge import knowledge_workbench, resource_workbench  # noqa: F401
from test_model_ledger import install_price
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.agent_contracts import CONFIG_KEY, STATE_KEY, Simulation
from app.modules.diagnosis.agent_contracts import SOLUTION_GRAPH as GRAPH
from app.modules.diagnosis.execution import SolutionRun, execution_for
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.diagnosis.progress import ClauseRef
from app.modules.diagnosis.reliability import DurableExecution
from app.modules.models.ledger import PostgresLedger
from tools.b0 import request, sources


def sample(name="D01"):
    return request(name, {"required": False})


def observation(req, *, name_only=False, conflict=False):
    candidate = sources(req.card, {"mapped": None, "conflict": conflict})
    if name_only:
        candidate["facts"] = []
        candidate["citations"] = candidate["citations"][:1]
        candidate["citations"][0]["excerpt"] = "BI"
    return ToolResult(
        status="ok",
        scope=ToolScope(project_codes=req.card.project_codes),
        data={"candidate_sources": [candidate]},
        evidence_refs=[
            ClauseRef(version_id=p["version_id"], region_id=p["region_id"])
            for p in candidate["citations"]
        ],
    )


def run(req, *results, decide=None):
    answers = iter(results)
    return SolutionRun(req, lambda call: next(answers), decide).run()


def test_d01_same_card_observation_changes_next_action():
    req = sample()
    proof = observation(req)
    done = run(req, proof)
    assert done.stop == "sufficient" and len(done.queries) == 1
    assert done.fit.candidates["bi"].direct_reuse
    more = run(req, observation(req, name_only=True), proof)
    assert more.stop == "sufficient" and more.queries[0] == done.queries[0]
    assert len(more.queries) == 2 and any(s in more.queries[1] for s in ("接口", "隔离"))
    assert more.fit.evidence


def test_d06_conflict_is_not_a_verified_capability():
    req = sample("D06")
    first = observation(req, conflict=True)
    second = first.model_copy(deep=True)
    second.evidence_refs.reverse()
    for key in ("facts", "citations"):
        second.data["candidate_sources"][0][key].reverse()
    out = run(req, first, second)
    assert len(out.queries) == 2 and "版本" in out.queries[-1]
    assert out.stop == "no_progress" and not out.fit.recommendations
    assert out.fit.rows[0].cells["bi"].status == "unknown"
    assert out.shared.solution.conflicts == {"bi": ["R-01"]}
    assert out.shared.solution.references


def test_unknowns_produce_requests_without_inventing_a_reply():
    req = sample()
    hit = observation(req, name_only=True)
    out = run(req, hit, hit)
    assert not out.fit.recommendations and out.fit.gaps
    assert {m.receiver for m in out.shared.messages} == {"assets", "compliance"}
    assert all(m.type == "REQUEST" and m.status == "pending" for m in out.shared.messages)


def test_miss_rewrites_once_and_denial_stops():
    req = sample()
    empty = ToolResult(status="no_result", scope=ToolScope())
    out = run(req, empty, empty)
    assert len(set(out.queries)) == 2 and out.stop == "no_progress"
    denied = run(req, ToolResult(status="forbidden", scope=ToolScope()))
    assert denied.stop == "forbidden" and len(denied.queries) == 1
    assert not denied.fit.recommendations


def test_duplicate_query_invalid_plan_and_scoped_context():
    req = sample()
    hit = observation(req, name_only=True)
    contexts = []

    def repeat(context):
        contexts.append(context)
        return {"strategy": "initial"}

    out = run(req, hit, decide=repeat)
    assert out.stop == "duplicate_query" and len(out.queries) == 1
    assert len(contexts) == 2 and contexts[-1]["tools"] == ["knowledge"]
    assert "权限隔离" in json.dumps(contexts[-1], ensure_ascii=False)
    assert "excerpt" not in str(contexts)
    for invalid in [
        {"strategy": "catalog"},
        {"strategy": "initial", "sql": "x"},
        {"strategy": "finish"},
    ]:
        assert run(req, decide=lambda ctx: invalid).stop == "invalid_action"


def test_decision_identity_is_stable_and_sensitive_to_each_input():
    execution = DurableExecution(
        uuid4(),
        1,
        {"model": "m", "solutions": "s", "compliance": "s", "clarifications": "c"},
        uuid4(),
    )
    args = dict(graph_version=GRAPH, subtask="fit", step=0, snapshot={"a": 1, "b": 2})
    key = execution.plan_id("solutions", **args)
    assert key == execution.plan_id("solutions", **(args | dict(snapshot={"b": 2, "a": 1})))
    for change in [
        dict(step=1),
        dict(subtask="other"),
        dict(graph_version="future"),
        dict(snapshot={"a": 1}),
    ]:
        assert key != execution.plan_id("solutions", **(args | change))
    assert key != execution.plan_id("compliance", **args)


def test_worker_pins_graph_and_replays_paid_decision(workbench, monkeypatch):  # noqa: F811
    owner = workbench[0]["owner"]
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.delenv("CXO_SOLUTION_AGENT", raising=False)
    old = _submit(owner, title="模拟")
    monkeypatch.setenv("CXO_SOLUTION_AGENT", "1")
    assert isinstance(execution_for(old), Simulation)
    owner.post(f"{API}/diagnoses/{old}/cancel", json={})
    task_id = _submit(owner, title="接口集成")
    monkeypatch.delenv("CXO_SOLUTION_AGENT")
    assert isinstance(execution_for(task_id), SolutionRun)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-test")
    install_price(PostgresLedger())
    calls = []
    client = httpx2.AsyncClient

    def answer(req):
        calls.append(json.loads(req.content))
        choice = "initial" if len(calls) == 1 else "alternate"
        return httpx2.Response(200, json=completed(message(json.dumps({"strategy": choice}))))

    monkeypatch.setattr(
        execution.httpx2,
        "AsyncClient",
        lambda **kw: client(transport=httpx2.MockTransport(answer), **kw),
    )
    tools = []

    def observe(session, actor, request, manifest, expert, call, **kwargs):
        tools.append((expert, call.tool, kwargs["retrieved_only"]))
        return ToolResult(status="no_result", scope=ToolScope())

    monkeypatch.setattr(execution, "execute_tool", observe)
    assert queue.run_next()
    assert len(calls) == 2 and tools == [("solutions", "knowledge", True)] * 2
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert task.progress[CONFIG_KEY]["graph_version"] == GRAPH
        assert task.progress[STATE_KEY]["solution"]["stop"] == "no_progress"
        assert task.execution_report_version_id is None
    assert owner.post(f"{API}/diagnoses/{task_id}/resume", json={}).status_code == 200
    assert queue.run_next()
    assert len(calls) == len(tools) == 2
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert (
            task.state == "incomplete"
            and task.progress[STATE_KEY]["solution"]["stop"] == "no_progress"
        )
    with PostgresLedger().connect() as conn:
        assert conn.execute(
            "select count(distinct call_id),count(*) from model_call_ledger"
        ).fetchone() == (2, 2)


def test_unverified_and_forged_evidence_never_become_support():
    req = sample()
    hit = observation(req)
    hit.evidence_refs = []
    assert run(req, hit).stop == "invalid_evidence"
    other = observation(req)
    other.data["candidate_sources"][0]["facts"][0]["citations"][0]["fact_key"] = "wrong"
    assert run(req, other).stop == "invalid_evidence"
    unverified = observation(req)
    unverified.status = "insufficient"
    out = run(req, unverified)
    assert not out.fit.recommendations and out.shared.solution.unresolved
    assert out.shared.messages


def test_context_is_bounded_without_leaking_free_text_or_dropping_permissions(monkeypatch):
    from app.modules.diagnosis import solution_agent

    req = sample()
    req.card.items[1].fit_dimension = "secret dimension"
    req.card.goal = "secret goal"
    hit = observation(req, name_only=True)
    ctx = []

    def choose(context):
        ctx.append(context)
        return {"strategy": context["available"][0]}

    run(req, hit, hit, decide=choose)
    assert all("secret" not in str(c) and c["permission_required"] for c in ctx)
    changed = hit.model_copy(deep=True)
    version_id = uuid4()
    changed.data["candidate_sources"][0]["citations"][0]["version_id"] = str(version_id)
    changed.evidence_refs[0].version_id = version_id
    run(req, changed, changed, decide=choose)
    assert ctx[1]["observation_digest"] != ctx[3]["observation_digest"]
    monkeypatch.setattr(solution_agent, "MAX_CONTEXT", 20)
    out = run(req, decide=lambda ctx: pytest.fail("truncated context dispatched"))
    assert out.stop == "context_limit" and out.shared.solution.unresolved


def test_published_capability_is_resolved_by_real_knowledge_tool(knowledge_workbench, monkeypatch):  # noqa: F811
    from test_diagnosis_intake import create, edit
    from test_knowledge_retrieval import _published, _stub_models

    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next

    _stub_models(monkeypatch)
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.setenv("CXO_SOLUTION_AGENT", "1")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    actors = knowledge_workbench[0]
    editor, owner = actors["operator"], actors["owner"]
    text = "alpha看板支持跨项目进度与延期汇总。"
    version, regions, _ = _published(editor, "summary.md", text, process_next, system_code="alpha")
    result = editor.post(
        f"{API}/admin/knowledge/versions/{version['id']}/source-statements",
        json=dict(
            topic="capability",
            fact_key="cross_project_summary",
            source_kind="capability",
            reviewed=True,
            region_id=regions[0]["id"],
            value="支持",
            quote=text,
            valid_from="2026-01-01",
        ),
    )
    assert result.status_code == 201, result.text
    run_pending()
    url, draft = create(owner, text="诊断 rd1 里程碑进度能否复用")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="项目经理复盘",
        expected_outputs=["reuse"],
        items=[dict(text="跨项目进度汇总", priority="required")],
    )
    task_id = owner.post(url + "/confirm", json=dict(revision=draft["revision"])).json()["task"][
        "id"
    ]
    result = execution_for(task_id).run()
    assert result.stop == "sufficient" and result.fit.candidates["alpha"].direct_reuse
    assert len(result.queries) == 1
    assert queue.run_next()
    assert owner.get(f"{API}/diagnoses/{task_id}").json()["state"] == "incomplete"


def test_free_text_review_and_permission_are_preserved():
    req = sample()
    req.card.items[2].text = "查看项目明细需要谁审批，必审人为谁"
    req.card.items[2].fit_dimension = "其他"
    req.card.items[3].text = "必审负责人"
    empty = ToolResult(status="no_result", scope=ToolScope())
    contexts = []

    def choose(ctx):
        contexts.append(ctx)
        return dict(strategy=ctx["available"][0])

    outcome = run(req, empty, empty, decide=choose)
    assert contexts[0]["permission_required"]
    assert "R-04" in contexts[0]["constraints"]["review"]
    assert {m.subject for m in outcome.shared.messages} == {"coverage", "isolation", "review"}


def test_ledger_refusal_prevents_tool_dispatch(workbench, monkeypatch):  # noqa: F811
    from app.modules.models.ledger import DispatchBlocked

    owner = workbench[0]["owner"]
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.setenv("CXO_SOLUTION_AGENT", "1")
    task_id = _submit(owner, title="核对接口")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-test")

    async def refuse(*args, **kwargs):
        raise DispatchBlocked("diagnosis_call_limit")

    monkeypatch.setattr(execution.DeepSeekGateway, "respond", refuse)
    monkeypatch.setattr(
        execution, "execute_tool", lambda *a, **k: pytest.fail("blocked tool dispatched")
    )
    assert queue.run_next()
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert (task.state, task.progress["reason"]) == ("paused", "call_limit")
        assert task.execution_report_version_id is None
