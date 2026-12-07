from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from test_knowledge import knowledge_workbench as rev_workbench  # noqa: F401
from test_knowledge import resource_workbench  # noqa: F401
from test_knowledge_retrieval import _published
from test_resources import API, PASSWORD, confirm_requirement, publish, share

from app.database import session_scope
from app.main import app
from app.modules.identity import admin
from app.modules.identity.models import Account
from app.modules.knowledge.queue import process_next
from app.modules.resources.models import ReviewOpinion

REVIEWS_API = f"{API}/reviews"


def _make_client(username: str, roles: list[str], projects: list[str]) -> tuple[UUID, TestClient]:
    with session_scope() as session:
        acc = admin.create_account(
            session, username, PASSWORD, actor=None, action="account.fixture", reason="m07-b3"
        )
        acc.must_change_password = False
        acc_id = acc.id
        for role in roles:
            admin.set_grant(session, None, acc_id, "role", role, True, None, "test")
        for proj in projects:
            admin.set_grant(session, None, acc_id, "project", proj, True, "read", "test")
    client = TestClient(app)
    resp = client.post(f"{API}/auth/login", json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return acc_id, client


def _set_catalog_owner(asset_code: str, owner_ref: str, version: str = "v1"):
    with session_scope() as session:
        session.execute(
            text(
                """
                INSERT INTO asset_catalog
                    (asset_code, dictionary_version, label, owner_ref, definition)
                VALUES (:asset, :ver, :asset, :owner, '{}'::jsonb)
                ON CONFLICT (asset_code, dictionary_version)
                DO UPDATE SET owner_ref = EXCLUDED.owner_ref
                """
            ),
            {"asset": asset_code, "ver": version, "owner": owner_ref},
        )


def _make_report(ids, owner, *, status="complete", report_id=None):
    req = confirm_requirement(owner)
    _, rep_id = publish(ids, req, [], report_id=report_id, status=status)
    versions = owner.get(f"{API}/reports/{rep_id}/versions/1").json()
    return req, rep_id, versions["id"]


def test_ac_p7_07_independent_roles_no_self_review_and_reassignment(rev_workbench):  # noqa: F811
    actors, ids, _ = rev_workbench
    owner, operator = actors["owner"], actors["operator"]
    dual_id, dual_client = _make_client("dual_only", ["data_owner", "security_reviewer"], ["rd1"])
    sec2_id, sec2_client = _make_client("sec_second", ["security_reviewer"], ["rd1"])
    # Disable default fixture reviewer so dual_only is the ONLY dual-qualified candidate initially
    with session_scope() as session:
        admin.set_grant(session, None, ids["reviewer"], "role", "data_owner", False, None, "test")
        admin.set_grant(session, None, sec2_id, "role", "security_reviewer", False, None, "hold")
    _set_catalog_owner("milestone", "dual_only")

    _, _, report_version_id = _make_report(ids, owner)
    started = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": report_version_id,
            "triggers": [
                {"role": "data_owner", "asset_code": "milestone", "project_codes": ["rd1"]},
                {"role": "security_reviewer", "project_codes": ["rd1"]},
            ],
        },
    )
    assert started.status_code == 201, started.text
    task = started.json()
    by_role = {item["role"]: item for item in task["items"]}
    # Dual-qualified person takes ONE role (data_owner); security_reviewer stays unassigned!
    assert by_role["data_owner"]["assignee_id"] == str(dual_id)
    assert by_role["security_reviewer"]["status"] == "unassigned"
    assert by_role["security_reviewer"]["assignee_id"] is None
    assert task["status"] == "pending_assignment"

    # Admin CANNOT assign security_reviewer to dual_only (same version independent role rule)
    # nor to owner (no self-review!)
    assert (
        operator.post(
            f"{REVIEWS_API}/{task['id']}/items/{by_role['security_reviewer']['id']}/reassign",
            json={"assignee_id": str(dual_id), "reason": "尝试让同一人兼两角"},
        ).status_code
        == 409
    )
    assert (
        operator.post(
            f"{REVIEWS_API}/{task['id']}/items/{by_role['security_reviewer']['id']}/reassign",
            json={"assignee_id": str(ids["owner"]), "reason": "尝试自审"},
        ).status_code
        == 409
    )

    # Dual approves data_owner; report CANNOT overall pass while security_reviewer is unassigned
    after_data = dual_client.post(
        f"{REVIEWS_API}/{task['id']}/items/{by_role['data_owner']['id']}/opinion",
        json={"action": "approve", "asset_code": "milestone", "comments": "数据项通过"},
    )
    assert after_data.status_code == 200, after_data.text
    assert after_data.json()["status"] == "pending_assignment"

    # Even after data_owner opinion, dual_only STILL cannot be assigned security_reviewer
    assert (
        operator.post(
            f"{REVIEWS_API}/{task['id']}/items/{by_role['security_reviewer']['id']}/reassign",
            json={"assignee_id": str(dual_id), "reason": "已审完数据后再兼安全角"},
        ).status_code
        == 409
    )

    # Grant security_reviewer to sec_second, reassign, and complete -> overall approved!
    with session_scope() as session:
        admin.set_grant(session, None, sec2_id, "role", "security_reviewer", True, None, "enable")
    reassigned = operator.post(
        f"{REVIEWS_API}/{task['id']}/items/{by_role['security_reviewer']['id']}/reassign",
        json={"assignee_id": str(sec2_id), "reason": "指派独立安全合规审核人"},
    )
    assert reassigned.status_code == 200, reassigned.text
    assert reassigned.json()["status"] == "in_review"

    final = sec2_client.post(
        f"{REVIEWS_API}/{task['id']}/items/{by_role['security_reviewer']['id']}/opinion",
        json={"action": "approve", "comments": "安全合规通过"},
    )
    assert final.status_code == 200, final.text
    assert final.json()["status"] == "approved"
    dual_client.close()
    sec2_client.close()


