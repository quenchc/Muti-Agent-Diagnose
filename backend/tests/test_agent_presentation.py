import json
from uuid import UUID

import pytest
from test_agent_revisions import scenario, scripted_domains
from test_data_batches import data_workspace  # noqa: F401
from test_diagnosis_progress import server, stream, submitted  # noqa: F401
from test_m07_b3_reviews import REVIEWS_API
from test_m08_b2_pdf_export import _extract_pdf_pages, _seed_single_clause_doc
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.modules.diagnosis.presentation import comparison
from app.modules.diagnosis.revisions import RevisionBoard, RevisionRun
from app.modules.identity import admin
from app.modules.identity.models import Account
from app.modules.resources.service import publish_report


def test_single_report_preserves_gaps(workbench, monkeypatch):  # noqa: F811
    from test_diagnosis_lifecycle import _submit

    from app.modules.diagnosis import execution, queue
    from app.modules.diagnosis.execution_types import ToolResult, ToolScope
    from app.modules.diagnosis.models import DiagnosisTask
    from app.modules.resources.models import ReportVersion

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    for key in (
        "SOLUTION_AGENT",
        "DOMAIN_AGENTS",
        "AGENT_COLLABORATION",
        "AGENT_REVISIONS",
        "AGENT_REPORTS",
        "AGENT_SINGLE_REPORTS",
    ):
        monkeypatch.setenv("CXO_" + key, "1")
    monkeypatch.setattr(
        execution,
        "execute_tool",
        lambda *a, **kw: ToolResult(
            status="no_result",
            scope=ToolScope(project_codes=["rd1"]),
            data={"evaluation_trace": {}, "evaluation_inputs": []},
        ),
    )
    task_id = _submit(workbench[0]["owner"], title="展示字段", priority="required")
    monkeypatch.delenv("CXO_AGENT_SINGLE_REPORTS")
    for _ in range(12):
        if not queue.run_next():
            break
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert task.execution_report_version_id, task.progress.get("reason")
        report = session.get(ReportVersion, task.execution_report_version_id)
        assert task.state == report.diagnosis_status == "incomplete"
        assert "revision_comparison" not in report.sections
        assert report.sections["solution_fit"]["pending_checks"]
        assert report.evaluation_capture["context"] == []
        assert len(report.evaluation_capture["retrieval"]) >= 2
        assert report.sections["solution_fit"]["gaps"][0]["status"] == "unknown"


@pytest.mark.parametrize("case", ["D04", "D10"])
def test_revision_public_story(case):
    from app.modules.reports.builder import _EvidenceRegistry, revision_blocks

    _, board, _ = scenario(case, request_mapping=True)
    board.domain.checks[0]["internal_prompt"] = "PRIVATE"
    story = comparison(board)
    timeline = " ".join(story["timeline"])
    assert "方案专家请求核查项目映射" in timeline and "明细" in timeline and "聚合" in timeline
    assert "PRIVATE" not in json.dumps(story)
    assert "source_link" not in json.dumps(story)
    assert "准时交付率 90%" in str(story["plans"][1]["details"])
    registry = _EvidenceRegistry()
    first, current = revision_blocks(registry, story)
    assert "V1" in first.title and "V2" in current.title
    assert first.evidence_codes and current.evidence_codes
    assert "IT 架构审核人" in "".join(first.details)
    assert ("IT 架构审核人" in "".join(current.details)) == (case == "D10")
    if case == "D10":
        assert "23/25" in timeline and "2 个" in timeline
        assert "23/25" in "".join(current.details)
    else:
        assert "25/25" in timeline and "仍缺" not in timeline


def test_mapping_request_reuses_initial_checks():
    req, _, _ = scenario("D10")
    calls = []
    board = RevisionBoard(task_id=req.task_id, requirement_version_id=req.requirement_version_id)
    run = RevisionRun(scripted_domains(req, "D10", calls), board, {})
    run.run()
    run.request_mapping()
    run.request_mapping()
    for _ in range(10):
        run.run()
        if board.phase == "done":
            break
    assert calls.count("mapping") == 1
    assert comparison(board)["timeline"][0] == "方案专家请求核查项目映射"


