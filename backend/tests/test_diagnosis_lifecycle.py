import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from time import monotonic, sleep
from uuid import UUID

import pytest
from sqlalchemy import func, select
from test_data_batches import data_workspace, register  # noqa: F401
from test_diagnosis_intake import create, edit
from test_diagnosis_progress import submitted  # noqa: F401
from test_knowledge import knowledge_workbench, resource_workbench  # noqa: F401
from test_knowledge_retrieval import _published, _stub_models
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.main import app
from app.modules.assets.batch_store import set_current_batch
from app.modules.diagnosis import execution, queue, reliability
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.diagnosis.models import DiagnosisEvent, DiagnosisTask
from app.modules.diagnosis.progress import EXECUTION_ROUNDS_KEY
from app.modules.identity import admin
from app.modules.knowledge.index import run_pending
from app.modules.knowledge.queue import process_next
from app.modules.resources.models import ReportVersion


def test_diagnosis_lifecycle_is_reachable_from_the_task_api():
    paths = app.openapi()["paths"]
    assert "post" in paths[f"{API}/diagnoses/{{task_id}}/cancel"]
    assert "post" in paths[f"{API}/diagnoses/{{task_id}}/resume"]


def test_only_owner_can_cancel_and_resume_and_both_are_idempotent(submitted):  # noqa: F811
    actors, _, task = submitted
    url = f"{API}/diagnoses/{task['id']}"
    assert actors["member"].post(url + "/cancel", json={}).status_code == 404
    owner = actors["owner"]
    for _ in range(2):
        response = owner.post(url + "/cancel", json={})
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "cancelled"
    assert actors["member"].post(url + "/resume", json={}).status_code == 404
    for _ in range(2):
        response = owner.post(url + "/resume", json={})
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "queued"


def _submit(owner, *, title, priority="negotiable"):
    url, draft = create(owner, text=f"诊断 rd1 里程碑{title}")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="研发复盘",
        expected_outputs=["reuse"],
        items=[{"text": title, "priority": priority}],
    )
    response = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert response.status_code == 201, response.text
    return UUID(response.json()["task"]["id"])


def test_workers_claim_three_global_slots_and_keep_fifo(workbench, monkeypatch):  # noqa: F811
    actors, _, _ = workbench
    owner = actors["owner"]
    tasks = [_submit(owner, title=f"展示字段{index}") for index in range(4)]
    started, release, mutex = Event(), Event(), Lock()
    claimed = []

    def wait_for_release(worker):
        with mutex:
            claimed.append(worker.task_id)
            if len(claimed) == 3:
                started.set()
        if worker.task_id != tasks[-1]:
            assert release.wait(15)
        with session_scope() as session:
            task = session.get(DiagnosisTask, worker.task_id, with_for_update=True)
            if task.state == "running":
                task.state = "completed"

    monkeypatch.setattr(queue, "_perform", wait_for_release)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(queue.run_next) for _ in range(3)]
        try:
            assert started.wait(15)
            assert set(claimed) == set(tasks[:3])
            assert pool.submit(queue.run_next).result(timeout=5) is False
            assert owner.get(f"{API}/diagnoses/{tasks[3]}").json()["state"] == "queued"
            assert (
                owner.post(f"{API}/diagnoses/{tasks[0]}/cancel", json={}).json()["state"]
                == "cancelled"
            )
            assert pool.submit(queue.run_next).result(timeout=5) is True
            assert claimed[-1] == tasks[3]
        finally:
            release.set()
        assert all(future.result(timeout=15) for future in futures)
    assert not queue.run_next()


def test_worker_redelivery_resumes_checkpoint_and_publishes_once(workbench, monkeypatch):  # noqa: F811
    actors, _, _ = workbench
    owner = actors["owner"]
    task_id = _submit(owner, title="展示字段甲")
    tools = Counter()

    def observe(session, actor, request, manifest, expert, call, **kwargs):
        tools[(expert, bool(kwargs.get("target")))] += 1
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(execution, "execute_tool", observe)
    finish = queue._finish

    def interrupted(claim, result):
        # The graph has completed, but publication did not begin.
        assert result.lookup.history

    monkeypatch.setattr(queue, "_finish", interrupted)
    assert queue.run_next()
    assert owner.get(f"{API}/diagnoses/{task_id}").json()["state"] == "running"
    first_calls = dict(tools)
    assert sum(first_calls.values()) == 4
    monkeypatch.setattr(queue, "_finish", finish)
    assert queue.run_next()
    assert dict(tools) == first_calls
    assert not queue.run_next()
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert task.state == "completed"
        assert task.progress[EXECUTION_ROUNDS_KEY] == 2
        assert task.execution_report_version_id is not None
        report = session.get(ReportVersion, task.execution_report_version_id)
        assert report.evaluation_capture["answer"] == report.sections["structured_report"]
        assert report.evaluation_capture["requirement_version_id"] == str(
            task.requirement_version_id
        )
        assert report.evaluation_capture["behavior"] == "answered"
        assert len(report.evaluation_capture["diagnostics"]["experts_by_round"]) == 2
        events = list(
            session.scalars(select(DiagnosisEvent.payload).where(DiagnosisEvent.task_id == task_id))
        )
        assert sum(event["kind"] == "report" for event in events) == 1
        assert (
            sum(event["kind"] == "lookup" and event["status"] == "running" for event in events) == 1
        )