def test_ac_p7_08_merged_data_owner_todo_splitting_and_evidence_permissions(
    rev_workbench,  # noqa: F811
):
    actors, ids, _ = rev_workbench
    owner, operator = actors["owner"], actors["operator"]
    data1_id, data1 = _make_client("data_one", ["data_owner"], ["rd1", "prod1"])
    data2_id, data2 = _make_client("data_two", ["data_owner"], ["rd1"])

    # Create a restricted knowledge clause to verify merged-todo evidence respects permissions
    with session_scope() as session:
        op_acc = session.get(Account, ids["operator"])
        field = admin.create_field(
            session, op_acc, "rd1", "dq_secret", "敏感质量依据", "restricted", "m07-b3"
        )
        field_id = field.id
        admin.set_grant(session, None, ids["operator"], "field", str(field_id), True, None, "test")
        admin.set_grant(session, None, data1_id, "field", str(field_id), True, None, "test")
        admin.set_grant(session, None, ids["owner"], "project", "prod1", True, "contribute", "test")

    k_ver, k_rows, _ = _published(
        operator,
        "dq-proof.md",
        "里程碑关键字段缺失依据",
        process_next,
        project_code="rd1",
        required_fields=["dq_secret"],
    )
    clause_ev = {
        "evidence_no": "EV-DQ-1",
        "label": "dq-proof.md v1",
        "version_id": k_ver["id"],
        "region_id": k_rows[0]["id"],
        "excerpt": "里程碑关键字段缺失依据",
    }

    # Case 1: Same report version, same scope (rd1), same owner (data_one) -> ONE merged todo!
    _set_catalog_owner("project", "data_one")
    _set_catalog_owner("milestone", "data_one")
    _, _, rep1_vid = _make_report(ids, owner)
    t1 = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": rep1_vid,
            "triggers": [
                {
                    "role": "data_owner",
                    "asset_code": "project",
                    "project_codes": ["rd1"],
                    "reasons": ["项目主表核验"],
                },
                {
                    "role": "data_owner",
                    "asset_code": "milestone",
                    "project_codes": ["rd1"],
                    "reasons": ["里程碑异常核验"],
                    "evidence_refs": [clause_ev],
                },
            ],
        },
    ).json()
    assert len(t1["items"]) == 1
    merged_item = t1["items"][0]
    assert merged_item["merged"] is True
    assert (merged_item["processed_count"], merged_item["total_count"]) == (0, 2)
    # data1 sees restricted evidence before revocation
    view_before = data1.get(f"{REVIEWS_API}/{t1['id']}").json()["items"][0]
    ms_entry = next(e for e in view_before["entries"] if e["asset_code"] == "milestone")
    assert len(ms_entry["evidence_refs"]) == 1

    # Approve project, return milestone -> processed=2, traceable to asset, report NOT passed
    r_proj = data1.post(
        f"{REVIEWS_API}/{t1['id']}/items/{merged_item['id']}/opinion",
        json={"action": "approve", "asset_code": "project", "comments": "项目主数据口径无误"},
    ).json()
    assert r_proj["items"][0]["processed_count"] == 1
    assert r_proj["items"][0]["status"] == "open"

    r_ms = data1.post(
        f"{REVIEWS_API}/{t1['id']}/items/{merged_item['id']}/opinion",
        json={
            "action": "return_for_info",
            "asset_code": "milestone",
            "comments": "里程碑首次承诺日缺少补录说明",
            "missing_materials": ["首次承诺日口径说明", "异常里程碑核对表"],
        },
    ).json()
    assert r_ms["items"][0]["processed_count"] == 2
    assert r_ms["items"][0]["status"] == "returned"
    assert r_ms["status"] == "returned"
    entries_by_asset = {e["asset_code"]: e for e in r_ms["items"][0]["entries"]}
    assert entries_by_asset["project"]["status"] == "approved"
    assert entries_by_asset["milestone"]["status"] == "returned"
    assert entries_by_asset["milestone"]["opinions"][0]["missing_materials"] == [
        "首次承诺日口径说明",
        "异常里程碑核对表",
    ]

    # Revoke restricted field grant -> merged todo evidence no longer exposes revoked clause!
    with session_scope() as session:
        admin.set_grant(session, None, data1_id, "field", str(field_id), False, None, "revoke")
    view_after = data1.get(f"{REVIEWS_API}/{t1['id']}").json()["items"][0]
    ms_after = next(e for e in view_after["entries"] if e["asset_code"] == "milestone")
    assert ms_after["evidence_refs"] == []

    # Case 2: Different scopes (['rd1'] vs ['rd1', 'prod1']), same owner -> TWO todos!
    _, _, rep2_vid = _make_report(ids, owner)
    t2 = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": rep2_vid,
            "triggers": [
                {"role": "data_owner", "asset_code": "project", "project_codes": ["rd1"]},
                {
                    "role": "data_owner",
                    "asset_code": "milestone",
                    "project_codes": ["rd1", "prod1"],
                },
            ],
        },
    ).json()
    assert len(t2["items"]) == 2

    # Case 3: Same scope (['rd1']), different owners (data_one vs data_two) -> TWO todos!
    _set_catalog_owner("milestone", "data_two")
    _, _, rep3_vid = _make_report(ids, owner)
    t3 = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": rep3_vid,
            "triggers": [
                {"role": "data_owner", "asset_code": "project", "project_codes": ["rd1"]},
                {"role": "data_owner", "asset_code": "milestone", "project_codes": ["rd1"]},
            ],
        },
    ).json()
    assert len(t3["items"]) == 2
    assert {item["assignee_id"] for item in t3["items"]} == {str(data1_id), str(data2_id)}
    data1.close()
    data2.close()


