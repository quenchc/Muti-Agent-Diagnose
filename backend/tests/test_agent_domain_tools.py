from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from test_data_batches import data_workspace, register  # noqa: F401
from test_diagnosis_intake import create, edit
from test_knowledge import knowledge_workbench, resource_workbench  # noqa: F401
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.modules.assets.batch_store import (
    BatchPublication,
    publish_batch,
    read_manifest,
    set_current_batch,
)
from app.modules.assets.preview import PreviewConfig, save_preview_config
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.agent_contracts import STATE_KEY
from app.modules.diagnosis.domain_agents import assess_review, run_assets
from app.modules.diagnosis.domain_tools import AggregateCall, MappingCall, MetadataCall, coverage
from app.modules.diagnosis.execution_tools import execute_domain_tool
from app.modules.diagnosis.execution_types import DiagnosisInput, ToolResult, ToolScope
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.diagnosis.schemas import Card, Item, Period


def mapped(i, **changes):
    return (
        dict(
            source_system="RD",
            source_project_no=str(i),
            project_id="rd1",
            verification_status="verified",
            verification_ref="checked",
        )
        | changes
    )


def test_d02_d03_coverage_is_recomputable_without_sampling():
    required = [("RD", str(i), "rd1") for i in range(25)]
    records = [mapped(i) for i in range(25)]
    assert coverage(required + required, records)["percent"] == 100
    result = coverage(required, records[:23])
    assert (result["matched"], result["required"], result["percent"]) == (23, 25, 92)
    assert result["missing"] == 2
    assert result == coverage(reversed(required), reversed(records[:23]))


def test_duplicates_invalid_and_empty_are_distinct():
    req = [("RD", str(i), "rd1") for i in range(5)]
    report = coverage(
        req,
        [
            mapped(0),
            mapped(0),
            mapped(1, verification_ref=" "),
            mapped(2, verification_status="pending"),
            mapped(3, project_id="rd2"),
        ],
    )
    assert report["duplicates"] == 1 and report["invalid"] == 3
    assert report["matched"] == 0 and report["missing"] == 1
    assert coverage([], [])["percent"] is None


def request_for(*projects):
    return DiagnosisInput(
        task_id=uuid4(),
        requirement_version_id=uuid4(),
        card=Card(
            project_codes=list(projects),
            batch_id="confirmed",
            data_categories=["milestone"],
            expected_outputs=["preview", "reuse"],
            needs_delivery_rate=True,
            period=Period(kind="quarter", value="2026-Q3"),
            items=[Item(text="完整项目覆盖", priority="required")],
        ),
    )


@pytest.mark.parametrize(
    "extra",
    [
        dict(fields=["owner_ref"]),
        dict(sql="select 1"),
        dict(batch="other"),
        dict(project_code="other"),
    ],
)
def test_no_user_controlled_projection_or_scope(extra):
    with pytest.raises(ValueError):
        MetadataCall(asset="milestone", **extra)
    with pytest.raises(ValueError):
        MappingCall(asset="milestone", rule_id="arbitrary")


def test_real_registered_mapping_is_bound_to_manifest_and_permissions(data_workspace):  # noqa: F811
    _, ids = data_workspace
    req = request_for("rd1")
    with session_scope() as session:
        entry = dict(
            version="ms-v1",
            source_ref="开发样例",
            business_as_of="2026-11-30",
            complete_projects=["rd1"],
        )
        publish_batch(
            session,
            BatchPublication(
                batch_id="confirmed",
                title="测试批次",
                business_as_of="2026-11-30",
                project_codes=["rd1"],
                assets=dict(milestone=entry, source_project_mapping=entry),
            ),
        )
        owner = ids["owner"]
        manifest = read_manifest(session, owner, ["rd1"], "confirmed")

        def invoke(call, batch=manifest, expert="assets"):
            return execute_domain_tool(session, owner, req, batch, expert, call)

        meta = invoke(MetadataCall(asset="milestone"))
        assert meta.status == "ok" and "owner_ref" not in meta.scope.fields
        call = MappingCall(asset="milestone")
        result = invoke(call)
        assert result.status == "ok" and result.data["percent"] == 100
        assert len(result.evidence_refs) == 2
        assert invoke(call, expert="solutions").status == "forbidden"
        assert invoke(call, manifest | {"batch_id": "other"}).status == "forbidden"
        assert invoke(call, manifest | {"project_codes": ["rd1", "prod1"]}).status == "forbidden"
        assert invoke(MetadataCall(asset="quality_record")).status == "forbidden"
        assert invoke(AggregateCall()).status == "no_result"
        assert invoke(call, None).status == "insufficient"
        from app.modules.identity import admin
        from app.modules.identity.models import Account

        admin.create_field(
            session,
            session.get(Account, ids["operator"]),
            "rd1",
            "source_project_no",
            "源系统编码",
            "restricted",
            "test",
        )
        denied = invoke(call)
        assert denied.status == "forbidden" and not denied.data and not denied.evidence_refs


