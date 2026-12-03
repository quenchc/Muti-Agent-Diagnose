from uuid import uuid4

from fastapi.testclient import TestClient
from test_data_batches import data_workspace, register  # noqa: F401
from test_resources import API, share, upload, workbench  # noqa: F401

from app.main import app
from app.modules.operations.schema import SchemaStatus

ROOT = f"{API}/diagnosis"


def test_intake_recommendation_requires_login(monkeypatch):
    monkeypatch.setattr("app.main.schema_status", lambda: SchemaStatus("ready", "test", "test"))
    with TestClient(app) as client:
        assert client.post(f"{ROOT}/recommend", json={"text": "谁维护里程碑？"}).status_code == 401


def create(client, **values):
    response = client.post(f"{ROOT}/intakes", json=values)
    assert response.status_code == 201, response.text
    data = response.json()
    return f"{ROOT}/intakes/{data['id']}", data


def edit(client, url, draft, **changes):
    response = client.patch(url, json={"revision": draft["revision"], "changes": changes})
    assert response.status_code == 200, response.text
    return response.json()


def message(client, url, draft, text):
    response = client.post(url + "/messages", json={"revision": draft["revision"], "text": text})
    assert response.status_code == 200, response.text
    return response.json()


def test_workbench_modes_confirm_once_and_keep_qa_separate(workbench, monkeypatch):  # noqa: F811
    from app.database import session_scope
    from app.modules.diagnosis import service

    actors, ids, _ = workbench
    owner = actors["owner"]
    sessions = f"{API}/qa/sessions"
    for text, mode in (
        ("谁维护里程碑字段？", "qa"),
        ("帮我诊断研发延期看板是否可以复用", "diagnosis"),
        ("里程碑", "clarify"),
    ):
        assert owner.post(f"{ROOT}/recommend", json={"text": text}).json()["mode"] == mode

    # Existing user-turn storage is used for handoff, without sending it to a model in this test.
    monkeypatch.setattr("app.modules.qa.service.run", lambda *_: None)
    qa = owner.post(sessions, json={"project_codes": ["rd1"]}).json()
    attach = upload(
        owner, filename="brief.txt", payload="使用场景：研发复盘\n预期输出：复用方案".encode()
    )
    added = owner.post(
        f"{ROOT}/qa-sessions/{qa['id']}/attachments", json={"version_id": attach["id"]}
    )
    assert added.status_code == 201
    assert (
        owner.post(
            f"{sessions}/{qa['id']}/questions",
            json={"id": str(uuid4()), "query": "中国区研发项目需要诊断里程碑看板。"},
        ).status_code
        == 200
    )
    url, draft = create(owner, qa_session_id=qa["id"])
    assert "中国区" in draft["card"]["goal"]
    assert draft["card"]["audience_context"] == "研发复盘"
    assert draft["attachments"][0]["id"] == attach["id"]
    assert draft["task"] is None
    assert actors["member"].get(url).status_code == 404
    incomplete, empty = create(owner, text="同步质量系统")
    rejected = owner.post(incomplete + "/confirm", json={"revision": empty["revision"]})
    assert rejected.status_code == 422
    assert owner.get(incomplete).json()["task"] is None

    draft = edit(
        owner,
        url,
        draft,
        project_codes=["rd1"],
        across_projects=False,
        items=[{"text": "核对里程碑", "priority": "required", "assets": ["milestone"]}],
    )
    endpoint = url + "/confirm"
    first = owner.post(endpoint, json={"revision": draft["revision"]})
    assert first.status_code == 201, first.text
    task = first.json()["task"]
    assert task["state"] == "queued" and task["requirement_version_id"]
    repeated = owner.post(
        f"{API}/diagnoses", json={"intake_id": draft["id"], "revision": draft["revision"]}
    )
    assert repeated.status_code == 201 and repeated.json()["id"] == task["id"]
    assert owner.get(f"{API}/requirements/{task['requirement_id']}/draft").status_code == 404
    _, different = create(owner, qa_session_id=qa["id"], text="诊断质量记录用途与风险。")
    assert different["id"] != draft["id"] and different["task"] is None
    _, replayed = create(owner, qa_session_id=qa["id"], text="诊断质量记录用途与风险。")
    assert replayed["id"] == different["id"]
    with session_scope() as session:
        prompt = service.request_clarification(session, task["id"], "请补充里程碑统计口径")
    assert (
        owner.post(
            f"{sessions}/{qa['id']}/questions",
            json={"id": str(uuid4()), "query": "PM 是什么意思？"},
        ).status_code
        == 200
    )
    progress = f"{API}/diagnoses/{task['id']}"
    assert owner.get(progress).json()["clarification"]["reply"] is None
    reply = owner.post(progress + "/reply", json={"id": prompt, "text": "按已发布里程碑口径"})
    assert reply.status_code == 200, reply.text
    assert reply.json()["requirement_version_id"] == task["requirement_version_id"]
    assert reply.json()["clarification"]["reply"] == "按已发布里程碑口径"
    assert actors["member"].get(progress).status_code == 404


