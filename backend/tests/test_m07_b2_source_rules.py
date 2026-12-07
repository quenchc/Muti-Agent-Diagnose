from sqlalchemy import text
from test_diagnosis_intake import create, edit
from test_knowledge import knowledge_workbench as source_workbench  # noqa: F401
from test_knowledge import resource_workbench  # noqa: F401
from test_knowledge_retrieval import _published
from test_resources import API

from app.database import session_scope
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.identity import admin
from app.modules.identity.models import Account
from app.modules.knowledge.queue import process_next

SOURCE_RULES = f"{API}/admin/knowledge/source-rules"


def _add_statement(editor, project, filename, topic, fact_key, kind, value, **extra):
    required_fields = extra.pop("required_fields", None)
    upload_kwargs = {"project_code": project}
    if required_fields is not None:
        upload_kwargs["required_fields"] = required_fields
    version, rows, _ = _published(
        editor,
        filename,
        value,
        process_next,
        **upload_kwargs,
    )
    resp = editor.post(
        f"{API}/admin/knowledge/versions/{version['id']}/source-statements",
        json={
            "region_id": rows[0]["id"],
            "topic": topic,
            "fact_key": fact_key,
            "source_kind": kind,
            "value": value,
            "quote": value,
            "valid_from": "2026-01-01",
            **extra,
        },
    )
    assert resp.status_code == 201, resp.text
    return version, resp.json()


def _create_asset_project(code: str, name: str, project_type: str, region: str, account_ids):
    with session_scope() as session:
        admin.create_project(session, None, code, name, "m07-b2")
        session.execute(
            text(
                """
                INSERT INTO asset_project
                    (project_id, project_type, customer_code, division_code, region, status)
                VALUES (:code, :ptype, 'C01', 'DIV1', :region, '进行中')
                """
            ),
            {"code": code, "ptype": project_type, "region": region},
        )
        for acc_id, access in account_ids:
            admin.set_grant(session, None, acc_id, "project", code, True, access, "m07-b2")