def test_ac_p7_14_15_24_25_parallel_return_new_version_close_and_failed_submit(
    rev_workbench,  # noqa: F811
):
    actors, ids, _ = rev_workbench
    owner = actors["owner"]
    _, data_client = _make_client("data_ret", ["data_owner"], ["rd1"])
    _, sec_client = _make_client("sec_ret", ["security_reviewer"], ["rd1"])
    _set_catalog_owner("milestone", "data_ret")

    # ---- Order B: return -> failed V2 keeps todo open -> valid V2 closes old todo ----
    req_v1, rep_id, rep_v1_id = _make_report(ids, owner)
    t_v1 = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": rep_v1_id,
            "triggers": [
                {"role": "data_owner", "asset_code": "milestone", "project_codes": ["rd1"]},
                {"role": "security_reviewer", "project_codes": ["rd1"]},
            ],
        },
    ).json()
    by_role = {item["role"]: item for item in t_v1["items"]}

    # Data owner returns for info with missing field explanation & material list (AC-P7-24)
    ret = data_client.post(
        f"{REVIEWS_API}/{t_v1['id']}/items/{by_role['data_owner']['id']}/opinion",
        json={
            "action": "return_for_info",
            "asset_code": "milestone",
            "comments": "关键进度字段缺少口径说明",
            "missing_materials": ["effective_due_date 字段口径文档"],
        },
    ).json()
    assert ret["status"] == "returned"
    # Applicant sees return notice immediately; security_reviewer remains OPEN (AC-P7-25)
    owner_view = owner.get(f"{REVIEWS_API}/{t_v1['id']}").json()
    assert owner_view["return_notices"][0]["missing_materials"] == [
        "effective_due_date 字段口径文档"
    ]
    assert (
        next(i for i in owner_view["items"] if i["role"] == "security_reviewer")["status"] == "open"
    )

    # Failed V2 submit (stale revision -> 409) MUST NOT close V1's open security_reviewer todo!
    req_endpoint = f"{API}/requirements/{req_v1['requirement_id']}"
    assert owner.post(f"{req_endpoint}/confirm", json={"revision": 999}).status_code == 409
    still_open = sec_client.get(f"{REVIEWS_API}/{t_v1['id']}").json()
    assert (
        next(i for i in still_open["items"] if i["role"] == "security_reviewer")["status"] == "open"
    )

    # Applicant edits draft with supplemental material and confirms V2 WITHOUT waiting for sec_ret!
    draft = owner.get(f"{req_endpoint}/draft").json()
    patched = owner.patch(
        f"{req_endpoint}/draft",
        json={
            "revision": draft["revision"],
            "project_codes": ["rd1"],
            "fields": {"goal": "补齐关键进度字段口径说明"},
            "attachment_version_ids": [],
        },
    )
    assert patched.status_code == 200
    confirmed_v2 = owner.post(
        f"{req_endpoint}/confirm", json={"revision": patched.json()["revision"]}
    )
    assert confirmed_v2.status_code == 201, confirmed_v2.text
    req_v2 = confirmed_v2.json()
    assert req_v2["version_no"] == 2

    # V1 review task & remaining security_reviewer todo are CLOSED; old opinion preserved!
    closed_v1 = owner.get(f"{REVIEWS_API}/{t_v1['id']}").json()
    assert closed_v1["status"] == "closed"
    assert closed_v1["superseded_by_version_id"] == req_v2["id"]
    sec_v1_item = next(i for i in closed_v1["items"] if i["role"] == "security_reviewer")
    assert sec_v1_item["status"] == "closed"
    assert len(closed_v1["return_notices"]) == 1

    # Stale V1 page submission by security_reviewer is rejected (409) & writes NO opinion
    stale_attempt = sec_client.post(
        f"{REVIEWS_API}/{t_v1['id']}/items/{sec_v1_item['id']}/opinion",
        json={"action": "approve", "comments": "迟到意见"},
    )
    assert stale_attempt.status_code == 409
    assert "已结束审核" in stale_attempt.json()["message"]

    # New report version V2 starts fresh review with ZERO carried-over opinions (AC-P7-15)
    publish(ids, req_v2, [], report_id=rep_id, status="complete")
    rep_v2_id = owner.get(f"{API}/reports/{rep_id}/versions/2").json()["id"]
    t_v2 = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": rep_v2_id,
            "triggers": [
                {"role": "data_owner", "asset_code": "milestone", "project_codes": ["rd1"]},
                {"role": "security_reviewer", "project_codes": ["rd1"]},
            ],
        },
    ).json()
    assert all(item["opinions"] == [] for item in t_v2["items"])

    # ---- Order A: parallel reviewer opines on V2 BEFORE V3 -> saved only on V2 ----
    v2_by_role = {item["role"]: item for item in t_v2["items"]}
    assert (
        data_client.post(
            f"{REVIEWS_API}/{t_v2['id']}/items/{v2_by_role['data_owner']['id']}/opinion",
            json={
                "action": "return_for_info",
                "asset_code": "milestone",
                "comments": "再补充一项说明",
                "missing_materials": ["补充表"],
            },
        ).status_code
        == 200
    )
    assert (
        sec_client.post(
            f"{REVIEWS_API}/{t_v2['id']}/items/{v2_by_role['security_reviewer']['id']}/opinion",
            json={"action": "approve", "comments": "旧版安全项先提交意见"},
        ).status_code
        == 200
    )
    v2_after_sec = owner.get(f"{REVIEWS_API}/{t_v2['id']}").json()
    assert (
        len(next(i for i in v2_after_sec["items"] if i["role"] == "security_reviewer")["opinions"])
        == 1
    )
    data_client.close()
    sec_client.close()