def test_worker_retries_only_failed_calls_and_caps_retries_after_resume(workbench, monkeypatch):  # noqa: F811
    actors, _, _ = workbench
    owner = actors["owner"]
    task_id = _submit(owner, title="展示字段甲")
    tools = Counter()

    def limited(session, actor, request, manifest, expert, call, **kwargs):
        tools[expert] += 1
        return ToolResult(
            status="failed" if expert == "compliance" else "ok",
            scope=ToolScope(project_codes=["rd1"]),
            retryable=expert == "compliance",
        )

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(execution, "execute_tool", limited)
    monkeypatch.setattr(reliability, "TOOL_BACKOFF", (0, 0))
    monkeypatch.setattr(reliability, "uniform", lambda *_: 0)
    assert queue.run_next()
    url = f"{API}/diagnoses/{task_id}"
    assert owner.get(url).json()["state"] == "incomplete"
    recorded = dict(tools)
    assert recorded == {"assets": 1, "compliance": 3, "solutions": 2}
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        first = session.get(ReportVersion, task.execution_report_version_id)
        assert first.diagnosis_status == "incomplete"
        project, number = first.report_id, first.version_no
    assert owner.post(url + "/resume", json={}).json()["state"] == "queued"
    assert queue.run_next() and not queue.run_next()
    assert dict(tools) == recorded
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        second = session.get(ReportVersion, task.execution_report_version_id)
        assert second.report_id == project and second.version_no == number + 1
        events = list(
            session.scalars(select(DiagnosisEvent.payload).where(DiagnosisEvent.task_id == task_id))
        )
        assert [event["attempt"] for event in events if event["kind"] == "retry"] == [2, 3]


def test_cancel_preserves_done_calls_and_resume_uses_the_fixed_batch(data_workspace, monkeypatch):  # noqa: F811
    actors, ids = data_workspace
    owner = actors["owner"]
    register("original")
    register("newer", milestone_version="ms-v2")
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "original")
    url, card = create(owner, text="诊断 rd1 里程碑能否复用")
    card = edit(
        owner,
        url,
        card,
        audience_context="研发复盘",
        expected_outputs=["preview"],
        items=[{"text": "展示字段甲", "priority": "negotiable"}],
    )
    submitted_card = owner.post(url + "/confirm", json={"revision": card["revision"]})
    assert submitted_card.status_code == 201, submitted_card.text
    task_id = UUID(submitted_card.json()["task"]["id"])
    url = f"{API}/diagnoses/{task_id}"
    started, release = Event(), Event()
    calls = Counter()
    real_execute = execution.execute_tool

    def hold_tool(session, actor, request, manifest, expert, call, **kwargs):
        assert manifest["assets"]["milestone"]["version"] == "ms-v1"
        calls[(expert, call.tool)] += 1
        if expert == "compliance" and calls[(expert, call.tool)] == 1:
            started.set()
            assert release.wait(15)
        if expert == "assets":
            return real_execute(session, actor, request, manifest, expert, call, **kwargs)
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(execution, "execute_tool", hold_tool)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(queue.run_next)
        try:
            assert started.wait(15)
            for _ in range(100):
                with session_scope() as session:
                    done = session.scalar(
                        select(func.count())
                        .select_from(DiagnosisEvent)
                        .where(
                            DiagnosisEvent.task_id == task_id,
                            DiagnosisEvent.payload["expert"].astext == "assets",
                            DiagnosisEvent.payload["tool"].astext == "assets",
                        )
                    )
                if done == 2:
                    break
                release.wait(0.05)
            assert done == 2
            assert owner.post(url + "/cancel", json={}).json()["state"] == "cancelled"
        finally:
            release.set()
        assert worker.result(timeout=15)
    assert owner.get(url).json()["state"] == "cancelled"
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "newer")
        admin.set_grant(session, None, ids["owner"], "project", "rd1", False, "contribute", "test")
    assert owner.post(url + "/resume", json={}).status_code == 404
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "project", "rd1", True, "contribute", "test")
    assert owner.post(url + "/resume", json={}).json()["state"] == "queued"
    assert queue.run_next() and not queue.run_next()
    current = owner.get(url).json()
    assert current["state"] == "completed" and current["data_batch_id"] == "original"
    assert calls[("assets", "catalog")] == 1
    assert calls[("assets", "preview")] == 1
    assert calls[("compliance", "knowledge")] == 1


