from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import date
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from test_data_batches import data_workspace, register  # noqa: F401
from test_diagnosis_intake import create, edit
from test_diagnosis_progress import submitted  # noqa: F401
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.modules.assets.batch_store import set_current_batch
from app.modules.assets.preview import PreviewConfig, save_preview_config
from app.modules.diagnosis.execution import DiagnosisRun, execution_for
from app.modules.diagnosis.execution_tools import execute_tool
from app.modules.diagnosis.execution_types import (
    CatalogCall,
    DiagnosisInput,
    ExpertPlan,
    KnowledgeCall,
    PreviewCall,
    QualityCall,
    StatisticsCall,
    ToolResult,
    ToolScope,
)
from app.modules.diagnosis.models import DiagnosisEvent
from app.modules.diagnosis.progress import EXECUTION_ROUNDS_KEY, visible_progress
from app.modules.diagnosis.schemas import Card, Period
from app.modules.diagnosis.service import task_by_id
from app.modules.identity import admin
from app.modules.identity.errors import IdentityError
from app.modules.models.ledger import DispatchBlocked


@pytest.fixture
def request_version():
    return DiagnosisInput(
        task_id=uuid4(),
        requirement_version_id=uuid4(),
        card=Card(goal="验证项目看板", project_codes=["rd1"], data_categories=["milestone"]),
    )


def test_three_experts_fan_out_and_keep_failure_meanings(request_version):
    barrier = Barrier(3, timeout=5)
    statuses = {"solutions": "no_result", "assets": "forbidden", "compliance": "failed"}

    def run_tool(expert, call):
        barrier.wait()
        return ToolResult(status=statuses[expert], scope=ToolScope(project_codes=["rd1"]))

    run = DiagnosisRun(request_version, run_tool)
    result = run.run_round()
    assert result.requirement_version_id == request_version.requirement_version_id
    assert result.round_number == 0
    assert result.status == "insufficient"
    assert {name: item.status for name, item in result.experts.items()} == statuses
    assert all(item.gaps for item in result.experts.values())


def test_tool_and_round_limits_pause_before_dispatch(request_version):
    calls = []

    def run_tool(expert, call):
        calls.append(expert)
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    def propose(expert, request, default):
        if expert == "assets":
            return ExpertPlan(calls=[CatalogCall()] * 9)
        return default

    result = DiagnosisRun(request_version, run_tool, propose=propose).run_round()
    assert (result.status, result.pause_reason) == ("paused", "expert_tool_limit")
    assert calls.count("assets") == 8
    assert len(result.experts["assets"].tools) == 8

    run = DiagnosisRun(request_version, run_tool)
    assert [run.run_round().round_number for _ in range(5)] == list(range(5))
    sent = len(calls)
    result = run.run_round()
    assert (result.status, result.pause_reason) == ("paused", "lookup_round_limit")
    assert len(calls) == sent


def test_dispatch_block_pauses_the_round(request_version):
    def propose(expert, request, default):
        raise DispatchBlocked("diagnosis_call_limit")

    def run_tool(expert, call):
        pytest.fail("tool dispatched after the model limit was reached")

    result = DiagnosisRun(request_version, run_tool, propose=propose).run_round()
    assert (result.status, result.pause_reason) == ("paused", "diagnosis_call_limit")


def test_registry_rejects_role_scope_and_unconfirmed_statistics(request_version):
    def unexpected(*args, **kwargs):
        pytest.fail("tool operation ran after the request was refused")

    for expert, call, status in (
        ("solutions", CatalogCall(), "forbidden"),
        ("assets", PreviewCall(asset="milestone", project_code="rd2"), "forbidden"),
        ("assets", StatisticsCall(), "insufficient"),
    ):
        result = execute_tool(None, uuid4(), request_version, None, expert, call)
        assert result.status == status
        assert result.data == {} and result.evidence_refs == []

    with pytest.raises(ValueError):
        ExpertPlan.model_validate({"calls": [{"tool": "knowledge", "query": "x", "sql": "x"}]})
    with pytest.raises(ValueError):
        ExpertPlan.model_validate(
            {
                "calls": [
                    {
                        "tool": "preview",
                        "asset": "milestone",
                        "project_code": "rd1",
                        "version": "other",
                    }
                ]
            }
        )


def test_confirmed_task_uses_current_project_permissions(submitted):  # noqa: F811
    _, ids, task = submitted
    run = execution_for(task["id"])
    result = run.run_round()
    assert str(result.requirement_version_id) == task["requirement_version_id"]
    assert set(result.experts) == {"solutions", "assets", "compliance"}
    assert all(
        tool.result.scope.project_codes in ([], ["rd1"])
        for item in result.experts.values()
        for tool in item.tools
    )

    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "project", "rd1", False, "contribute", "test")
    with pytest.raises(IdentityError, match="未找到"):
        run.run_round()