@pytest.mark.parametrize("case", ["D04", "D10"])
def test_revision_web_pdf_revocation(submitted, server, case):  # noqa: F811
    from app.modules.diagnosis.models import DiagnosisTask

    actors, ids, task = submitted
    owner = actors["owner"]
    _, board, _ = scenario(case, request_mapping=True)
    story = comparison(board)
    with session_scope() as session:
        operator = session.get(Account, ids["operator"])
        field = admin.create_field(
            session, operator, "rd1", "b7_detail", "明细", "restricted", "test"
        )
        field_id = str(field.id)
        admin.set_grant(session, None, ids["owner"], "field", field_id, True, None, "test")
        for plan in story["plans"]:
            original = plan["version"] == 1
            spec = _seed_single_clause_doc(
                session,
                owner_id=operator.id,
                filename="detail.pdf" if original else "summary.pdf",
                clause_text="明细使用受限" if original else "允许项目级聚合",
                required_fields=["b7_detail"] if original else [],
            )
            plan["refs"] = [dict(version_id=str(spec["version_id"]), region_id="r1")]
        saved = session.get(DiagnosisTask, UUID(task["id"]))
        intake_id = saved.intake_id
        saved.progress = saved.progress | {"_revision_reports": True}
        report = publish_report(
            session,
            ids["owner"],
            saved.requirement_version_id,
            {"revision_comparison": story},
            [],
            diagnosis_status="incomplete" if case == "D10" else "complete",
        )
        report_id, version_id = report.report_id, report.id
        url = f"{API}/reports/{report_id}/versions/1"
        for user in ["member", "reviewer"]:
            admin.set_grant(session, None, ids[user], "field", field_id, True, None, "test")
        admin.set_grant(
            session, None, ids["reviewer"], "role", "architecture_reviewer", True, None, "test"
        )
    task_path = f"{API}/diagnoses/{task['id']}"
    assert owner.post(task_path + "/cancel", json={}).json()["state"] == "cancelled"
    assert owner.post(task_path + "/resume", json={}).json()["state"] == "queued"
    with stream(server, owner, task, after=1) as (_, received):
        snapshot = next(received)["data"]
        assert snapshot["progress"]["timeline"] == story["timeline"]
        event = next(received)
        assert event["event"] == "revision" and event["data"]["timeline"] == story["timeline"]
    with stream(server, owner, task, after=snapshot["sequence"]) as (_, received):
        assert next(received)["data"]["progress"]["timeline"] == story["timeline"]
    web = owner.get(url + "/web")
    assert web.status_code == 200, web.text
    view = web.json()
    blocks = view["chapters"][2]["blocks"][:2]
    assert [b["metadata"]["plan_version"] for b in blocks] == [1, 2]
    by_code = {e["code"]: e for e in view["evidence"]}
    proof, summary = [by_code[b["evidence_codes"][0]] for b in blocks]
    for entry, clause in [(proof, "明细使用受限"), (summary, "允许项目级聚合")]:
        source = owner.get(entry["read_url"])
        assert source.status_code == 200 and clause in source.json()["text"]
    pdf = owner.get(url + "/pdf")
    assert pdf.status_code == 200, pdf.text
    text = "".join("".join(_extract_pdf_pages(pdf.content)).split())
    for block in blocks:
        assert "".join(block["title"].split()) in text
        assert block["evidence_codes"][0] in text
    assert ("23/25" if case == "D10" else "25/25") in text
    assert owner.get(url + "/pdf").headers["x-pdf-cache"] == "hit"
    member = actors["member"]
    assert owner.post(
        f"{API}/reports/{report_id}/shares",
        json=dict(version_no=1, recipient_id=str(ids["member"])),
    ).is_success
    assert member.get(url + "/web").json()["chapters"][2]["blocks"][:2] == blocks
    # Force two independent test roles, separate from the scenario's rule evaluation.
    review = owner.post(
        REVIEWS_API,
        json=dict(
            report_version_id=str(version_id),
            triggers=[
                dict(role=r, project_codes=["rd1"])
                for r in ("architecture_reviewer", "security_reviewer")
            ],
        ),
    )
    assert review.status_code == 201, review.text
    review = review.json()
    roles = {item["role"]: item for item in review["items"]}
    assert roles["security_reviewer"]["status"] == "unassigned"
    assert review["status"] == "pending_assignment"
    assert owner.get(url + "/web").json()["review_status"] == "pending_assignment"
    item_url = f"{REVIEWS_API}/{review['id']}/items/{roles['architecture_reviewer']['id']}"
    assert roles["architecture_reviewer"]["assignee_id"] == str(ids["reviewer"])
    for client in (owner, member):
        assert client.post(
            item_url + "/opinion", json=dict(action="approve", comments="尝试审核")
        ).status_code in {403, 404, 409}
    returned = actors["reviewer"].post(
        item_url + "/opinion",
        json=dict(
            action="return_for_info", comments="请补充映射依据", missing_materials=["映射核验表"]
        ),
    )
    assert returned.is_success and returned.json()["status"] == "returned", returned.text
    returned_view = owner.get(url + "/web").json()
    assert returned_view["review_status"] == "returned"
    assert returned_view["id"] == str(version_id)
    revised_pdf = owner.get(url + "/pdf")
    assert revised_pdf.status_code == 200 and revised_pdf.headers["x-pdf-cache"] == "miss"
    assert "请补充映射依据" in "".join("".join(_extract_pdf_pages(revised_pdf.content)).split())
    from test_diagnosis_intake import ROOT, edit

    root = f"{ROOT}/intakes"
    follow = owner.post(f"{root}/{intake_id}/follow-up", json={})
    assert follow.is_success, follow.text
    draft = follow.json()
    path = f"{root}/{draft['id']}"
    updated = edit(owner, path, draft, audience_context="研发复盘，补充映射核验表")
    confirmed = owner.post(path + "/confirm", json=dict(revision=updated["revision"]))
    assert confirmed.is_success, confirmed.text
    new_task = confirmed.json()["task"]
    assert new_task["version_no"] == 2
    with session_scope() as session:
        next_report = publish_report(
            session,
            ids["owner"],
            UUID(new_task["requirement_version_id"]),
            {"summary": "映射核验表待复核"},
            [],
            report_id=report_id,
            diagnosis_status="incomplete",
        )
        assert next_report.version_no == 2
        next_id = str(next_report.id)
    resubmitted = owner.post(
        REVIEWS_API,
        json=dict(
            report_version_id=next_id,
            triggers=[dict(role="architecture_reviewer", project_codes=["rd1"])],
        ),
    )
    assert resubmitted.is_success, resubmitted.text
    item = resubmitted.json()["items"][0]
    assert item["status"] == "open" and not item["opinions"]
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "field", field_id, False, None, "test")
    with stream(server, owner, task, after=1) as (_, received):
        assert "timeline" not in next(received)["data"]["progress"]
        assert next(received)["event"] == "cursor"
    assert owner.get(proof["read_url"]).status_code == 404
    assert owner.get(url + "/web").status_code == 404
    assert owner.get(url + "/pdf").status_code == 403
    assert owner.get(pdf.headers["x-pdf-cache-url"]).status_code == 403
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "field", field_id, True, None, "test")
    assert owner.get(proof["read_url"]).status_code == 200
    assert owner.get(url + "/web").json()["id"] == str(version_id)
    assert owner.get(url + "/pdf").status_code == 200