def test_ac_p7_02_single_source_unverified_claim_guardrails_and_revocation(
    source_workbench,  # noqa: F811
    monkeypatch,
):
    actors, ids, _ = source_workbench
    owner, editor = actors["owner"], actors["operator"]

    # Register a restricted field on rd1 so we can grant and later revoke read access cleanly
    with session_scope() as session:
        op_account = session.get(Account, ids["operator"])
        field = admin.create_field(
            session, op_account, "rd1", "delivery_cadence", "交付频率说明", "restricted", "m07-b2"
        )
        field_id = field.id
        admin.set_grant(session, None, ids["operator"], "field", str(field_id), True, None, "test")
        admin.set_grant(session, None, ids["owner"], "field", str(field_id), True, None, "test")
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_risk_rules", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_review_rules", True, None, "test"
        )

    # Publish one risk rule + one architecture review rule to check guardrails
    draft_risk = editor.post(
        f"{API}/rules/risk",
        json={
            "rule_code": "m07b2-ident",
            "name": "跨边界风险",
            "scope": {"valid_from": "2026-01-01"},
            "config": {
                "kind": "cross_boundary_identifiability",
                "boundary": "any",
                "mitigation": "复核范围",
                "reason": "m07-b2",
            },
        },
    ).json()
    tr = editor.post(
        f"{API}/rules/risk/{draft_risk['id']}/trial-run",
        json={
            "revision": draft_risk["revision"],
            "samples": [{"name": "ok", "facts": {"project_codes": ["rd1"], "as_of": "2026-12-07"}}],
        },
    ).json()
    assert (
        editor.post(
            f"{API}/rules/risk/{draft_risk['id']}/publish",
            json={"revision": tr["revision"], "trial_run_id": tr["trial_run_id"]},
        ).status_code
        == 200
    )

    # Single readable published document for uncovered topic "customer_delivery_frequency"
    version, _ = _add_statement(
        editor,
        "rd1",
        "project-delivery-note.md",
        "customer_delivery_frequency",
        "customer_delivery_frequency",
        "other",
        "每周五发送进度摘要",
        required_fields=["delivery_cadence"],
    )

    # Run diagnosis #1 while owner has read access to the note
    url1, d1 = create(owner, text="核实 rd1 客户交付频率与进度看板")
    d1 = edit(
        owner,
        url1,
        d1,
        audience_context="项目交付",
        expected_outputs=["reuse", "risks"],
        items=[{"text": "按客户交付频率每周五发送进度摘要", "priority": "required"}],
    )
    assert owner.post(url1 + "/confirm", json={"revision": d1["revision"]}).status_code == 201

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(
        execution,
        "execute_tool",
        lambda session, actor, request, manifest, expert, call, **kwargs: ToolResult(
            status="ok", scope=ToolScope(project_codes=["rd1"])
        ),
    )
    assert queue.run_next() is True

    reports = owner.get(f"{API}/diagnosis/report-versions").json()
    rep1 = reports[0]
    detail1 = owner.get(
        f"{API}/reports/{rep1['report_id']}/versions/{rep1['version_no']}/audiences"
    ).json()

    # Verify 82A presentation & locator & unknown verifier
    resolutions = detail1["source_resolutions"]
    assert len(resolutions) == 1
    entry = resolutions[0]
    assert entry["state"] == "needs_verification"
    assert entry["adopted"] == []
    claim = entry["unverified_claim"]
    assert claim["status_label"] == "待核实"
    assert claim["presentation"] == "该资料记载：每周五发送进度摘要"
    assert claim["document_version"] == 1
    assert claim["version_id"] == version["id"]
    assert claim["location"]["region_id"]
    assert claim["location"]["read_url"]
    assert claim["applicable_scope"]["project_code"] == "rd1"
    assert claim["verifier"] is None
    assert claim["verifier_status"] == "unknown"
    assert claim["verifier_label"] == "核实人未知"
    assert "不能用于认定必需条件满足、降低风险或跳过审核" in claim["guardrails"]

    # Guardrail checks:
    # 1. Solution fit did NOT mark required item supported based on unverified single-source claim
    fit_rows = detail1["solution_fit"]["rows"]
    assert all(cell["status"] != "supported" for row in fit_rows for cell in row["cells"].values())
    # 2. Risk conclusion did NOT produce zero-hit or low risk (remains pending / rule_uncovered)
    gov = detail1["governance"]
    assert gov["risk"]["overall_status"] == "pending"
    assert gov["risk"]["overall_level"] is None
    assert gov["risk"]["zero_hit_summary"] is None
    # 3. Review path was NOT skipped (surfaced for manual triage)
    assert gov["review"]["review_required"] is True
    assert any("单份资料待核实" in item["title"] for item in gov["review"]["manual_triage_items"])

    # Revoke owner's field grant on delivery_cadence:
    # 1. Reading the OLD report must IMMEDIATELY be blocked (no leakage of revoked evidence)
    # 2. Running a NEW diagnosis must not return the revoked document's content
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["owner"], "field", str(field_id), False, None, "revoke read"
        )

    assert (
        owner.get(
            f"{API}/reports/{rep1['report_id']}/versions/{rep1['version_no']}/audiences"
        ).status_code
        == 404
    )
    assert (
        owner.get(f"{API}/reports/{rep1['report_id']}/versions/{rep1['version_no']}").status_code
        == 404
    )

    url2, d2 = create(owner, text="重新核实 rd1 客户交付频率")
    d2 = edit(
        owner,
        url2,
        d2,
        audience_context="项目交付",
        expected_outputs=["reuse", "risks"],
        items=[{"text": "核实客户交付频率", "priority": "required"}],
    )
    assert owner.post(url2 + "/confirm", json={"revision": d2["revision"]}).status_code == 201
    assert queue.run_next() is True

    reports2 = owner.get(f"{API}/diagnosis/report-versions").json()
    rep2 = next(r for r in reports2 if r["report_id"] != rep1["report_id"])
    detail2 = owner.get(
        f"{API}/reports/{rep2['report_id']}/versions/{rep2['version_no']}/audiences"
    ).json()
    assert "每周五发送进度摘要" not in str(detail2)
    assert not detail2.get("source_resolutions")