def test_d05_d09_no_aggregate_and_period_gap_are_explicit(data_workspace, monkeypatch):  # noqa: F811
    from test_governance_rules import _grant_permission, _publish_via_api

    actors, ids = data_workspace
    _grant_permission(ids["operator"], "publish_review_rules")
    _publish_via_api(
        actors["operator"],
        "review",
        {
            "rule_code": "domain-review",
            "name": "缺口转架构审核",
            "scope": {"valid_from": "2026-01-01"},
            "config": {"kind": "architecture_change_or_gap", "reason": "存在能力缺口"},
        },
        [{"name": "测试样例", "facts": {"project_codes": ["rd1"], "as_of": "2026-12-07"}}],
    )
    register("confirmed")
    owner = actors["owner"]
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "confirmed")
        save_preview_config(
            session, "milestone", PreviewConfig(columns=["milestone_no", "owner_ref"])
        )
    for key in ("CXO_SOLUTION_AGENT", "CXO_DOMAIN_AGENTS"):
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    url, draft = create(owner, text="诊断 rd1 里程碑能否复用")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="研发复盘",
        expected_outputs=["preview", "reuse"],
        needs_quality_check=True,
        needs_delivery_rate=True,
        period={"kind": "quarter", "value": "2026-Q3"},
        items=[{"text": "员工级明细权限", "priority": "required"}],
    )
    response = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert response.status_code == 201, response.text
    task_id = UUID(response.json()["task"]["id"])
    monkeypatch.delenv("CXO_DOMAIN_AGENTS")
    seen = []
    original = execution.execute_tool

    def tool(session, actor, req, manifest, expert, call, **kw):
        if call.tool == "knowledge":
            seen.append((expert, call.query))
            return ToolResult(status="no_result", scope=ToolScope(project_codes=["rd1"]))
        return original(session, actor, req, manifest, expert, call, **kw)

    monkeypatch.setattr(execution, "execute_tool", tool)
    assert queue.run_next()
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert task.state == "incomplete" and task.execution_report_version_id is None
        report = task.progress[STATE_KEY]["domain"]
        assert "architecture_reviewer" in report["manual_review"]
        assert any("明细" in gap for gap in report["gaps"])
        assert not report["risk_level"]
        assert "owner_ref" not in str(report) and "M01" not in str(report)
        assert any("aggregate" in s for s in report["gaps"])
        assert any("rd1" in s and "2026-Q3" in s for s in report["gaps"])
        assert any(e == "compliance" and "明细" in q for e, q in seen)
        assert {o["tool"] for o in report["checks"]} >= {
            "quality",
            "statistics",
            "preview",
            "catalog",
        }
        assert next(c for c in report["checks"] if c["tool"] == "preview")["row_count"] == 1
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
    assert owner.post(f"{API}/diagnoses/{task_id}/resume", json={}).status_code == 200
    assert queue.run_next()
    with session_scope() as session:
        saved = session.get(DiagnosisTask, task_id).progress[STATE_KEY]["domain"]
        preview = next(c for c in saved["checks"] if c["tool"] == "preview")
        assert preview["row_count"] == 0 and preview["status"] != "ok"


def test_d07_missing_reviewer_requires_manual_triage():
    review = SimpleNamespace(
        manual_triage_items=[],
        triggered_roles=[SimpleNamespace(role="data_owner", assignment_status="unassigned")],
    )
    assert assess_review(review) == ["data_owner"]


def test_unexecuted_required_projects_and_denial_remain_gaps():
    req = request_for(*(f"rd{i}" for i in range(10)))
    calls = execution._asset_calls(req.card, all_projects=True)
    seen = []

    def invoke(expert, call):
        seen.append(call)
        return ToolResult(status="forbidden", scope=ToolScope())

    checks, gaps = run_assets(req, calls, invoke)
    assert len(seen) <= 8
    assert any("rd9" in gap and "未执行" in gap for gap in gaps)
    assert all(check.result.status == "forbidden" for check in checks)
    assert all("percent" not in check.result.data for check in checks)