def test_ac_p7_26_27_reject_terminates_review_and_incomplete_diagnosis_cannot_approve(
    rev_workbench,  # noqa: F811
):
    actors, ids, _ = rev_workbench
    owner = actors["owner"]
    _, arch_client = _make_client("arch_rej", ["architecture_reviewer"], ["rd1"])
    _, sec_client = _make_client("sec_rej", ["security_reviewer"], ["rd1"])

    _, _, rep_vid = _make_report(ids, owner)
    task = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": rep_vid,
            "triggers": [
                {"role": "architecture_reviewer", "project_codes": ["rd1"]},
                {"role": "security_reviewer", "project_codes": ["rd1"]},
            ],
        },
    ).json()
    by_role = {item["role"]: item for item in task["items"]}

    # Reject without required_conditions / evidence_basis is rejected (422)
    assert (
        sec_client.post(
            f"{REVIEWS_API}/{task['id']}/items/{by_role['security_reviewer']['id']}/opinion",
            json={"action": "reject", "comments": "不允许"},
        ).status_code
        == 422
    )

    # Full reject ends the report version review immediately
    rejected = sec_client.post(
        f"{REVIEWS_API}/{task['id']}/items/{by_role['security_reviewer']['id']}/opinion",
        json={
            "action": "reject",
            "comments": "内部制度明确禁止跨客户共享客户明细",
            "required_conditions": ["R1：展示全公司客户明细"],
            "evidence_basis": ["客户数据隔离管理制度 v2.0 第 3.1 条"],
        },
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"

    # Peer architecture reviewer submitting approve later CANNOT flip task to approved (409!)
    late_approve = arch_client.post(
        f"{REVIEWS_API}/{task['id']}/items/{by_role['architecture_reviewer']['id']}/opinion",
        json={"action": "approve", "comments": "架构可行"},
    )
    assert late_approve.status_code == 409
    assert owner.get(f"{REVIEWS_API}/{task['id']}").json()["status"] == "rejected"

    # Incomplete diagnosis CANNOT be approved (FR-07 / AC-P7-27)
    _, _, inc_rep_vid = _make_report(ids, owner, status="incomplete")
    inc_task = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": inc_rep_vid,
            "triggers": [{"role": "architecture_reviewer", "project_codes": ["rd1"]}],
        },
    ).json()
    assert (
        arch_client.post(
            f"{REVIEWS_API}/{inc_task['id']}/items/{inc_task['items'][0]['id']}/opinion",
            json={"action": "approve", "comments": "尝试通过不完整诊断"},
        ).status_code
        == 409
    )
    arch_client.close()
    sec_client.close()