def test_redis_worker_consumes_existing_queue_and_ignores_duplicate_delivery(
    workbench,  # noqa: F811
    monkeypatch,
):
    if not (broker := os.environ.get("CXO_TEST_REDIS_URL")):
        pytest.skip("requires a local Redis broker")
    monkeypatch.setenv("CELERY_BROKER_URL", broker)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    from celery.contrib.testing.worker import start_worker

    from app import worker

    actors, _, _ = workbench
    owner = actors["owner"]
    task_id = _submit(owner, title="展示字段甲")

    def available(*args, **kwargs):
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.setattr(execution, "execute_tool", available)
    received, results = Event(), []

    def consume():
        results.append(queue.run_next())
        if len(results) == 2:
            received.set()

    monkeypatch.setattr(worker, "run_next", consume)
    with start_worker(
        worker.celery_app, perform_ping_check=False, pool="solo", shutdown_timeout=15
    ):
        for _ in range(2):
            worker.celery_app.send_task("diagnosis.run_next")
        deadline = monotonic() + 10
        while monotonic() < deadline:
            if owner.get(f"{API}/diagnoses/{task_id}").json()["state"] == "completed":
                break
            sleep(0.1)
        else:
            pytest.fail("Celery did not finish the queued diagnosis")
        assert received.wait(10) and results == [True, False]
    with session_scope() as session:
        count = session.scalar(
            select(func.count())
            .select_from(DiagnosisEvent)
            .where(
                DiagnosisEvent.task_id == task_id,
                DiagnosisEvent.payload["kind"].astext == "report",
            )
        )
        assert count == 1


def test_knowledge_change_requires_owner_resume_and_reuses_unaffected_assets(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    _stub_models(monkeypatch)
    actors, _, _ = knowledge_workbench
    owner = actors["owner"]
    task_id = _submit(owner, title="展示字段甲")
    calls = Counter()

    def observe(session, actor, request, manifest, expert, call, **kwargs):
        calls[expert] += 1
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(execution, "execute_tool", observe)
    finish = queue._finish
    monkeypatch.setattr(queue, "_finish", lambda *_: None)
    assert queue.run_next()
    baseline = dict(calls)
    _published(actors["operator"], "new-system.md", "新发布的看板规则。", process_next)
    run_pending()
    monkeypatch.setattr(queue, "_finish", finish)
    assert not queue.run_next()
    url = f"{API}/diagnoses/{task_id}"
    assert owner.get(url).json()["state"] == "incomplete"
    assert dict(calls) == baseline
    assert owner.post(url + "/resume", json={}).json()["state"] == "queued"
    assert queue.run_next()
    assert calls["assets"] == baseline["assets"]
    assert calls["solutions"] > baseline["solutions"]
    assert owner.get(url).json()["state"] == "completed"


def test_clarification_releases_queue_and_adds_reply_to_resumed_query(workbench, monkeypatch):  # noqa: F811
    actors, _, _ = workbench
    owner = actors["owner"]
    task_id = _submit(owner, title="展示字段甲", priority="required")
    queries = []

    def observe(session, actor, request, manifest, expert, call, **kwargs):
        if call.tool == "knowledge":
            queries.append(call.query)
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(execution, "execute_tool", observe)
    assert queue.run_next() and not queue.run_next()
    url = f"{API}/diagnoses/{task_id}"
    awaiting = owner.get(url).json()
    assert awaiting["state"] == "awaiting_clarification"
    answer = "字段名称是研发任务负责组"
    reply = owner.post(url + "/reply", json={"id": awaiting["clarification"]["id"], "text": answer})
    assert reply.status_code == 200 and reply.json()["state"] == "queued"
    assert queue.run_next() and not queue.run_next()
    assert any(answer in query for query in queries)
    assert owner.get(url).json()["state"] == "incomplete"


def test_new_requirement_version_must_start_a_new_diagnosis(workbench):  # noqa: F811
    actors, _, _ = workbench
    owner = actors["owner"]
    task_id = _submit(owner, title="展示字段甲")
    with session_scope() as session:
        old = session.get(DiagnosisTask, task_id)
        intake_id, original = old.intake_id, old.requirement_version_id
    task_path = f"{API}/diagnoses/{task_id}"
    assert owner.post(task_path + "/cancel", json={}).json()["state"] == "cancelled"
    draft_reply = owner.post(f"{API}/diagnosis/intakes/{intake_id}/follow-up", json={})
    assert draft_reply.status_code == 200, draft_reply.text
    draft = draft_reply.json()
    url = f"{API}/diagnosis/intakes/{draft['id']}"
    draft = edit(owner, url, draft, items=[{"text": "展示字段乙", "priority": "negotiable"}])
    confirmed = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert confirmed.status_code == 201, confirmed.text
    new = confirmed.json()["task"]
    assert UUID(new["id"]) != task_id and UUID(new["requirement_version_id"]) != original
    refused = owner.post(task_path + "/resume", json={})
    assert refused.status_code == 409 and refused.json()["code"] == "requirement_version_changed"
    assert owner.get(task_path).json()["state"] == "cancelled"
