from uuid import uuid4

import pytest
from test_diagnosis_lifecycle import _submit
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.modules.diagnosis import queue
from app.modules.diagnosis.agent_contracts import (
    CONFIG_KEY,
    STATE_KEY,
    SharedState,
    Simulation,
    action_for,
    merge,
    profile,
)
from app.modules.diagnosis.execution import DiagnosisRun, execution_for
from app.modules.diagnosis.execution_types import DiagnosisInput
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.diagnosis.schemas import Card


@pytest.fixture
def request_card():
    return DiagnosisInput(
        task_id=uuid4(),
        requirement_version_id=uuid4(),
        card=Card(
            project_codes=["rd1", "rd2"],
            batch_id="DEV01",
            data_categories=["milestone"],
            expected_outputs=["preview"],
        ),
    )


def identity(req):
    return dict(task_id=req.task_id, requirement_version_id=req.requirement_version_id)


def action(req, **overrides):
    return (
        dict(
            **identity(req),
            expert="assets",
            kind="CALL_TOOL",
            reason="核对授权样例",
            call=dict(tool="preview", asset="milestone", project_code="rd1"),
        )
        | overrides
    )


def message(req, **overrides):
    return (
        dict(
            **identity(req),
            message_id="M1",
            plan_id="BI",
            plan_version=1,
            type="REQUEST",
            sender="solutions",
            receiver="assets",
            correlation_id="Q1",
            subject="mapping",
            scope=dict(projects=["rd1"], batch="DEV01"),
            payload=dict(required_facts=["coverage"]),
        )
        | overrides
    )


@pytest.mark.parametrize(
    "bad",
    [
        dict(kind="WRITE"),
        dict(private_reasoning="x"),
        dict(task_id=uuid4()),
        dict(requirement_version_id=uuid4()),
        dict(expert="solutions"),
        dict(call=dict(tool="statistics")),
        dict(call=dict(tool="catalog", batch="other")),
        dict(call=dict(tool="preview", asset="project", project_code="rd1")),
        dict(call=dict(tool="preview", asset="milestone", project_code="rd3")),
        dict(kind="FINISH"),
        dict(evidence_refs=["E404"]),
    ],
)
def test_actions_fail_closed(request_card, bad):
    with pytest.raises(ValueError):
        action_for(request_card, "assets", action(request_card, **bad))


def test_role_and_tool_are_checked_independently(request_card):
    assert action_for(request_card, "assets", action(request_card)).call.asset == "milestone"
    with pytest.raises(ValueError):
        action_for(request_card, "solutions", action(request_card, expert="solutions"))
    with pytest.raises(ValueError):
        action_for(
            request_card,
            "assets",
            action(request_card, expert="solutions", call=dict(tool="knowledge", query="BI")),
        )


def test_merge_is_stable_idempotent_and_scoped(request_card):
    req = request_card
    initial = SharedState(**identity(req))
    a = message(req)
    b = message(req, message_id="M2", correlation_id="Q2", priority="high")
    c = message(
        req,
        message_id="M3",
        type="RESPONSE",
        sender="assets",
        receiver="solutions",
        payload=dict(summary="缺少依据"),
    )
    result = merge(req, initial, [c, b, a, a])
    assert [m.message_id for m in result.messages] == ["M2", "M1", "M3"]
    assert merge(req, result, [a]) == merge(req, initial, [a, b, c]) == result
    assert not initial.messages
    for changes in [
        dict(subject="new"),
        dict(task_id=uuid4()),
        dict(evidence_refs=["E1"]),
        dict(scope=dict(projects=["rd1"], batch="other")),
        dict(extra=True),
        dict(payload=dict(secret="x")),
    ]:
        with pytest.raises(ValueError):
            merge(req, result, [a | changes])
    other = req.model_copy(update={"task_id": uuid4()})
    with pytest.raises(ValueError):
        merge(other, result, [])
    assert (
        merge(other, SharedState(**identity(other)), [message(other)]).messages[0].task_id
        == other.task_id
    )
    for changes in [
        dict(receiver="compliance"),
        dict(plan_version=2),
        dict(scope=dict(projects=["rd2"], batch="DEV01")),
    ]:
        with pytest.raises(ValueError):
            merge(req, initial, [a, c | changes])