def test_first_round_uses_pinned_assets_and_filters_restricted_fields(data_workspace):  # noqa: F811
    actors, _ = data_workspace
    owner = actors["owner"]
    register("confirmed")
    register("newer", milestone_version="ms-v2")
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "confirmed")
        save_preview_config(
            session, "milestone", PreviewConfig(columns=["milestone_no", "owner_ref"])
        )

    url, draft = create(owner, text="诊断 rd1 里程碑能否复用")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="研发复盘",
        expected_outputs=["preview"],
        needs_quality_check=True,
        needs_delivery_rate=True,
        period={"kind": "month", "value": "2026-11"},
        items=[{"text": "核对里程碑", "priority": "required"}],
    )
    response = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert response.status_code == 201, response.text
    task = response.json()["task"]
    assert task["data_batch_id"] == "confirmed"
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "newer")

    result = execution_for(task["id"]).run_round()
    catalog, stats, check, preview = (item.result for item in result.experts["assets"].tools)
    assert catalog.data["assets"][0]["version"] == "ms-v1"
    assert stats.status == "insufficient" and stats.scope.asset_version == "ms-v1"
    assert check.status == "ok" and check.evidence_refs[0].kind == "quality_check"
    assert preview.status == "ok" and preview.scope.fields == ["milestone_no"]
    assert preview.data["rows"][0]["values"] == {"milestone_no": "M01"}


def test_model_limit_is_recorded_in_the_confirmed_task(submitted, monkeypatch):  # noqa: F811
    actors, ids, task = submitted

    def refuse(*args):
        raise DispatchBlocked("diagnosis_call_limit")

    monkeypatch.setattr("app.modules.diagnosis.execution._model_plan", refuse)
    result = execution_for(task["id"], use_model=True).run_round()
    assert (result.status, result.pause_reason) == ("paused", "diagnosis_call_limit")
    response = actors["owner"].get(f"{API}/diagnoses/{task['id']}")
    assert response.json()["state"] == "paused"
    with session_scope() as session:
        projection = visible_progress(session, ids["owner"], task_by_id(session, task["id"]))
        assert projection["experts"] == {
            "solutions": "waiting",
            "assets": "waiting",
            "compliance": "waiting",
        }
        assert EXECUTION_ROUNDS_KEY not in projection
        events = session.scalars(select(DiagnosisEvent.payload)).all()
        assert [event["kind"] for event in events].count("expert") == 3


def test_round_claim_is_task_wide_and_survives_reopening(submitted, monkeypatch):  # noqa: F811
    _, _, task = submitted
    started, release = Event(), Event()

    def controlled_tool(*args):
        started.set()
        assert release.wait(10)
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.setattr("app.modules.diagnosis.execution.execute_tool", controlled_tool)
    first, competing = (execution_for(task["id"]) for _ in range(2))
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(first.run_round)
        try:
            assert started.wait(10)
            with pytest.raises(IdentityError) as blocked:
                competing.run_round()
            assert blocked.value.code == "diagnosis_round_running"
        finally:
            release.set()
        assert future.result().round_number == 0
    for round_number in range(1, 5):
        assert execution_for(task["id"]).run_round().round_number == round_number
    result = execution_for(task["id"]).run_round()
    assert (result.status, result.pause_reason) == ("paused", "lookup_round_limit")


def test_tool_commit_failure_only_marks_that_observation_failed(submitted, monkeypatch):  # noqa: F811
    _, _, task = submitted
    from app.modules.diagnosis import execution

    @contextmanager
    def failing_scope():
        with session_scope() as session:
            yield session
            if session.info.get("fail_commit"):
                raise OperationalError(None, None, RuntimeError("test commit failure"))

    def tool(session, actor, request, manifest, expert, call):
        session.info["fail_commit"] = expert == "assets"
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.setattr(execution, "session_scope", failing_scope)
    monkeypatch.setattr(execution, "execute_tool", tool)
    result = execution.execution_for(task["id"]).run_round()
    assert result.experts["assets"].tools[0].result.status == "failed"
    assert result.experts["assets"].tools[0].result.data == {}
    assert result.experts["solutions"].status == result.experts["compliance"].status == "ok"