def test_ac_p7_03_overlapping_rule_conflict_exclusion_replacement_and_non_overlap(
    source_workbench,  # noqa: F811
):
    actors, ids, _ = source_workbench
    editor = actors["operator"]
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_source_rules", True, None, "test"
        )

    _create_asset_project(
        "cn_prod", "中国区生产项目A", "production", "CN", [(ids["operator"], "contribute")]
    )
    _create_asset_project(
        "cn_rd", "中国区研发项目B", "research", "CN", [(ids["operator"], "contribute")]
    )
    _create_asset_project(
        "us_prod", "海外生产项目C", "production", "overseas", [(ids["operator"], "contribute")]
    )

    for proj in ("cn_prod", "cn_rd", "us_prod"):
        _add_statement(
            editor,
            proj,
            f"{proj}-dict.md",
            "batch_completion_time",
            "batch_completion_time",
            "catalog",
            "生产系统数据字典定义：以批记录放行时间为准",
        )
        _add_statement(
            editor,
            proj,
            f"{proj}-board.md",
            "batch_completion_time",
            "batch_completion_time",
            "capability",
            "看板说明定义：以末道工序汇报时间为准",
            reviewed=True,
        )

    def sample(project: str, as_of: str = "2026-08-15"):
        return {
            "project_code": project,
            "topic": "batch_completion_time",
            "fact_key": "batch_completion_time",
            "as_of": as_of,
        }

    # Publish rule v1: production projects prefer catalog
    r1 = editor.post(
        SOURCE_RULES,
        json={
            "topic": "batch_completion_time",
            "project_types": ["production"],
            "priority": 10,
            "order": ["catalog", "capability"],
            "valid_from": "2026-01-01",
            "valid_until": "2026-12-31",
            "reason": "生产项目优先采用生产系统数据字典",
        },
    ).json()
    r1 = editor.post(
        f"{SOURCE_RULES}/{r1['id']}/trial",
        json={"revision": r1["revision"], "samples": [sample("cn_prod"), sample("us_prod")]},
    ).json()
    r1_pub = editor.post(f"{SOURCE_RULES}/{r1['id']}/publish", json={"revision": r1["revision"]})
    assert r1_pub.status_code == 200, r1_pub.text
    r1 = r1_pub.json()

    # Draft rule v2: CN projects prefer capability (overlaps on CN production projects, 2026-06..12)
    r2 = editor.post(
        SOURCE_RULES,
        json={
            "topic": "batch_completion_time",
            "regions": ["CN"],
            "priority": 10,
            "order": ["capability", "catalog"],
            "valid_from": "2026-06-01",
            "valid_until": "2026-12-31",
            "reason": "中国区项目优先采用看板说明",
        },
    ).json()
    r2 = editor.post(
        f"{SOURCE_RULES}/{r2['id']}/trial",
        json={"revision": r2["revision"], "samples": [sample("cn_prod"), sample("cn_rd")]},
    ).json()

    # Conflict pinpoints "中国区生产项目", overlapping dates, and triggering sample
    assert len(r2["trial"]["conflicts"]) == 1
    conflict = r2["trial"]["conflicts"][0]
    assert conflict["rule_id"] == r1["id"]
    assert conflict["topic"] == "batch_completion_time"
    assert conflict["overlap_scope_label"] == "中国区生产项目"
    assert (conflict["valid_from"], conflict["valid_until"]) == ("2026-06-01", "2026-12-31")
    assert conflict["example"]["project_code"] == "cn_prod"

    # Publish is blocked (409), published v1 unchanged, draft v2 remains editable
    blocked = editor.post(f"{SOURCE_RULES}/{r2['id']}/publish", json={"revision": r2["revision"]})
    assert blocked.status_code == 409
    assert "中国区生产项目" in blocked.json()["message"]
    assert blocked.json()["details"]["conflicts"][0]["overlap_scope_label"] == "中国区生产项目"
    live_check = editor.post(
        f"{API}/knowledge/sources/resolve",
        json={
            "as_of": "2026-08-15",
            "facts": [
                {
                    "project_code": "cn_prod",
                    "topic": "batch_completion_time",
                    "fact_key": "batch_completion_time",
                }
            ],
        },
    ).json()
    assert live_check["decisions"][0]["adopted"][0]["source_kind"] == "catalog"

    # Path A: exclude intersection (production), trial both intersection & non-intersection
    r2_edited = editor.patch(
        f"{SOURCE_RULES}/{r2['id']}",
        json={
            "revision": r2["revision"],
            "topic": "batch_completion_time",
            "regions": ["CN"],
            "exclude_project_types": ["production"],
            "priority": 10,
            "order": ["capability", "catalog"],
            "valid_from": "2026-06-01",
            "valid_until": "2026-12-31",
            "reason": "排除中国区生产项目交集，仅适用非生产中国区项目",
        },
    ).json()
    r2_trial = editor.post(
        f"{SOURCE_RULES}/{r2_edited['id']}/trial",
        json={"revision": r2_edited["revision"], "samples": [sample("cn_prod"), sample("cn_rd")]},
    ).json()
    assert r2_trial["trial"]["conflicts"] == []
    by_proj = {item["sample"]["project_code"]: item for item in r2_trial["trial"]["samples"]}
    # Intersection (cn_prod) is excluded -> stays catalog from v1
    assert by_proj["cn_prod"]["in_scope"] is False
    assert by_proj["cn_prod"]["after"]["adopted"][0]["source_kind"] == "catalog"
    # Non-intersection (cn_rd) is in scope -> switches to capability
    assert by_proj["cn_rd"]["in_scope"] is True
    assert by_proj["cn_rd"]["after"]["adopted"][0]["source_kind"] == "capability"
    assert (
        editor.post(
            f"{SOURCE_RULES}/{r2_trial['id']}/publish", json={"revision": r2_trial["revision"]}
        ).status_code
        == 200
    )

    # Path B: explicit replacement resolves intersection conflict cleanly
    r3 = editor.post(
        SOURCE_RULES,
        json={
            "topic": "batch_completion_time",
            "regions": ["CN"],
            "priority": 10,
            "order": ["capability", "catalog"],
            "valid_from": "2026-06-01",
            "valid_until": "2026-12-31",
            "replaces": r1["id"],
            "reason": "明确替代生产规则 v1 在中国区交集中的排序",
        },
    ).json()
    r3_trial = editor.post(
        f"{SOURCE_RULES}/{r3['id']}/trial",
        json={"revision": r3["revision"], "samples": [sample("cn_prod"), sample("us_prod")]},
    ).json()
    assert r3_trial["trial"]["conflicts"] == []
    by_proj3 = {item["sample"]["project_code"]: item for item in r3_trial["trial"]["samples"]}
    assert by_proj3["cn_prod"]["after"]["adopted"][0]["source_kind"] == "capability"
    assert by_proj3["us_prod"]["in_scope"] is False
    assert by_proj3["us_prod"]["after"]["adopted"][0]["source_kind"] == "catalog"
    assert (
        editor.post(
            f"{SOURCE_RULES}/{r3_trial['id']}/publish", json={"revision": r3_trial["revision"]}
        ).status_code
        == 200
    )

    # Non-overlapping period control (2027) must NOT be falsely blocked
    r4 = editor.post(
        SOURCE_RULES,
        json={
            "topic": "batch_completion_time",
            "regions": ["CN"],
            "priority": 10,
            "order": ["capability", "catalog"],
            "valid_from": "2027-01-01",
            "valid_until": "2027-12-31",
            "reason": "2027年新周期规则，不与2026年重叠",
        },
    ).json()
    r4_trial = editor.post(
        f"{SOURCE_RULES}/{r4['id']}/trial",
        json={"revision": r4["revision"], "samples": [sample("cn_prod", as_of="2027-03-01")]},
    ).json()
    assert r4_trial["trial"]["conflicts"] == []
    assert (
        editor.post(
            f"{SOURCE_RULES}/{r4_trial['id']}/publish", json={"revision": r4_trial["revision"]}
        ).status_code
        == 200
    )