def test_ac_p7_31_withdraw_shared_reader_forbidden_and_concurrent_terminal_race(
    rev_workbench,  # noqa: F811
):
    actors, ids, _ = rev_workbench
    owner, member = actors["owner"], actors["member"]
    _, arch_client = _make_client("arch_w", ["architecture_reviewer"], ["rd1"])
    _, sec_client = _make_client("sec_w", ["security_reviewer"], ["rd1"])

    # Case 1: Withdraw preserves existing opinions, closes remaining todos, forbids shared reader
    _, rep_id, rep_vid = _make_report(ids, owner)
    assert share(owner, "reports", rep_id, 1, ids["member"]).status_code == 201
    task = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": rep_vid,
            "triggers": [
                {"role": "architecture_reviewer", "project_codes": ["rd1"]},
                {"role": "security_reviewer", "project_codes": ["rd1"]},
            ],
        },
    ).json()
    by_role = {item["role"]: item for item in task["items"]}
    assert (
        arch_client.post(
            f"{REVIEWS_API}/{task['id']}/items/{by_role['architecture_reviewer']['id']}/opinion",
            json={"action": "approve", "comments": "架构先通过"},
        ).status_code
        == 200
    )

    # Shared read-only member CANNOT withdraw on applicant's behalf (404!)
    assert (
        member.post(
            f"{REVIEWS_API}/{task['id']}/withdraw", json={"reason": "共享成员代撤回"}
        ).status_code
        == 404
    )

    withdrawn = owner.post(
        f"{REVIEWS_API}/{task['id']}/withdraw", json={"reason": "跨项目看板需求取消"}
    )
    assert withdrawn.status_code == 200, withdrawn.text
    w_data = withdrawn.json()
    assert w_data["status"] == "withdrawn"
    assert w_data["withdraw_reason"] == "跨项目看板需求取消"
    w_by_role = {item["role"]: item for item in w_data["items"]}
    assert w_by_role["security_reviewer"]["status"] == "closed"
    assert len(w_by_role["architecture_reviewer"]["opinions"]) == 1

    # Case 2: Concurrent race between final approve and withdraw -> ONLY ONE succeeds!
    _, _, rep2_vid = _make_report(ids, owner)
    task2 = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": rep2_vid,
            "triggers": [{"role": "security_reviewer", "project_codes": ["rd1"]}],
        },
    ).json()
    sec_item_id = task2["items"][0]["id"]
    barrier = Barrier(2, timeout=10)

    def do_withdraw():
        with TestClient(app) as client:
            client.post(f"{API}/auth/login", json={"username": "owner", "password": PASSWORD})
            barrier.wait()
            return client.post(
                f"{REVIEWS_API}/{task2['id']}/withdraw", json={"reason": "并发撤回"}
            ).status_code

    def do_approve():
        with TestClient(app) as client:
            client.post(f"{API}/auth/login", json={"username": "sec_w", "password": PASSWORD})
            barrier.wait()
            return client.post(
                f"{REVIEWS_API}/{task2['id']}/items/{sec_item_id}/opinion",
                json={"action": "approve", "comments": "并发最后通过"},
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_withdraw)
        f2 = pool.submit(do_approve)
        codes = sorted([f1.result(timeout=15), f2.result(timeout=15)])
    assert codes == [200, 409]
    final_status = owner.get(f"{REVIEWS_API}/{task2['id']}").json()["status"]
    assert final_status in {"approved", "withdrawn"}
    with session_scope() as session:
        opinions = list(
            session.scalars(
                select(ReviewOpinion).where(ReviewOpinion.review_item_id == UUID(sec_item_id))
            )
        )
        assert len(opinions) == (1 if final_status == "approved" else 0)

    arch_client.close()
    sec_client.close()