def test_bound_adapters_use_confirmed_batch_and_period(request_version, monkeypatch):
    from app.modules.assets import batch_tools

    request_version.card.batch_id = "confirmed-batch"
    request_version.card.expected_outputs = ["preview"]
    request_version.card.needs_quality_check = True
    request_version.card.needs_delivery_rate = True
    request_version.card.period = Period(kind="quarter", value="2026-Q2")
    owner = uuid4()
    manifest = {"batch_id": "confirmed-batch", "assets": {"milestone": {"version": "fixed"}}}
    session = SimpleNamespace(begin_nested=nullcontext)

    def preview(db, actor, selected, asset, project):
        assert (db, actor, selected, asset, project) == (
            session,
            owner,
            manifest,
            "milestone",
            "rd1",
        )
        return {"version": "fixed", "columns": [{"code": "status"}], "rows": [{"row_ref": "1"}]}

    check_id = uuid4()

    def check(db, actor, version_id, selected, asset, data):
        assert selected is manifest and version_id == request_version.requirement_version_id
        assert data.rule_id == "unique" and data.rule_version is None
        return {
            "project_codes": ["rd1"],
            "asset_version": "fixed",
            "check_id": check_id,
            "status": "completed",
            "summary": {"rate_status": "no_applicable"},
        }

    def statistics(db, actor, selected, data):
        assert selected is manifest
        assert data.period.model_dump() == {"kind": "quarter", "year": 2026, "quarter": 2}
        return {
            "projects": {"rd1": {"coverage_state": "unverified"}},
            "milestone_version": "fixed",
            "coverage_batch_id": None,
            "snapshot_date": date(2026, 6, 30),
        }

    monkeypatch.setattr(batch_tools, "bound_preview", preview)
    monkeypatch.setattr(batch_tools, "bound_quality", check)
    monkeypatch.setattr(batch_tools, "bound_statistics", statistics)
    sample, quality, summary = [
        execute_tool(session, owner, request_version, manifest, "assets", call)
        for call in (
            PreviewCall(asset="milestone", project_code="rd1"),
            QualityCall(asset="milestone", rule_id="unique"),
            StatisticsCall(),
        )
    ]
    assert sample.status == "ok" and sample.scope.fields == ["status"]
    assert sample.evidence_refs[0].asset_version == "fixed"
    assert quality.status == "no_result" and quality.evidence_refs[0].check_id == check_id
    assert summary.status == "insufficient" and summary.evidence_refs == []
    assert summary.data["snapshot_date"] == "2026-06-30"


def test_catalog_reports_missing_requested_assets_alongside_visible_entries(
    request_version, monkeypatch
):
    from app.modules.diagnosis import execution_tools

    request_version.card.data_categories.append("research")
    monkeypatch.setattr(
        execution_tools,
        "list_asset_versions",
        lambda *args, **kwargs: [
            {"asset_code": "milestone", "label": "里程碑", "versions": ["v1"]}
        ],
    )
    monkeypatch.setattr(execution_tools, "field_scopes", lambda *_: [SimpleNamespace(active=set())])
    result = execute_tool(
        SimpleNamespace(begin_nested=nullcontext),
        uuid4(),
        request_version,
        None,
        "assets",
        CatalogCall(),
    )
    assert result.status == "insufficient"
    assert result.data["gaps"] == [{"project_code": "rd1", "asset": "research_task"}]
    assert result.evidence_refs[0].asset_version == "v1"


def test_retrieval_keeps_its_actual_scope_and_versioned_references(request_version, monkeypatch):
    from app.modules.knowledge import pipeline

    session = SimpleNamespace(begin_nested=nullcontext)
    version_id = uuid4()

    def retrieve(db, actor, data):
        assert data.project_codes == ["rd1"]
        return {
            "state": "ready",
            "project_codes": ("rd1",),
            "system_code": "rd",
            "keyword_status": "ready",
            "vector_status": "unavailable",
            "options": [],
            "context": [
                {
                    "project_code": "rd1",
                    "version_id": version_id,
                    "region_id": "r1",
                    "text": "项目权限定义",
                    "citation": {"status": "verified"},
                }
            ],
        }

    monkeypatch.setattr(pipeline, "execute", retrieve)
    result = execute_tool(
        session, uuid4(), request_version, None, "compliance", KnowledgeCall(query="项目权限")
    )
    assert result.status == "insufficient"
    assert result.scope.project_codes == ["rd1"] and result.scope.system_code == "rd"
    assert result.evidence_refs[0].version_id == version_id


def test_unrequested_asset_plan_is_replaced_before_dispatch(request_version):
    request_version.card.expected_outputs = ["preview"]
    calls = []

    def propose(expert, request, default):
        if expert == "assets":
            return ExpertPlan(calls=[PreviewCall(asset="quality_record", project_code="rd1")])
        return default

    def execute(expert, call):
        if expert == "assets":
            calls.append(call)
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    DiagnosisRun(request_version, execute, propose=propose).run_round()
    assert calls == [CatalogCall(), PreviewCall(asset="milestone", project_code="rd1")]
    denied = execute_tool(
        None,
        uuid4(),
        request_version,
        None,
        "assets",
        PreviewCall(asset="quality_record", project_code="rd1"),
    )
    assert denied.status == "forbidden" and not denied.data