def test_registered_delivery_aggregate_requires_field_access(data_workspace):  # noqa: F811
    from app.modules.assets.delivery_models import DeliveryPublication
    from app.modules.assets.delivery_store import publish_delivery_batch
    from app.modules.identity import admin
    from app.modules.identity.models import Account

    _, ids = data_workspace
    with session_scope() as session:
        publish_delivery_batch(
            session,
            DeliveryPublication.model_validate(
                {
                    "batch_id": "agg",
                    "asset_version": "ms-v1",
                    "snapshot_date": "2026-11-30",
                    "records_by_project": {
                        "rd1": [
                            dict(
                                milestone_no="M01",
                                first_commitment_date="2026-11-20",
                                actual_completion_date="2026-11-19",
                                status="已完成",
                                history=[],
                            )
                        ]
                    },
                    "scope": {
                        "rd1": {
                            "coverage": [
                                dict(
                                    period={"start": "2026-11-01", "end": "2026-11-30"},
                                    source_as_of="2026-11-30",
                                    status="verified",
                                    source_ref="dev",
                                    verified_by="test",
                                )
                            ]
                        }
                    },
                }
            ),
        )
    register("confirmed", delivery_batch_id="agg")
    with session_scope() as session:
        req = request_for("rd1")
        manifest = read_manifest(session, ids["owner"], ["rd1"], "confirmed")

        def check():
            return execute_domain_tool(
                session, ids["owner"], req, manifest, "assets", AggregateCall()
            )

        result = check()
        assert result.status == "ok" and result.data["grain"] == "project"
        assert "rate_percent" not in result.data
        admin.create_field(
            session,
            session.get(Account, ids["operator"]),
            "rd1",
            "actual_completion_date",
            "实际完成日期",
            "restricted",
            "test",
        )
        assert check().status == "forbidden"


def test_unavailable_mapping_and_duplicate_keys_never_imply_full_scope():
    req = request_for("rd1", "prod1")
    order = []

    def invoke(expert, call):
        order.append(call.tool)
        return ToolResult(
            status="ok",
            scope=ToolScope(),
            data={"restricted": True} if call.tool == "metadata" else {},
        )

    _, gaps = run_assets(req, execution._asset_calls(req.card, all_projects=True), invoke, limit=3)
    assert order == ["catalog", "metadata", "aggregate"]
    assert any("mapping" in gap and "未执行" in gap for gap in gaps)
    assert any("preview" in gap and "prod1" in gap for gap in gaps)
    assert coverage([("RD", "1", "rd1"), ("RD", "1", "prod1")], [mapped(1)])["invalid"] == 1


def test_domain_policy_keeps_verified_clause_and_open_review(knowledge_workbench, monkeypatch):  # noqa: F811
    from test_knowledge_retrieval import _published, _stub_models

    from app.modules.diagnosis.solution_fit import fact_key, requirements
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next

    _stub_models(monkeypatch)
    actors = knowledge_workbench[0]
    editor, owner = actors["operator"], actors["owner"]
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.setenv("CXO_SOLUTION_AGENT", "1")
    monkeypatch.setenv("CXO_DOMAIN_AGENTS", "1")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    url, draft = create(owner, text="诊断 rd1 里程碑看板")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="研发复盘",
        expected_outputs=["reuse"],
        items=[
            dict(text="查看客户明细的权限依据", priority="required"),
            dict(text="必审负责人", priority="required"),
        ],
    )
    task_id = UUID(
        owner.post(url + "/confirm", json={"revision": draft["revision"]}).json()["task"]["id"]
    )
    req = execution.execution_for(task_id).solutions.request
    row = requirements(req.card)[0]
    value = "仅项目经理可查看客户明细。"
    version, regions, _ = _published(editor, "access.md", value, process_next)
    response = editor.post(
        f"{API}/admin/knowledge/versions/{version['id']}/source-statements",
        json=dict(
            topic="access",
            fact_key=fact_key(row.conditions[0].key, row.scopes[0]),
            source_kind="policy",
            region_id=regions[0]["id"],
            value=value,
            quote=value,
            valid_from="2026-01-01",
        ),
    )
    assert response.status_code == 201, response.text
    run_pending()
    assert queue.run_next()
    with session_scope() as session:
        report = session.get(DiagnosisTask, task_id).progress[STATE_KEY]["domain"]
        (policy,) = report["policies"]
        assert policy["finding"]["value"] == value
        (ref,) = policy["finding"]["evidence"]
        assert ref["version_id"] == version["id"] and ref["region_id"] == regions[0]["id"]
        assert any("R-02" in gap and "制度条件" in gap for gap in report["gaps"])