def test_scope_conflict_preserves_manual_selection_and_resolves_one_field(workbench):  # noqa: F811
    from app.database import session_scope
    from app.modules.identity import admin

    actors, ids, _ = workbench
    owner = actors["owner"]
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "project", "prod1", True, "contribute", "test")
    for choice in ("audience_only", "include_projects"):
        url, draft = create(owner, text="诊断研发里程碑进度看板")
        draft = edit(owner, url, draft, project_codes=["rd1"], across_projects=False)
        draft = message(owner, url, draft, "生产这边也想看进度")
        assert draft["card"]["project_codes"] == ["rd1"]
        assert draft["conflicts"][0]["quote"] == "生产这边也想看进度"
        resolved = owner.post(
            url + "/resolve",
            json={"revision": draft["revision"], "field": "project_codes", "choice": choice},
        )
        assert resolved.status_code == 200, resolved.text
        card = resolved.json()["card"]
        if choice == "audience_only":
            assert (
                card["project_codes"] == ["rd1"] and card["audiences"][0]["audience"] == "生产部门"
            )
        else:
            assert set(card["project_codes"]) == {"rd1", "prod1"} and not card["audiences"]
        assert resolved.json()["task"] is None
        blank = edit(owner, url, resolved.json(), audience_context="")
        draft = message(owner, url, blank, "使用场景：每周经营例会")
        assert draft["card"]["audience_context"] == "每周经营例会"
        assert not draft["conflicts"]


def register_project_pair(ids):
    from sqlalchemy import text

    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.identity.models import Project

    with session_scope() as session:
        admin.create_project(session, None, "rd2", "乙项目", "诊断验收")
        session.get(Project, "rd1").name = "甲项目"
        admin.set_grant(session, None, ids["owner"], "project", "rd2", True, "contribute", "test")
        session.execute(
            text("""
            INSERT INTO asset_project
                (project_id, project_type, customer_code, division_code, region, status)
            VALUES ('rd1', 'research', 'C01', 'D01', 'CN', '进行中'),
                   ('rd2', 'research', 'C01', 'D01', 'CN', '进行中')
        """)
        )


