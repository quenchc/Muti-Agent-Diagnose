from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select, text
from test_diagnosis_intake import ROOT, create, edit, register_project_pair
from test_resources import API, workbench  # noqa: F401

from app.database import get_engine, session_scope


def row(scope, grain, text, *, priority="negotiable"):
    return {
        "id": str(uuid4()),
        "audience": "事业部负责人",
        "project_codes": scope,
        "scope": text,
        "grain": grain,
        "priority": priority,
    }


@pytest.fixture
def reported(workbench):  # noqa: F811
    from app.modules.diagnosis.models import DiagnosisTask
    from app.modules.identity import admin
    from app.modules.resources.reviews import create_review
    from app.modules.resources.service import publish_report

    actors, ids, _ = workbench
    register_project_pair(ids)
    with session_scope() as session:
        admin.set_grant(session, None, ids["reviewer"], "project", "rd2", True, "read", "review")
    owner = actors["owner"]
    summary = row(["rd1", "rd2"], "summary", "部门项目延期汇总")
    detail = row(["rd1"], "record_detail", "甲项目里程碑明细")
    url, draft = create(owner, text="诊断两个研发项目里程碑，核对风险。")
    draft = edit(
        owner,
        url,
        draft,
        project_codes=["rd1", "rd2"],
        across_projects=True,
        audience_context="事业部负责人核对交付",
        audiences=[summary, detail],
        items=[{"text": "乙项目周报", "priority": "required"}],
    )
    submitted = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert submitted.status_code == 201, submitted.text
    task = submitted.json()["task"]
    with session_scope() as session:
        version_id = session.get(DiagnosisTask, UUID(task["id"])).requirement_version_id
        report = publish_report(
            session,
            ids["owner"],
            version_id,
            {
                "summary": "汇总有依据，甲项目明细缺少授权依据",
                "audience_findings": [
                    {"row_id": summary["id"], "status": "authorization_verified"},
                    {
                        "row_id": detail["id"],
                        "status": "authorization_missing",
                        "summary_row_id": summary["id"],
                    },
                ],
            },
            [],
            diagnosis_status="complete",
        )
        report_path = f"{API}/reports/{report.report_id}/versions/{report.version_no}"
        review = create_review(session, ids["owner"], report.id, {"data_owner": []})["data_owner"]
    return actors, url, task, report_path, summary, detail, f"{API}/reviews/{review}/materials"


def count_tasks():
    from app.modules.diagnosis.models import DiagnosisTask

    with session_scope() as session:
        return session.scalar(select(func.count()).select_from(DiagnosisTask))


def preview(owner, report_path, detail):
    action = f"{report_path}/audiences/{detail['id']}/draft-preview"
    response = owner.post(action)
    assert response.status_code == 200, response.text
    return action, response.json()


def apply(owner, action, plan):
    draft = plan["draft"]
    response = owner.post(
        action + "/apply", json={"intake_id": draft["id"], "revision": draft["revision"]}
    )
    assert response.status_code == 200, response.text
    return response.json()


def follow_up(owner, intake_url):
    result = owner.post(intake_url + "/follow-up")
    assert result.status_code == 200, result.text
    draft = result.json()
    return f"{ROOT}/intakes/{draft['id']}", draft


def test_report_detail_preview_keeps_summary_and_submits_new_version(reported):
    actors, _, old_task, report_path, summary, detail, review_path = reported
    owner = actors["owner"]
    original_report = owner.get(report_path).json()
    original_review = actors["reviewer"].get(review_path)
    assert original_review.status_code == 200
    actions = owner.get(report_path + "/audiences").json()
    assert [entry["row"]["id"] for entry in actions["rows"] if entry["can_redraft"]] == [
        detail["id"]
    ]
    action, plan = preview(owner, report_path, detail)
    assert actors["member"].post(action).status_code == 404
    assert plan["status"] == "proposed" and plan["report_requirement_version"] == 1
    assert plan["removed"]["id"] == detail["id"]
    assert plan["retained_summary"]["project_codes"] == summary["project_codes"]
    assert len(plan["draft"]["card"]["audiences"]) == 2 and count_tasks() == 1
    adjusted = apply(owner, action, plan)
    assert adjusted["status"] == "applied" and count_tasks() == 1
    assert [entry["id"] for entry in adjusted["draft"]["card"]["audiences"]] == [summary["id"]]
    draft = adjusted["draft"]
    result = owner.post(
        f"{ROOT}/intakes/{draft['id']}/confirm", json={"revision": draft["revision"]}
    )
    assert result.status_code == 201, result.text
    new = result.json()["task"]
    assert new["requirement_id"] == old_task["requirement_id"] and new["version_no"] == 2
    assert new["id"] != old_task["id"] and count_tasks() == 2
    assert owner.get(report_path).json() == original_report
    assert actors["reviewer"].get(review_path).json() == original_review.json()
    with session_scope() as session:
        assert session.scalar(text("SELECT count(*) FROM model_call_ledger")) == 0