def test_ac_p7_04_trial_self_publish_out_of_scope_and_report_version_traceability(
    source_workbench,  # noqa: F811
    monkeypatch,
):
    actors, ids, _ = source_workbench
    owner, editor, member = actors["owner"], actors["operator"], actors["member"]
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_source_rules", True, None, "test"
        )

    _create_asset_project(
        "prod_in",
        "生产项目甲",
        "production",
        "CN",
        [(ids["operator"], "contribute"), (ids["owner"], "contribute")],
    )
    _create_asset_project(
        "prod_out",
        "范围外生产项目乙",
        "production",
        "overseas",
        [(ids["operator"], "contribute"), (ids["owner"], "contribute")],
    )

    for proj in ("prod_in", "prod_out"):
        _add_statement(
            editor,
            proj,
            f"{proj}-cat.md",
            "batch_completion_time",
            "batch_completion_time",
            "catalog",
            "目录口径：批放行时间",
        )
        _add_statement(
            editor,
            proj,
            f"{proj}-cap.md",
            "batch_completion_time",
            "batch_completion_time",
            "capability",
            "看板口径：末道工序时间",
            reviewed=True,
        )

    # Unauthorized accounts cannot publish source rules
    unauth = {
        "topic": "batch_completion_time",
        "project_codes": ["prod_in"],
        "priority": 10,
        "order": ["catalog", "capability"],
        "valid_from": "2026-01-01",
        "reason": "无权尝试",
    }
    assert owner.post(SOURCE_RULES, json=unauth).status_code == 404
    assert member.post(SOURCE_RULES, json=unauth).status_code == 404

    # Publish v1 (catalog > capability for prod_in)
    v1 = editor.post(
        SOURCE_RULES,
        json=unauth | {"reason": "首版优先数据目录"},
    ).json()
    v1 = editor.post(
        f"{SOURCE_RULES}/{v1['id']}/trial",
        json={
            "revision": v1["revision"],
            "samples": [
                {
                    "project_code": "prod_in",
                    "topic": "batch_completion_time",
                    "fact_key": "batch_completion_time",
                    "as_of": "2026-12-07",
                }
            ],
        },
    ).json()
    v1 = editor.post(f"{SOURCE_RULES}/{v1['id']}/publish", json={"revision": v1["revision"]}).json()
    assert v1["version_no"] == 1

    # Run diagnosis #1 under v1 -> binds v1 & adopts catalog
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(
        execution,
        "execute_tool",
        lambda session, actor, request, manifest, expert, call, **kwargs: ToolResult(
            status="ok", scope=ToolScope(project_codes=["prod_in"])
        ),
    )

    def run_diagnosis(title: str) -> dict:
        url, draft = create(owner, text=f"核对 prod_in 批次完成时间 {title}")
        draft = edit(
            owner,
            url,
            draft,
            project_codes=["prod_in"],
            across_projects=False,
            data_categories=["production"],
            audience_context="生产复盘",
            expected_outputs=["reuse"],
            items=[{"text": f"批次完成时间口径 {title}", "priority": "negotiable"}],
        )
        assert owner.post(url + "/confirm", json={"revision": draft["revision"]}).status_code == 201
        assert queue.run_next() is True
        latest = owner.get(f"{API}/diagnosis/report-versions").json()[0]
        return owner.get(
            f"{API}/reports/{latest['report_id']}/versions/{latest['version_no']}/audiences"
        ).json()

    report1 = run_diagnosis("旧版诊断")
    res1 = report1["source_resolutions"][0]
    assert res1["adopted"][0]["source_kind"] == "catalog"
    assert res1["rule_versions"][0]["version_no"] == 1

    # Draft v2 (capability > catalog for prod_in, replaces v1), trial with in-scope + out-of-scope
    v2 = editor.post(
        SOURCE_RULES,
        json={
            "topic": "batch_completion_time",
            "project_codes": ["prod_in"],
            "priority": 10,
            "order": ["capability", "catalog"],
            "valid_from": "2026-01-01",
            "replaces": v1["id"],
            "reason": "经生产业务确认改用已审核看板口径",
        },
    ).json()
    v2_trial = editor.post(
        f"{SOURCE_RULES}/{v2['id']}/trial",
        json={
            "revision": v2["revision"],
            "samples": [
                {
                    "project_code": "prod_in",
                    "topic": "batch_completion_time",
                    "fact_key": "batch_completion_time",
                    "as_of": "2026-12-07",
                },
                {
                    "project_code": "prod_out",
                    "topic": "batch_completion_time",
                    "fact_key": "batch_completion_time",
                    "as_of": "2026-12-07",
                },
            ],
        },
    ).json()
    samples_by_proj = {s["sample"]["project_code"]: s for s in v2_trial["trial"]["samples"]}
    assert samples_by_proj["prod_in"]["in_scope"] is True
    assert samples_by_proj["prod_in"]["before"]["adopted"][0]["source_kind"] == "catalog"
    assert samples_by_proj["prod_in"]["after"]["adopted"][0]["source_kind"] == "capability"
    assert samples_by_proj["prod_out"]["in_scope"] is False
    assert (
        samples_by_proj["prod_out"]["before"]["state"]
        == samples_by_proj["prod_out"]["after"]["state"]
    )

    # Trial-run MUST NOT alter live published rule!
    live_before = editor.post(
        f"{API}/knowledge/sources/resolve",
        json={
            "as_of": "2026-12-07",
            "facts": [
                {
                    "project_code": "prod_in",
                    "topic": "batch_completion_time",
                    "fact_key": "batch_completion_time",
                }
            ],
        },
    ).json()
    assert live_before["decisions"][0]["adopted"][0]["source_kind"] == "catalog"

    # Authorized admin self-publishes v2
    v2_pub = editor.post(
        f"{SOURCE_RULES}/{v2_trial['id']}/publish", json={"revision": v2_trial["revision"]}
    ).json()
    assert v2_pub["version_no"] == 2
    assert v2_pub["reason"] == "经生产业务确认改用已审核看板口径"
    assert v2_pub["published_by"] == str(ids["operator"])
    assert v2_pub["published_by_username"] == "operator"
    assert v2_pub["published_at"] is not None
    assert len(v2_pub["trial"]["samples"]) == 2

    # Run diagnosis #2 -> binds v2 & adopts capability; report #1 keeps v1 & catalog!
    report2 = run_diagnosis("新版诊断")
    res2 = report2["source_resolutions"][0]
    assert res2["adopted"][0]["source_kind"] == "capability"
    assert res2["rule_versions"][0]["version_no"] == 2
    assert res2["rule_versions"][0]["reason"] == "经生产业务确认改用已审核看板口径"

    report1_again = owner.get(
        f"{API}/reports/{report1['report_id']}/versions/{report1['version_no']}/audiences"
    ).json()
    assert report1_again["source_resolutions"][0]["adopted"][0]["source_kind"] == "catalog"
    assert report1_again["source_resolutions"][0]["rule_versions"][0]["version_no"] == 1