def test_audience_rows_keep_department_coverage_and_independent_edits(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner = actors["owner"]
    register_project_pair(ids)
    url, draft = create(
        owner,
        text="诊断事业部看板。事业部负责人看本部门全部项目的延期汇总，并额外查看甲项目的里程碑明细。",
    )
    summary, detail = draft["card"]["audiences"]
    assert summary["project_codes"] == ["rd1", "rd2"] and summary["grain"] == "summary"
    assert detail["project_codes"] == ["rd1"] and detail["grain"] == "record_detail"
    assert draft["card"]["project_codes"] == ["rd1", "rd2"]
    trimmed = edit(owner, url, draft, audiences=[summary])
    assert trimmed["card"]["audiences"] == [summary]

    url, draft = create(
        owner, text="项目经理看本人负责项目的里程碑明细，事业部负责人看本部门所有项目的延期数量。"
    )
    first, second = draft["card"]["audiences"]
    assert first["audience"] == "项目经理" and first["grain"] == "record_detail"
    assert "本人负责项目" in first["scope"]
    assert second["audience"] == "事业部负责人" and second["grain"] == "summary"
    assert (
        "audiences" in draft["missing"]
        and not first["project_codes"]
        and not second["project_codes"]
    )
    draft = edit(
        owner,
        url,
        draft,
        project_codes=["rd1", "rd2"],
        across_projects=True,
        audiences=[
            first | {"project_codes": ["rd1"], "priority": "required"},
            second | {"project_codes": ["rd1", "rd2"], "priority": "negotiable"},
        ],
    )
    first, second = draft["card"]["audiences"]
    changed = edit(owner, url, draft, audiences=[first, second | {"grain": "project_detail"}])
    assert changed["card"]["audiences"][0] == first
    assert changed["card"]["audiences"][1]["grain"] == "project_detail"
    assert changed["task"] is None

    _, counted = create(owner, text="诊断中国区两个研发项目的里程碑，预期输出复用方案。")
    assert counted["card"]["project_codes"] == ["rd1", "rd2"]
    assert counted["card"]["across_projects"] is True and "中国区" in counted["card"]["scope_text"]


def test_quality_uses_remain_explicit_and_version_bound(workbench):  # noqa: F811
    actors, _, _ = workbench
    owner = actors["owner"]
    _, milestone = create(owner, text="诊断里程碑数据能否复用。")
    assert "quality" not in milestone["card"]["data_categories"]

    for wording, operation in (
        ("只读展示质量状态摘要，不复制明细，不写回原记录", "read_summary"),
        ("复制质量明细", "copy_detail"),
        ("拟写回原记录", "write_back"),
    ):
        url, draft = create(owner, text="诊断接入质量系统，核对风险。")
        assert "quality" in draft["card"]["data_categories"]
        assert draft["card"]["quality"]["operations"] == []
        draft = edit(
            owner,
            url,
            draft,
            audience_context="质量组复核",
            project_codes=["rd1"],
            across_projects=False,
            items=[{"text": "核对用途", "priority": "required"}],
        )
        detail = message(owner, url, draft, wording + "。权威记录系统：未知")
        assert detail["card"]["quality"]["operations"] == [operation]
        rejected = owner.post(url + "/confirm", json={"revision": detail["revision"]})
        assert rejected.status_code == 422 and "质量数据用途" in rejected.json()["message"]
        confirmed = edit(
            owner, url, detail, quality=detail["card"]["quality"] | {"authoritative_system": "QMS"}
        )
        task = owner.post(url + "/confirm", json={"revision": confirmed["revision"]}).json()["task"]
        assert task["state"] == "queued"
        version = owner.get(
            f"{API}/requirements/{task['requirement_id']}/versions/{task['version_no']}"
        )
        assert version.json()["fields"]["quality"]["operations"] == [operation]
        assert version.json()["fields"]["quality"]["authoritative_system"] == "QMS"
        assert (
            owner.patch(
                url, json={"revision": confirmed["revision"], "changes": {"goal": "changed"}}
            ).status_code
            == 409
        )


def test_revoke_attachment_before_or_after_handoff_removes_prefill(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner, member = actors["owner"], actors["member"]
    document = upload(
        owner,
        "restricted-plan.txt",
        "使用场景：保密计划细节\n数据类别：质量状态\n权威记录系统：保密系统名称".encode(),
    )
    grant = share(
        owner, "documents", document["document_id"], document["version_no"], ids["member"]
    )
    assert grant.status_code == 201
    session = member.post(f"{API}/qa/sessions", json={}).json()["id"]
    added = member.post(
        f"{ROOT}/qa-sessions/{session}/attachments", json={"version_id": document["id"]}
    )
    assert added.status_code == 201
    url, draft = create(member, qa_session_id=session)
    assert draft["card"]["audience_context"] == "保密计划细节"
    draft = message(member, url, draft, "复制质量明细")
    draft = edit(
        member, url, draft, quality=draft["card"]["quality"] | {"unknowns": "记录频率待补"}
    )
    assert draft["card"]["quality"]["authoritative_system"] == "保密系统名称"
    revoke = owner.request(
        "DELETE",
        f"{API}/documents/{document['document_id']}/shares/{grant.json()['id']}",
        params={"reason": "测试撤权"},
    )
    assert revoke.status_code == 204, revoke.text
    latest = member.get(url).json()
    assert latest["attachments_changed"] and not latest["attachments"]
    assert latest["card"]["audience_context"] == "" and "保密计划细节" not in str(latest)
    assert latest["card"]["quality"]["authoritative_system"] == "" and "保密系统名称" not in str(
        latest
    )
    assert member.get(f"{ROOT}/qa-sessions/{session}/attachments").json() == []
    stale = member.patch(
        url, json={"revision": draft["revision"], "changes": {"quality": draft["card"]["quality"]}}
    )
    assert stale.status_code == 409 and stale.json()["code"] == "attachments_changed"
    assert member.post(url + "/confirm", json={"revision": draft["revision"]}).status_code == 409
    cleared = edit(member, url, draft)
    assert not cleared["attachments_changed"] and not cleared["attachments"]


def test_intake_pins_displayed_batch_across_default_change(data_workspace):  # noqa: F811
    from app.database import session_scope
    from app.modules.assets.batch_store import set_current_batch

    actors, _ = data_workspace
    owner = actors["owner"]
    register("nov-intake")
    register("dec-intake")
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "nov-intake")
    url, draft = create(owner, text="诊断 rd1 的里程碑样例预览。使用场景：每周复盘")
    assert draft["card"]["batch_id"] == "nov-intake"
    assert draft["batches"]["selected"]["batch_id"] == "nov-intake"
    draft = edit(owner, url, draft, items=[{"text": "查看里程碑样例", "priority": "required"}])
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "dec-intake")
    latest = owner.get(url).json()
    assert latest["batches"]["current"]["batch_id"] == "dec-intake"
    assert latest["card"]["batch_id"] == "nov-intake"
    confirmed = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert confirmed.status_code == 201, confirmed.text
    task = confirmed.json()["task"]
    assert task["data_batch_id"] == "nov-intake"
    assert all(
        row["requirement_id"] != task["requirement_id"]
        for row in owner.get(f"{API}/requirements").json()
    )