def test_existing_draft_and_stale_revision_never_overwrite_manual_changes(reported):
    actors, intake_url, _, report_path, summary, detail, _ = reported
    owner = actors["owner"]
    url, current = follow_up(owner, intake_url)
    action, plan = preview(owner, report_path, detail)
    assert plan["draft"]["id"] == current["id"]
    updated = edit(owner, url, current, items=[{"text": "乙项目双周报", "priority": "required"}])
    stale = apply(owner, action, plan)
    assert stale["status"] == "refreshed"
    assert stale["draft"]["revision"] == updated["revision"]
    assert stale["draft"]["card"]["items"][0]["text"] == "乙项目双周报"
    assert len(stale["draft"]["card"]["audiences"]) == 2
    adjusted = apply(owner, action, stale)
    assert adjusted["status"] == "applied"
    assert adjusted["draft"]["card"]["items"][0]["text"] == "乙项目双周报"
    assert adjusted["draft"]["card"]["audiences"][0]["id"] == summary["id"]
    assert count_tasks() == 1


@pytest.mark.parametrize("changed", ["none", "priority", "summary", "split"])
def test_old_report_checks_latest_version_and_can_open_manual_only(reported, changed):
    actors, intake_url, _, report_path, _, detail, _ = reported
    owner = actors["owner"]
    url, draft = follow_up(owner, intake_url)
    audiences = draft["card"]["audiences"]
    if changed == "priority":
        audiences[1]["priority"] = "required"
    if changed == "summary":
        audiences[0]["project_codes"] = ["rd2"]
    if changed == "split":
        audiences[1:] = [
            row(["rd1"], "record_detail", "甲项目周度条目"),
            row(["rd1"], "record_detail", "甲项目月度条目"),
        ]
    v2 = edit(
        owner,
        url,
        draft,
        audiences=audiences,
        items=[{"text": "乙项目新增周报", "priority": "required"}],
    )
    confirmed = owner.post(url + "/confirm", json={"revision": v2["revision"]})
    assert confirmed.status_code == 201, confirmed.text
    action, plan = preview(owner, report_path, detail)
    assert plan["report_requirement_version"] == 1 and plan["latest_requirement_version"] == 2
    assert plan["draft"]["card"]["items"][0]["text"] == "乙项目新增周报"
    assert plan["status"] == ("proposed" if changed == "none" else "conflict")
    if changed != "none":
        assert plan["reasons"] and apply(owner, action, plan)["status"] == "conflict"
    assert len(plan["draft"]["card"]["audiences"]) == len(audiences)
    assert count_tasks() == 2


@pytest.mark.parametrize("field", ["priority", "scope"])
def test_related_manual_edit_blocks_proposed_removal(reported, field):
    actors, intake_url, _, report_path, _, detail, _ = reported
    owner = actors["owner"]
    url, draft = follow_up(owner, intake_url)
    action, plan = preview(owner, report_path, detail)
    summary, detail_row = draft["card"]["audiences"]
    if field == "priority":
        detail_row["priority"] = "required"
    else:
        summary["project_codes"] = ["rd2"]
    updated = edit(owner, url, draft, audiences=[summary, detail_row])
    blocked = apply(owner, action, plan)
    assert blocked["status"] == "conflict"
    assert ("优先级" if field == "priority" else "项目范围") in blocked["reasons"][0]
    assert blocked["removed"] is None
    assert blocked["draft"]["revision"] == updated["revision"]
    assert blocked["draft"]["card"]["audiences"] == updated["card"]["audiences"]
    assert count_tasks() == 1


def test_atomic_apply_loses_to_save_between_read_and_update(reported):
    from app.modules.diagnosis import service
    from app.modules.diagnosis.models import Intake
    from app.modules.diagnosis.schemas import Change

    actors, _, _, report_path, summary, detail, _ = reported
    owner = actors["owner"]
    action, plan = preview(owner, report_path, detail)
    draft_id = UUID(plan["draft"]["id"])
    engine = get_engine()
    injected = False

    def save_first(_connection, _cursor, statement, _params, _context, _executemany):
        nonlocal injected
        if injected or not (
            statement.startswith("UPDATE diagnosis_intake") and "RETURNING" in statement
        ):
            return
        injected = True
        with session_scope(engine) as other:
            actor = other.get(Intake, draft_id).owner_id
            service.edit(
                other,
                actor,
                draft_id,
                Change(
                    revision=plan["draft"]["revision"],
                    changes={
                        "items": [{"text": "乙项目双周报", "priority": "required"}],
                    },
                ),
            )

    event.listen(engine, "before_cursor_execute", save_first)
    try:
        first = apply(owner, action, plan)
    finally:
        event.remove(engine, "before_cursor_execute", save_first)
    assert injected and first["status"] == "refreshed"
    assert first["draft"]["card"]["items"][0]["text"] == "乙项目双周报"
    assert len(first["draft"]["card"]["audiences"]) == 2
    second = apply(owner, action, first)
    assert second["status"] == "applied"
    assert second["draft"]["card"]["items"] == first["draft"]["card"]["items"]
    assert [row["id"] for row in second["draft"]["card"]["audiences"]] == [summary["id"]]