def test_admin_without_project_access_cannot_view_or_reassign_review(rev_workbench):  # noqa: F811
    actors, ids, _ = rev_workbench
    owner = actors["owner"]
    _, admin_no_proj = _make_client("admin_no_rd1", ["admin"], [])
    sec_id, sec_client = _make_client("sec_target", ["security_reviewer"], ["rd1"])

    _, _, report_version_id = _make_report(ids, owner)
    started = owner.post(
        REVIEWS_API,
        json={
            "report_version_id": report_version_id,
            "triggers": [{"role": "security_reviewer", "project_codes": ["rd1"]}],
        },
    )
    assert started.status_code == 201, started.text
    task = started.json()
    item_id = task["items"][0]["id"]

    # Admin lacking project access cannot list, view, or reassign this project's review task
    listed = admin_no_proj.get(REVIEWS_API)
    assert listed.status_code == 200
    assert all(row["id"] != task["id"] for row in listed.json())
    assert admin_no_proj.get(f"{REVIEWS_API}/{task['id']}").status_code == 404
    assert (
        admin_no_proj.post(
            f"{REVIEWS_API}/{task['id']}/items/{item_id}/reassign",
            json={"assignee_id": str(sec_id), "reason": "越权改派尝试"},
        ).status_code
        == 404
    )

    admin_no_proj.close()
    sec_client.close()