def test_queue_publishes_once_after_cancel_and_binds_batch(data_workspace, monkeypatch):  # noqa: F811
    run_revision_scenario(data_workspace, monkeypatch)


def run_revision_scenario(workspace, monkeypatch, *, before_worker=None):
    from sqlalchemy import select
    from test_diagnosis_intake import create, edit
    from test_governance_rules import _grant_permission, _publish_via_api

    from app.modules.assets.batch_store import BatchPublication, publish_batch, set_current_batch
    from app.modules.assets.delivery_models import DeliveryPublication
    from app.modules.assets.delivery_store import publish_delivery_batch
    from app.modules.diagnosis import execution, queue
    from app.modules.diagnosis.execution_types import ToolResult, ToolScope
    from app.modules.diagnosis.models import DiagnosisTask
    from app.modules.diagnosis.progress import ClauseRef
    from app.modules.resources.models import ReportVersion, ReviewTask

    actors, ids = workspace
    owner = actors["owner"]
    _grant_permission(ids["operator"], "publish_review_rules")
    _publish_via_api(
        actors["operator"],
        "review",
        {
            "rule_code": "revision-review",
            "name": "缺口转架构审核",
            "scope": {"valid_from": "2026-01-01"},
            "config": {"kind": "architecture_change_or_gap", "reason": "存在能力缺口"},
        },
        [{"name": "测试样例", "facts": {"project_codes": ["rd1"], "as_of": "2026-12-07"}}],
    )
    with session_scope() as session:
        day = "2026-11-30"
        publish_delivery_batch(
            session,
            DeliveryPublication.model_validate(
                dict(
                    batch_id="nov",
                    asset_version="nov",
                    snapshot_date=day,
                    records_by_project={
                        "rd1": [
                            dict(
                                milestone_no="M01",
                                status="已完成",
                                first_commitment_date="2026-11-20",
                                actual_completion_date="2026-11-19",
                            )
                        ]
                    },
                    scope={
                        "rd1": dict(
                            coverage=[
                                dict(
                                    period=dict(start="2026-11-01", end=day),
                                    status="verified",
                                    source_as_of=day,
                                    source_ref="覆盖声明",
                                    verified_by="测试",
                                )
                            ]
                        )
                    },
                )
            ),
        )
        entry = dict(
            version="ms-v1", source_ref="样例", business_as_of=day, complete_projects=["rd1"]
        )
        publish_batch(
            session,
            BatchPublication(
                batch_id="confirmed",
                title="测试",
                business_as_of=day,
                project_codes=["rd1"],
                assets=dict(milestone=entry, source_project_mapping=entry),
                delivery_batch_id="nov",
            ),
        )
        set_current_batch(session, ["rd1"], "confirmed")
        doc = _seed_single_clause_doc(session, owner_id=ids["operator"], clause_text="候选系统")
    for flag in (
        "SOLUTION_AGENT",
        "DOMAIN_AGENTS",
        "AGENT_COLLABORATION",
        "AGENT_REVISIONS",
        "AGENT_REPORTS",
    ):
        monkeypatch.setenv("CXO_" + flag, "1")
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    url, draft = create(owner, text="诊断 rd1 里程碑能否复用")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="交付复盘",
        expected_outputs=["reuse"],
        needs_delivery_rate=True,
        period=dict(kind="month", value="2026-11"),
        items=[
            dict(text="完整映射与权限隔离", priority="required"),
            dict(text="员工级明细", priority="negotiable"),
        ],
    )
    response = owner.post(url + "/confirm", json=dict(revision=draft["revision"]))
    assert response.status_code == 201, response.text
    task_id = UUID(response.json()["task"]["id"])
    monkeypatch.delenv("CXO_AGENT_REPORTS")
    original = execution.execute_tool

    def invoke(session, actor, req, manifest, expert, call, **kw):
        if call.tool != "knowledge":
            return original(session, actor, req, manifest, expert, call, **kw)
        scope = ToolScope(project_codes=["rd1"])
        if expert != "solutions":
            return ToolResult(status="no_result", scope=scope)
        ref = ClauseRef(version_id=doc["version_id"], region_id="r1")
        evidence = {k: str(doc[k]) for k in ("document_id", "version_id", "filename")}
        evidence.update(
            version_no=1,
            project_code="rd1",
            system_code="pms",
            region_id="r1",
            start=0,
            end=4,
            excerpt=doc["text"],
        )
        return ToolResult(
            status="ok",
            scope=scope,
            evidence_refs=[ref],
            data=dict(candidate_sources=[dict(code="pms", citations=[evidence])]),
        )

    monkeypatch.setattr(execution, "execute_tool", invoke)
    if before_worker:
        before_worker(task_id)
    path = f"{API}/diagnoses/{task_id}"
    for _ in range(12):
        assert queue.run_next()
        with session_scope() as session:
            task = session.get(DiagnosisTask, task_id)
            if task.progress.get("_collaboration", {}).get("revising"):
                break
            assert task.state == "running", task.progress.get("reason")
    else:
        pytest.fail("未调度修订")
    assert owner.post(path + "/cancel", json={}).json()["state"] == "cancelled"
    assert owner.post(path + "/resume", json={}).json()["state"] == "queued"
    assert queue.run_next()
    assert not queue.run_next()
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        assert task.execution_report_version_id, task.progress.get("reason")
        report = session.scalars(select(ReportVersion)).one()
        assert (
            report.id == task.execution_report_version_id
            and report.diagnosis_status == "incomplete"
        )
        assert session.scalars(select(ReviewTask)).one().report_version_id == report.id
        assert "source_project_no" in report.data_batch_fields["source_project_mapping"]
        report_path = f"{API}/reports/{report.report_id}/versions/1"
    web = owner.get(report_path + "/web")
    assert web.status_code == 200, web.text
    assert "候选方案 V2" in web.text and "owner-123" not in web.text
    assert "准时交付率" in web.text and "2026-11-01" in web.text
    preview = report_path + "/data-batch/milestone/preview?project_code=rd1"
    sample = owner.get(preview)
    assert sample.status_code == 200 and "owner-123" not in sample.text
    pdf = owner.get(report_path + "/pdf")
    assert pdf.status_code == 200, pdf.text
    with session_scope() as session:
        admin.create_field(
            session,
            session.get(Account, ids["operator"]),
            "rd1",
            "source_project_no",
            "源编码",
            "restricted",
            "test",
        )
    assert owner.get(preview).status_code == 404
    assert owner.get(report_path + "/web").status_code == 404
    assert owner.get(pdf.headers["x-pdf-cache-url"]).status_code == 403