def test_old_snapshot_and_unsupported_versions():
    assert profile({}).mode == "legacy"
    for bad in [None, {}, dict(mode="legacy", state_version=2, graph_version="legacy-v1")]:
        with pytest.raises(ValueError):
            profile({CONFIG_KEY: bad})


def test_pinned_modes_survive_restart_and_rollback(workbench, monkeypatch):  # noqa: F811
    owner = workbench[0]["owner"]
    monkeypatch.delenv("CXO_DIAGNOSIS_MODE", raising=False)
    old = _submit(owner, title="旧任务")
    with session_scope() as session:
        task = session.get(DiagnosisTask, old)
        assert task.progress[CONFIG_KEY]["mode"] == "legacy"
        task.progress = {k: v for k, v in task.progress.items() if k != CONFIG_KEY}
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    assert isinstance(execution_for(old), DiagnosisRun)
    assert owner.post(f"{API}/diagnoses/{old}/cancel", json={}).status_code == 200
    new = _submit(owner, title="模拟调度")
    monkeypatch.delenv("CXO_DIAGNOSIS_MODE")
    assert isinstance(execution_for(new), Simulation)
    assert queue.run_next()
    url = f"{API}/diagnoses/{new}"
    view = owner.get(url).json()
    assert view["state"] == "incomplete" and CONFIG_KEY not in view
    with session_scope() as session:
        task = session.get(DiagnosisTask, new)
        before = task.progress[STATE_KEY]
        assert before["blocked"] == ["solutions", "assets", "compliance"]
        assert task.progress[CONFIG_KEY] == {
            "mode": "collaborative",
            "state_version": 1,
            "graph_version": "collaborative-mock-v1",
        }
        assert task.execution_report_version_id is None
        assert STATE_KEY not in session.get(DiagnosisTask, old).progress
    assert owner.post(url + "/resume", json={}).status_code == 200
    assert queue.run_next()
    with session_scope() as session:
        task = session.get(DiagnosisTask, new)
        assert task.progress[STATE_KEY] == before
        assert task.execution_report_version_id is None
    assert isinstance(execution_for(_submit(owner, title="回退后")), DiagnosisRun)


def test_confirmation_is_server_controlled_and_idempotent(workbench, monkeypatch):  # noqa: F811
    from test_diagnosis_intake import create, edit

    owner = workbench[0]["owner"]
    url, draft = create(owner, text="诊断 rd1 里程碑")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="研发复盘",
        expected_outputs=["reuse"],
        items=[{"text": "展示字段甲", "priority": "negotiable"}],
    )
    body = {"revision": draft["revision"]}
    url += "/confirm"
    assert owner.post(url, json=body | {"mode": "collaborative"}).status_code == 422
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "invalid")
    assert owner.post(url, json=body).status_code == 503
    with session_scope() as session:
        assert session.query(DiagnosisTask).count() == 0
    monkeypatch.delenv("CXO_DIAGNOSIS_MODE")
    first = owner.post(url, json=body)
    assert first.status_code == 201
    task_id = first.json()["task"]["id"]
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    assert owner.post(url, json=body).json()["task"]["id"] == task_id
    assert isinstance(execution_for(task_id), DiagnosisRun)