def test_follow_up_reads_and_edits_recheck_base_project_access(reported):
    from app.modules.diagnosis.models import Intake
    from app.modules.identity import admin

    actors, _, _, report_path, _, detail, _ = reported
    owner = actors["owner"]
    action, plan = preview(owner, report_path, detail)
    draft = plan["draft"]
    url = f"{ROOT}/intakes/{draft['id']}"
    with session_scope() as session:
        actor = session.get(Intake, UUID(draft["id"])).owner_id
        admin.set_grant(session, None, actor, "project", "rd2", False, "contribute", "test revoke")
    assert owner.get(url).status_code == 404
    assert all(row["id"] != draft["id"] for row in owner.get(f"{ROOT}/intakes").json())
    assert (
        owner.patch(
            url, json={"revision": draft["revision"], "changes": {"goal": "新目标"}}
        ).status_code
        == 404
    )
    assert owner.post(action).status_code == 404


def test_submitted_follow_up_uses_its_own_frozen_scope(reported):
    from app.modules.diagnosis.models import Intake
    from app.modules.identity import admin

    actors, start, _, report_path, _, _, _ = reported
    owner = actors["owner"]
    url, draft = follow_up(owner, start)
    draft = edit(owner, url, draft, project_codes=["rd1"], across_projects=False, audiences=[])
    confirmed = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert confirmed.status_code == 201, confirmed.text
    with session_scope() as session:
        actor = session.get(Intake, UUID(draft["id"])).owner_id
        admin.set_grant(session, None, actor, "project", "rd2", False, "contribute", "test revoke")
    assert owner.get(report_path).status_code == 404
    assert owner.get(url).json()["task"]["version_no"] == 2
    task_id = confirmed.json()["task"]["id"]
    assert owner.get(f"{API}/diagnoses/{task_id}").status_code == 200


@pytest.mark.parametrize("malformed", [False, True])
def test_report_reuses_compatible_legacy_draft_without_implicit_edits(workbench, malformed):  # noqa: F811
    from app.modules.resources.service import publish_report

    actors, ids, _ = workbench
    register_project_pair(ids)
    owner = actors["owner"]
    summary = row(["rd1", "rd2"], "summary", "部门项目延期汇总")
    detail = row(["rd1"], "record_detail", "甲项目里程碑明细")
    body = {
        "project_codes": ["rd1", "rd2"],
        "fields": {
            "goal": "旧版里程碑需求",
            "audience_context": "交付团队复核",
            "across_projects": True,
            "data_categories": ["milestone"],
            "expected_outputs": ["risks"],
            "audiences": [summary, detail],
            "items": [{"text": "乙项目周报", "priority": "required"}],
            "older_workflow": {"note": "周报"},
        },
    }
    created = owner.post(f"{API}/requirements", json=body)
    assert created.status_code == 201, created.text
    existing = created.json()
    req = f"{API}/requirements/{existing['requirement_id']}"
    original = owner.post(req + "/confirm", json={"revision": existing["revision"]}).json()
    with session_scope() as session:
        report = publish_report(
            session,
            ids["owner"],
            UUID(original["id"]),
            {
                "audience_findings": [
                    {"row_id": summary["id"], "status": "authorization_verified"},
                    {
                        "row_id": detail["id"],
                        "status": "authorization_missing",
                        "summary_row_id": summary["id"],
                    },
                ]
            },
            [],
            diagnosis_status="complete",
        )
        report_path = f"{API}/reports/{report.report_id}/versions/{report.version_no}"
    legacy = owner.get(req + "/draft").json()
    changes = body["fields"] | {
        "goal": {"legacy_title": "字段格式不同"} if malformed else "旧版里程碑需求",
        "items": [{"text": "乙项目双周报", "priority": "required"}],
        "older_workflow": {"note": "双周报"},
    }
    edited = owner.patch(
        req + "/draft", json=body | {"fields": changes, "revision": legacy["revision"]}
    )
    assert edited.status_code == 200, edited.text
    if malformed:
        action = f"{report_path}/audiences/{detail['id']}/draft-preview"
        response = owner.post(action)
        assert (
            response.status_code == 409 and response.json()["code"] == "legacy_draft_incompatible"
        )
        assert owner.get(req + "/draft").json()["fields"]["goal"] == changes["goal"]
        return
    action, plan = preview(owner, report_path, detail)
    intake = plan["draft"]
    assert intake["id"] == existing["requirement_id"]
    assert intake["revision"] == edited.json()["revision"]
    assert intake["card"]["items"][0]["text"] == "乙项目双周报"
    assert (
        owner.patch(req + "/draft", json=body | {"revision": intake["revision"]}).status_code == 404
    )
    result = apply(owner, action, plan)["draft"]
    result = edit(owner, f"{ROOT}/intakes/{result['id']}", result, goal="复核新版里程碑")
    submitted = owner.post(
        f"{ROOT}/intakes/{result['id']}/confirm", json={"revision": result["revision"]}
    )
    assert submitted.status_code == 201, submitted.text
    v2 = owner.get(req + "/versions/2").json()
    assert v2["fields"]["items"][0]["text"] == "乙项目双周报"
    assert v2["fields"]["older_workflow"] == {"note": "双周报"}