def test_evidence_requires_bound_readable_tool_result(request_card):
    from app.modules.diagnosis.agent_contracts import Evidence
    from app.modules.diagnosis.execution_types import ToolResult, ToolScope
    from app.modules.diagnosis.progress import ClauseRef

    req = request_card
    clause = ClauseRef(version_id=uuid4(), region_id="r1")
    result = ToolResult(
        status="ok",
        scope=ToolScope(project_codes=["rd1"]),
        evidence_refs=[clause, ClauseRef(version_id=uuid4(), region_id="r2")],
    )
    record = Evidence(**identity(req), result=result, reference=clause)
    initial = SharedState(**identity(req))
    finding = message(req, type="FINDING", payload=dict(summary="支持汇总"), evidence_refs=["E1"])
    published = action(req, expert="solutions", kind="PUBLISH_FINDING", call=None, message=finding)
    assert action_for(req, "solutions", published, {"E1": record}).message.subject == "mapping"
    assert merge(req, initial, [finding], {"E1": record}).messages[0].evidence_refs == ["E1"]
    for invalid in [
        record.model_copy(update={"task_id": uuid4()}),
        record.model_copy(update={"requirement_version_id": uuid4()}),
        record.model_copy(update={"reference": ClauseRef(version_id=uuid4(), region_id="r1")}),
        record.model_copy(update={"result": result.model_copy(update={"status": "forbidden"})}),
        record.model_copy(
            update={"result": result.model_copy(update={"scope": ToolScope(project_codes=["rd2"])})}
        ),
    ]:
        with pytest.raises(ValueError):
            merge(req, initial, [finding], {"E1": invalid})
    with pytest.raises(ValueError):
        merge(req, initial, [finding | dict(evidence_refs=[])])
    with pytest.raises(ValueError):
        action_for(
            req,
            "solutions",
            published | dict(message=finding | dict(task_id=uuid4())),
            {"E1": record},
        )


def test_response_cannot_overtake_request(request_card):
    req = request_card
    response = message(
        req,
        message_id="M2",
        type="RESPONSE",
        sender="assets",
        receiver="solutions",
        priority="high",
        payload=dict(summary="资料不足"),
    )
    initial = SharedState(**identity(req))
    with pytest.raises(ValueError):
        merge(req, initial, [response])
    result = merge(req, initial, [response, message(req, priority="low")])
    assert [m.type for m in result.messages] == ["REQUEST", "RESPONSE"]


def test_snapshot_version_and_mode_cannot_be_forged(request_card):
    config = dict(mode="legacy", graph_version="legacy-v1", state_version=1)
    for invalid in [
        dict(mode="collaborative"),
        dict(state_version=True),
        dict(state_version=1.0),
        dict(graph_version="unsupported"),
    ]:
        with pytest.raises(ValueError):
            profile({CONFIG_KEY: config | invalid})
    for saved in [{STATE_KEY: {}}, {CONFIG_KEY: config, STATE_KEY: {}}]:
        with pytest.raises(ValueError):
            profile(saved)
    with pytest.raises(ValueError):
        SharedState(**identity(request_card), state_version=False)


def test_unversioned_running_task_reuses_checkpoints_after_mode_change(workbench, monkeypatch):  # noqa: F811
    from app.modules.diagnosis import execution
    from app.modules.diagnosis.execution_types import ToolResult, ToolScope

    monkeypatch.delenv("CXO_DIAGNOSIS_MODE", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    task_id = _submit(workbench[0]["owner"], title="展示字段甲")
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        task.progress = {k: v for k, v in task.progress.items() if k != CONFIG_KEY}

    calls = []

    def observe(session, actor, request, manifest, expert, call, **kwargs):
        calls.append((expert, call.tool))
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.setattr(execution, "execute_tool", observe)
    with monkeypatch.context() as interrupted:
        interrupted.setattr(queue, "_finish", lambda *args: None)
        assert queue.run_next()
    assert len(calls) == 4
    with session_scope() as session:
        assert session.get(DiagnosisTask, task_id).state == "running"
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    assert queue.run_next()
    assert len(calls) == 4
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert task.state == "completed" and task.execution_report_version_id
        assert STATE_KEY not in task.progress and CONFIG_KEY not in task.progress
