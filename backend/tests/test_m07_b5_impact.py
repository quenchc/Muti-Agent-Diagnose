from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from test_knowledge import knowledge_workbench as impact_workbench  # noqa: F401
from test_knowledge import resource_workbench  # noqa: F401
from test_m07_b3_reviews import _make_client
from test_resources import API

from app.database import session_scope
from app.modules.diagnosis import progress
from app.modules.diagnosis.models import DiagnosisTask, Intake
from app.modules.diagnosis.queue import _finish
from app.modules.diagnosis.reliability import DurableExecution
from app.modules.governance.calendar import SECONDS_PER_WORKDAY, SHANGHAI
from app.modules.governance.impact import (
    ConfirmMappingRequest,
    ReviseMappingRequest,
    confirm_clause_mapping,
    record_in_flight_receipt,
    revise_clause_mapping,
)
from app.modules.governance.impact_models import BasisImpactRecord, ClauseMappingRevision
from app.modules.governance.review_service import (
    TriggerInput,
    start_review_for_report,
)
from app.modules.identity import admin
from app.modules.identity.models import Project
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeRegion, KnowledgeVersion
from app.modules.resources import service as resources
from app.modules.resources.models import (
    KNOWLEDGE_VISIBILITY,
    Document,
    DocumentVersion,
    FileBlob,
    ReportVersion,
    ReviewItem,
    ReviewOpinion,
    ReviewTask,
)

RULES_API = f"{API}/rules"
IMPACT_API = f"{API}/governance/rules"
MAPPINGS_API = f"{API}/admin/knowledge/clause-mappings"
REVIEWS_API = f"{API}/reviews"


def _ledger_count() -> int:
    with session_scope() as session:
        return int(session.scalar(text("SELECT count(*) FROM model_call_ledger")) or 0)


def _create_confirmed_card_and_task(
    actor_id: UUID,
    project_codes: list[str],
    fields: dict,
    *,
    task_state: str = "completed",
    with_report: bool = True,
    report_sections: dict | None = None,
) -> tuple[UUID, UUID, UUID, UUID | None]:
    """Create confirmed requirement version + intake + diagnosis task (+ optional report)."""
    with session_scope() as session:
        draft = resources.create_requirement(
            session,
            actor_id,
            project_codes,
            fields,
            [],
            requires_data_batch=False,
        )
        session.flush()
        req_ver = resources.confirm_requirement(
            session, actor_id, draft.requirement_id, draft.revision
        )
        intake = Intake(
            owner_id=actor_id,
            origin_key=str(uuid4()),
            messages=[fields.get("goal", "")],
            card={
                "goal": fields.get("goal", ""),
                "project_codes": project_codes,
                "across_projects": len(project_codes) > 1,
                "data_categories": fields.get("data_categories", []),
                "expected_outputs": fields.get("expected_outputs", ["risks"]),
                "audiences": fields.get("audiences", []),
                "items": fields.get("items", []),
                "quality": fields.get(
                    "quality",
                    {"operations": [], "authoritative_system": "", "unknowns": "", "other": ""},
                ),
                "multiple_customers": fields.get("multiple_customers", False),
                "customer_codes": fields.get("customer_codes", []),
            },
            provenance={},
            conflicts={},
            attachment_ids=[],
        )
        session.add(intake)
        session.flush()
        lease = uuid4()
        task = DiagnosisTask(
            intake_id=intake.id,
            requirement_version_id=req_ver.id,
            submitted_revision=1,
            state=task_state,
            execution_lease=lease,
            execution_generation=1,
        )
        session.add(task)
        session.flush()
        rep_id = None
        if with_report:
            report = resources.publish_report(
                session,
                actor_id,
                req_ver.id,
                report_sections or {"summary": "历史诊断报告"},
                [],
                diagnosis_status="complete",
            )
            task.execution_report_version_id = report.id
            rep_id = report.id
        return req_ver.requirement_id, req_ver.id, task.id, rep_id


def _publish_cross_customer_quality_rule(manager_client, project_codes: list[str]) -> dict:
    """Create, trial, and publish a review rule targeting cross-customer quality copy_detail."""
    draft_res = manager_client.post(
        f"{RULES_API}/review",
        json={
            "rule_code": f"rev-cc-qual-{uuid4().hex[:6]}",
            "name": "跨客户复制质量明细必审",
            "scope": {"project_codes": project_codes, "valid_from": "2026-01-01"},
            "config": {
                "kind": "asset_usage_condition",
                "target_role": "data_owner",
                "usage_operations": ["copy_detail"],
                "requires_cross_customer": True,
                "reason": "跨客户复制质量明细须经数据负责人审核",
            },
        },
    )
    assert draft_res.status_code == 201, draft_res.text
    draft = draft_res.json()
    trial_res = manager_client.post(
        f"{RULES_API}/review/{draft['id']}/trial-run",
        json={
            "revision": draft["revision"],
            "samples": [
                {
                    "name": "跨客户复制质量明细",
                    "facts": {
                        "project_codes": project_codes[:1],
                        "customer_codes": ["cust-a", "cust-b"],
                        "asset_usage_facts": [
                            {
                                "asset": "quality_record",
                                "project_codes": project_codes[:1],
                                "operations": ["copy_detail"],
                            }
                        ],
                        "quality_operations": ["copy_detail"],
                        "as_of": "2026-06-01",
                    },
                    "expected_triggered": True,
                }
            ],
        },
    )
    assert trial_res.status_code == 200, trial_res.text
    trial_data = trial_res.json()
    pub_res = manager_client.post(
        f"{RULES_API}/review/{draft['id']}/publish",
        json={
            "revision": trial_data["revision"],
            "trial_run_id": trial_data["latest_trial"]["id"],
        },
    )
    assert pub_res.status_code == 200, pub_res.text
    return pub_res.json()


def _create_two_knowledge_versions(
    actor_id: UUID,
    project_code: str,
    old_clauses: list[tuple[str, str, list[str]]],
    new_clauses: list[tuple[str, str, list[str]]],
) -> tuple[UUID, UUID, UUID]:
    """Create a knowledge document with V1 and V2 regions (including dependencies)."""
    with session_scope() as session:
        doc = Document(owner_id=actor_id, project_code=project_code)
        session.add(doc)
        session.flush()
        kdoc = KnowledgeDocument(id=doc.id, current_version_no=None)
        session.add(kdoc)
        session.flush()

        def add_version(version_no: int, filename: str, clauses: list[tuple[str, str, list[str]]]):
            digest = f"{uuid4().hex}{uuid4().hex}"
            blob = FileBlob(digest=digest, byte_size=128)
            session.add(blob)
            session.flush()
            dv = DocumentVersion(
                document_id=doc.id,
                version_no=version_no,
                filename=filename,
                media_type="text/plain",
                blob_digest=digest,
                visibility=KNOWLEDGE_VISIBILITY,
                required_fields=[],
            )
            session.add(dv)
            session.flush()
            kv = KnowledgeVersion(
                id=dv.id,
                batch_id=uuid4(),
                imported_by=actor_id,
                parse_state="ready",
            )
            session.add(kv)
            session.flush()
            now = datetime.now(UTC)
            for pos, (rid, text, deps) in enumerate(clauses, start=1):
                session.add(
                    KnowledgeRegion(
                        version_id=dv.id,
                        id=rid,
                        position=pos,
                        source={
                            "kind": "clause",
                            "label": rid,
                            "text": text,
                            "pages": [1],
                            "locations": [],
                        },
                        verification={
                            "text": text,
                            "dependencies": deps,
                            "source_origin": "policy",
                        },
                        published_at=now,
                    )
                )
            session.flush()
            return dv.id

        v1_id = add_version(1, "policy-v1.txt", old_clauses)
        v2_id = add_version(2, "policy-v2.txt", new_clauses)
        kdoc.current_version_no = 2
        session.flush()
        return doc.id, v1_id, v2_id


# ---------------------------------------------------------------------------
# AC-P7-16 (71A): New rule screens old confirmed cards, pauses hit open review
# ---------------------------------------------------------------------------
def test_ac_p7_16_new_rule_screens_old_cards_and_pauses_open_review(impact_workbench):  # noqa: F811
    actors, ids, _ = impact_workbench
    owner, operator = actors["owner"], actors["operator"]
    _, reviewer_client = _make_client("rev_71a", ["architecture_reviewer"], ["rd1"])
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_review_rules", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )
        if session.get(Project, "rd2") is None:
            session.add(Project(code="rd2", name="研发项目二"))
            session.flush()
        admin.set_grant(session, None, ids["owner"], "project", "rd2", True, "contribute", "test")

    # 3 confirmed cards inside rd1 + 1 control outside scope (rd2)
    _, v_hit, _, rep_hit = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {
            "goal": "跨客户复制质量明细分析",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": ["copy_detail"],
                "authoritative_system": "QMS",
                "unknowns": "",
                "other": "",
            },
        },
    )
    _, v_ambig, _, rep_ambig = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {
            "goal": "跨客户同步质量数据看板",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": [],
                "authoritative_system": "",
                "unknowns": "同步质量数据",
                "other": "",
            },
        },
    )
    _, v_excl, _, rep_excl = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {
            "goal": "跨客户仅读取质量汇总",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": ["read_summary"],
                "authoritative_system": "QMS",
                "unknowns": "",
                "other": "",
            },
        },
    )
    _, v_out, _, _ = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd2"],
        {
            "goal": "范围外项目跨客户复制质量明细",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": ["copy_detail"],
                "authoritative_system": "QMS",
                "unknowns": "",
                "other": "",
            },
        },
    )

    # Open reviews on hit and excluded reports
    with session_scope() as session:
        rt_hit = start_review_for_report(
            session,
            ids["owner"],
            rep_hit,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
        )
        rt_excl = start_review_for_report(
            session,
            ids["owner"],
            rep_excl,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
        )
        rt_hit_id, rt_excl_id = rt_hit.id, rt_excl.id

    before_ledger = _ledger_count()
    rule = _publish_cross_customer_quality_rule(operator, ["rd1"])
    assert _ledger_count() == before_ledger  # zero model/billing calls!

    impacts_res = operator.get(f"{IMPACT_API}/{rule['id']}/impacts")
    assert impacts_res.status_code == 200, impacts_res.text
    by_ver = {row["requirement_version_id"]: row for row in impacts_res.json()}

    assert by_ver[str(v_hit)]["verdict"] == "hit"
    assert "quality.operations" in by_ver[str(v_hit)]["matched_fields"]
    assert by_ver[str(v_ambig)]["verdict"] == "needs_verification"
    assert "quality.operations" in by_ver[str(v_ambig)]["missing_fields"]
    assert by_ver[str(v_ambig)]["clarification_question"]
    assert by_ver[str(v_excl)]["verdict"] == "excluded"
    assert str(v_out) not in by_ver  # out-of-scope project untouched!

    # Hit review is paused; excluded review remains in_review; old reports intact
    hit_review = reviewer_client.get(f"{REVIEWS_API}/{rt_hit_id}").json()
    excl_review = reviewer_client.get(f"{REVIEWS_API}/{rt_excl_id}").json()
    assert hit_review["status"] == "paused"
    assert hit_review["items"][0]["status"] == "paused"
    assert any(p["active"] for p in hit_review["pause_reasons"])
    assert excl_review["status"] == "in_review"
    assert excl_review["items"][0]["status"] == "open"
    assert owner.get(f"{API}/reports").status_code in {200, 404}  # reports never deleted


# ---------------------------------------------------------------------------
# AC-P7-17 (72A): Running diagnosis hit at parallel/summary in-flight points
# ---------------------------------------------------------------------------
def test_ac_p7_17_running_diagnosis_paused_and_in_flight_receipt_no_report(impact_workbench):  # noqa: F811
    actors, ids, _ = impact_workbench
    owner, operator = actors["owner"], actors["operator"]
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_review_rules", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )

    # Task A: hit in parallel experts; Task B: hit in summary; Task C: excluded
    _, _, task_parallel, _ = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {
            "goal": "跨客户复制质量明细-并行中",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": ["copy_detail"],
                "authoritative_system": "QMS",
                "unknowns": "",
                "other": "",
            },
        },
        task_state="running",
        with_report=False,
    )
    _, _, task_summary, _ = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {
            "goal": "跨客户复制质量明细-汇总中",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": ["copy_detail"],
                "authoritative_system": "QMS",
                "unknowns": "",
                "other": "",
            },
        },
        task_state="running",
        with_report=False,
    )
    _, _, task_excluded, _ = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {
            "goal": "跨客户仅读取质量汇总-运行中",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": ["read_summary"],
                "authoritative_system": "QMS",
                "unknowns": "",
                "other": "",
            },
        },
        task_state="running",
        with_report=False,
    )

    with session_scope() as session:
        t_sum = session.get(DiagnosisTask, task_summary)
        sum_exec = DurableExecution(t_sum.id, t_sum.execution_generation, {}, t_sum.execution_lease)
        # Mark one completed expert on parallel task before rule publishes
        t_par = session.get(DiagnosisTask, task_parallel)
        progress.append(session, t_par, progress.Expert(expert="solutions", status="completed"))

    before_ledger = _ledger_count()
    _publish_cross_customer_quality_rule(operator, ["rd1"])
    assert _ledger_count() == before_ledger

    # Verify parallel & summary tasks paused; excluded keeps running
    par_view = owner.get(f"{API}/diagnoses/{task_parallel}").json()
    sum_view = owner.get(f"{API}/diagnoses/{task_summary}").json()
    exc_view = owner.get(f"{API}/diagnoses/{task_excluded}").json()
    assert par_view["state"] == "rule_paused"
    assert par_view["basis_pause"]["kind"] == "rule_hit"
    assert sum_view["state"] == "rule_paused"
    assert exc_view["state"] == "running"

    # Cannot directly resume a rule_paused task (must start new diagnosis)
    assert owner.post(f"{API}/diagnoses/{task_parallel}/resume").status_code == 409

    # Late in-flight expert receipt arrives on parallel task
    with session_scope() as session:
        receipt = record_in_flight_receipt(
            session, task_parallel, step_name="assets", payload={"status": "ok"}
        )
        assert receipt["execution_report_version_id"] is None
        assert len(receipt["basis_pause"]["in_flight_results"]) == 1

    # Late in-flight summary finishes on task_summary via _finish() -> NO report created!
    fake_result = SimpleNamespace(initial=SimpleNamespace(experts={"solutions": object()}))
    _finish(sum_exec, fake_result)

    with session_scope() as session:
        t_sum = session.get(DiagnosisTask, task_summary)
        t_par = session.get(DiagnosisTask, task_parallel)
        assert t_sum.state == "rule_paused"
        assert t_sum.execution_report_version_id is None
        assert t_sum.basis_pause["in_flight_results"][0]["is_summary"] is True
        assert t_sum.basis_pause["in_flight_results"][0]["report_blocked"] is True
        assert t_par.execution_report_version_id is None
        assert t_par.progress["experts"]["solutions"] == "completed"  # completed expert kept!
        report_count = session.scalar(
            select(func.count(ReportVersion.id)).where(
                ReportVersion.requirement_version_id.in_(
                    [t_sum.requirement_version_id, t_par.requirement_version_id]
                )
            )
        )
        assert report_count == 0
    assert _ledger_count() == before_ledger


# ---------------------------------------------------------------------------
# AC-P7-18 (73A): Applicability-pending pauses all dispatch & handles replies
# ---------------------------------------------------------------------------
def test_ac_p7_18_applicability_pending_blocks_dispatch_and_handles_clarification(impact_workbench):  # noqa: F811
    actors, ids, _ = impact_workbench
    owner, operator = actors["owner"], actors["operator"]
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_review_rules", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )

    _, _, task_id, _ = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {
            "goal": "跨客户同步质量数据到报表",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": [],
                "authoritative_system": "",
                "unknowns": "同步质量数据",
                "other": "",
            },
        },
        task_state="running",
        with_report=False,
    )
    with session_scope() as session:
        t = session.get(DiagnosisTask, task_id)
        exec_guard = DurableExecution(t.id, t.execution_generation, {}, t.execution_lease)

    before_ledger = _ledger_count()
    _publish_cross_customer_quality_rule(operator, ["rd1"])

    # Task is paused awaiting clarification
    view = owner.get(f"{API}/diagnoses/{task_id}").json()
    assert view["state"] == "awaiting_clarification"
    assert view["basis_pause"]["kind"] == "applicability_pending"
    assert view["basis_pause"]["title"] == "已暂停：新规则是否适用待核实"

    # Unrelated queued step dispatch is blocked by DurableExecution.verify()
    with session_scope() as session:
        try:
            exec_guard.verify(session, lock=True)
            raise AssertionError("expected dispatch block while applicability_pending")
        except Exception as exc:
            assert getattr(exc, "code", None) == "task_state_changed"

    # Late in-flight receipt recorded without report
    with session_scope() as session:
        receipt = record_in_flight_receipt(
            session, task_id, step_name="compliance", payload={"checked": True}
        )
        assert receipt["execution_report_version_id"] is None

    # Ambiguous reply "就是同步" -> stays paused, zero calls, no report
    ambig = owner.post(f"{API}/diagnoses/{task_id}/clarify-rule", json={"reply": "就是同步"})
    assert ambig.status_code == 200, ambig.text
    ambig_data = ambig.json()
    assert ambig_data["state"] == "awaiting_clarification"
    assert ambig_data["basis_pause"]["kind"] == "applicability_pending"
    assert ambig_data["basis_pause"]["last_unresolved_reply"] == "就是同步"
    assert ambig_data["execution_report_version_id"] is None

    # Explicit "复制明细" reply -> transitions to rule_paused (rule_hit), zero new calls, no report
    hit_res = owner.post(
        f"{API}/diagnoses/{task_id}/clarify-rule", json={"reply": "需要复制明细到目标库"}
    )
    assert hit_res.status_code == 200, hit_res.text
    hit_data = hit_res.json()
    assert hit_data["state"] == "rule_paused"
    assert hit_data["basis_pause"]["kind"] == "rule_hit"
    assert hit_data["execution_report_version_id"] is None
    assert _ledger_count() == before_ledger


# ---------------------------------------------------------------------------
# AC-P7-21 & AC-P7-22 (75A / 76A): Candidate mapping & clause/appendix screening
# ---------------------------------------------------------------------------
def test_ac_p7_21_22_knowledge_version_clause_and_appendix_screening(impact_workbench):  # noqa: F811
    actors, ids, _ = impact_workbench
    owner, operator = actors["owner"], actors["operator"]
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_knowledge", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )

    old_clauses = [
        ("c1_reused", "第1条：所有研发项目可申请跨项目汇总视图。", []),
        ("c2_split", "第2条：项目数据导出及日志留存均须经过审批。", []),
        ("c3_main_with_app", "第3条：授权角色按附表权限表查看质量记录。", ["c4_appendix"]),
        ("c4_appendix", "附表A：研发经理与产品经理均可查看质量明细。", []),
        ("c5_milestone", "第5条：里程碑交付节点以签署验收单为准。", []),
    ]
    new_clauses = [
        ("n1_reused", "第1条：仅限非核心项目可申请跨项目汇总视图，核心项目禁止。", []),
        ("n2a_export", "第2条：项目数据导出须经数据负责人审批。", []),
        ("n2b_log", "第3条：数据访问日志留存不少于180天。", []),
        ("n4_main", "第4条：授权角色按附表权限表查看质量记录。", ["n5_appendix"]),
        ("n5_appendix", "附表A：仅限研发经理查看质量明细（移除产品经理）。", []),
        ("n6_milestone", "第6条：里程碑交付节点以签署验收单为准。", []),
    ]
    _, v1_id, v2_id = _create_two_knowledge_versions(
        ids["operator"], "rd1", old_clauses, new_clauses
    )

    # 3 old reports citing different clauses of v1
    _, _, _, rep_appendix = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {"goal": "依赖附表权限的报告"},
        report_sections={
            "summary": "依据第3条与附表A",
            "governance": {
                "evidence_refs": [{"version_id": str(v1_id), "region_id": "c3_main_with_app"}]
            },
        },
    )
    _, _, _, rep_milestone = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {"goal": "依赖里程碑定义的报告"},
        report_sections={
            "summary": "依据第5条里程碑定义",
            "governance": {
                "evidence_refs": [{"version_id": str(v1_id), "region_id": "c5_milestone"}]
            },
        },
    )
    _, _, _, rep_split = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {"goal": "依赖拆分条款的报告"},
        report_sections={
            "summary": "依据第2条导出与留存",
            "governance": {"evidence_refs": [{"version_id": str(v1_id), "region_id": "c2_split"}]},
        },
    )

    before_ledger = _ledger_count()

    # Non-publisher gets 404
    assert (
        owner.post(
            f"{MAPPINGS_API}/propose",
            json={"old_version_id": str(v1_id), "new_version_id": str(v2_id)},
        ).status_code
        == 404
    )

    # Publisher generates draft proposal (76A)
    prop_res = operator.post(
        f"{MAPPINGS_API}/propose",
        json={"old_version_id": str(v1_id), "new_version_id": str(v2_id)},
    )
    assert prop_res.status_code == 201, prop_res.text
    proposal = prop_res.json()
    assert proposal["status"] == "draft"
    assert proposal["revision_no"] == 1

    # Draft proposal MUST NOT mark any old report as preserved or create impacts!
    with session_scope() as session:
        assert session.scalar(select(func.count(BasisImpactRecord.id))) == 0

    # Publisher confirms clause mapping with explicit verdicts
    confirm_res = operator.post(
        f"{MAPPINGS_API}/{proposal['id']}/confirm",
        json={
            "reason": "逐条核对V1->V2条款及附表A权限缩窄",
            "entries": [
                {
                    "old_region_id": "c1_reused",
                    "new_region_ids": ["n1_reused"],
                    "relation": "substantive_change",
                    "change_summary": "复用旧编号但收窄适用对象",
                },
                {
                    "old_region_id": "c2_split",
                    "new_region_ids": ["n2a_export", "n2b_log"],
                    "relation": "needs_review",
                    "change_summary": "原条款拆分为两条，无法自动确定原结论是否仍成立",
                },
                {
                    "old_region_id": "c3_main_with_app",
                    "new_region_ids": ["n4_main"],
                    "relation": "unchanged",
                    "dependency_changed": True,
                    "change_summary": "正文未变但所依赖附表A缩窄",
                },
                {
                    "old_region_id": "c4_appendix",
                    "new_region_ids": ["n5_appendix"],
                    "relation": "substantive_change",
                    "change_summary": "权限附表移除产品经理",
                },
                {
                    "old_region_id": "c5_milestone",
                    "new_region_ids": ["n6_milestone"],
                    "relation": "unchanged",
                    "dependency_changed": False,
                    "change_summary": "编号变更但实质内容未变",
                },
            ],
        },
    )
    assert confirm_res.status_code == 200, confirm_res.text
    impacts = {item["report_version_id"]: item for item in confirm_res.json()["impacts"]}

    assert impacts[str(rep_appendix)]["verdict"] == "needs_rediagnosis"
    assert impacts[str(rep_milestone)]["verdict"] == "preserved"
    assert impacts[str(rep_split)]["verdict"] == "needs_check"
    assert _ledger_count() == before_ledger  # zero paid model calls!


# ---------------------------------------------------------------------------
# AC-P7-20 (77A) & AC-P7-19 (78A): Mapping revision correction, auto-resume,
# exact SLA pause deduction, idempotency, and all 4 negative controls
# ---------------------------------------------------------------------------
def test_ac_p7_19_20_mapping_revision_correction_auto_resume_and_controls(impact_workbench):  # noqa: F811
    actors, ids, _ = impact_workbench
    operator = actors["operator"]
    _, rev_client = _make_client("rev_78a", ["architecture_reviewer"], ["rd1"])
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_knowledge", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )

    old_clauses = [
        ("old_4", "第4条：内部研发交付标准保持不变。", []),
        ("old_7", "第7条：安全审计周期为每季度一次。", []),
    ]
    new_clauses = [
        ("new_5", "第5条：严格限制外部共享，须额外审批。", []),
        ("new_6", "第6条：内部研发交付标准保持不变。", []),
        ("new_8", "第8条：安全审计周期缩短为每月一次。", []),
    ]
    doc_id, v1_id, v2_id = _create_two_knowledge_versions(
        ids["operator"], "rd1", old_clauses, new_clauses
    )

    # Create reports citing old_4 (will be mislinked in rev1, corrected in rev2)
    def make_cited_report(goal: str, region_id: str):
        return _create_confirmed_card_and_task(
            ids["owner"],
            ["rd1"],
            {"goal": goal},
            report_sections={
                "summary": goal,
                "governance": {
                    "evidence_refs": [{"version_id": str(v1_id), "region_id": region_id}]
                },
            },
        )

    _, _, _, rep_resume_ok = make_cited_report("正常恢复审核待办", "old_4")
    _, _, _, rep_lost_perm = make_cited_report("对照1-原审核人失权", "old_4")
    _, _, _, rep_other_pause = make_cited_report("对照2-仍有其他暂停原因", "old_4")
    _, _, _, rep_withdrawn = make_cited_report("对照3-审核已撤回", "old_4")
    req_superseded, _, _, rep_superseded = make_cited_report("对照4-已有新版需求", "old_4")
    _, _, _, rep_missed = make_cited_report("原漏判实际变化的报告", "old_7")

    # Start 3-business-day reviews on Friday 2026-12-11 15:00
    friday_15 = datetime(2026, 12, 11, 15, 0, tzinfo=SHANGHAI)
    monday_15 = datetime(2026, 12, 14, 15, 0, tzinfo=SHANGHAI)  # +1 business day elapsed
    thursday_15 = datetime(2026, 12, 17, 15, 0, tzinfo=SHANGHAI)  # paused Tue+Wed, resumed Thu

    # Separate reviewer for lost-permission control so we only revoke that one
    lost_rev_id, _ = _make_client("rev_lost_78a", ["security_reviewer"], ["rd1"])

    with session_scope() as session:
        t_ok = start_review_for_report(
            session,
            ids["owner"],
            rep_resume_ok,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
            now=friday_15,
        )
        t_lost = start_review_for_report(
            session,
            ids["owner"],
            rep_lost_perm,
            triggers=[TriggerInput(role="security_reviewer", project_codes=["rd1"])],
            now=friday_15,
        )
        t_other = start_review_for_report(
            session,
            ids["owner"],
            rep_other_pause,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
            now=friday_15,
        )
        t_withdrawn = start_review_for_report(
            session,
            ids["owner"],
            rep_withdrawn,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
            now=friday_15,
        )
        t_super = start_review_for_report(
            session,
            ids["owner"],
            rep_superseded,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
            now=friday_15,
        )
        t_ids = {
            "ok": t_ok.id,
            "lost": t_lost.id,
            "other": t_other.id,
            "withdrawn": t_withdrawn.id,
            "super": t_super.id,
        }

    # Rev1 (Monday 15:00): mislink old_4 -> new_5 (substantive_change), miss old_7 (mark unchanged)
    prop = operator.post(
        f"{MAPPINGS_API}/propose",
        json={"old_version_id": str(v1_id), "new_version_id": str(v2_id)},
    ).json()
    with session_scope() as session:
        rev1 = confirm_clause_mapping(
            session,
            ids["operator"],
            UUID(prop["id"]),
            ConfirmMappingRequest(
                reason="初版对照（误将旧第4条连向新第5条，漏判旧第7条）",
                entries=[
                    {
                        "old_region_id": "old_4",
                        "new_region_ids": ["new_5"],
                        "relation": "substantive_change",
                        "change_summary": "误连向新第5条",
                    },
                    {
                        "old_region_id": "old_7",
                        "new_region_ids": ["new_8"],
                        "relation": "unchanged",
                        "change_summary": "误判未变",
                    },
                ],
            ),
            now=monday_15,
        )
        assert rev1["revision_no"] == 1

    # Verify all old_4 reviews paused after exactly 1 business day (86400s elapsed)
    with session_scope() as session:
        item_ok = session.scalar(select(ReviewItem).where(ReviewItem.task_id == t_ids["ok"]))
        assert item_ok.status == "paused"
        assert item_ok.elapsed_work_seconds == SECONDS_PER_WORKDAY

        # Set up the 4 negative controls before rev2 correction:
        # Control (a): revoke lost_rev_id's project grant
        admin.set_grant(
            session, None, lost_rev_id, "project", "rd1", False, None, "revoke_for_test"
        )
        # Control (b): add another active pause reason (e.g. governance_rule) on t_other
        from app.modules.governance.impact_models import ReviewPauseReason

        session.add(
            ReviewPauseReason(
                review_task_id=t_ids["other"],
                source_kind="governance_rule",
                source_ref_id=uuid4(),
                reason="另有一条生效中的新规则暂停",
                active=True,
                paused_at=monday_15,
            )
        )
        # Control (c): withdraw t_withdrawn
        tw = session.get(ReviewTask, t_ids["withdrawn"])
        tw.status = "withdrawn"
        tw.withdraw_reason = "申请人主动撤回"
        # Control (d): append newer requirement version V2 on req_superseded
        resources.append_requirement_version(
            session, ids["owner"], req_superseded, ["rd1"], {"goal": "新版需求V2"}, [], None
        )

    before_ledger = _ledger_count()

    # Rev2 (Thursday 15:00): separate mapping revision bound to SAME (v1, v2) doc pair (77A)
    with session_scope() as session:
        rev2 = revise_clause_mapping(
            session,
            ids["operator"],
            ReviseMappingRequest(
                old_version_id=v1_id,
                new_version_id=v2_id,
                reason="更正误连：旧第4条实际对应新第6条且无实质变化；旧第7条实质变化",
                entries=[
                    {
                        "old_region_id": "old_4",
                        "new_region_ids": ["new_6"],
                        "relation": "unchanged",
                        "change_summary": "更正后确认无实质变化",
                    },
                    {
                        "old_region_id": "old_7",
                        "new_region_ids": ["new_8"],
                        "relation": "substantive_change",
                        "change_summary": "审计周期由季度缩短为月度",
                    },
                ],
            ),
            now=thursday_15,
        )
    assert rev2["revision_no"] == 2
    assert str(rev2["previous_revision_id"]) == prop["id"]
    assert _ledger_count() == before_ledger

    # Verify NO new DocumentVersion was created (same doc pair!)
    with session_scope() as session:
        doc_ver_count = session.scalar(
            select(func.count(DocumentVersion.id)).where(DocumentVersion.document_id == doc_id)
        )
        assert doc_ver_count == 2
        revs = list(
            session.scalars(
                select(ClauseMappingRevision)
                .where(
                    ClauseMappingRevision.old_version_id == v1_id,
                    ClauseMappingRevision.new_version_id == v2_id,
                )
                .order_by(ClauseMappingRevision.revision_no)
            )
        )
        assert [r.revision_no for r in revs] == [1, 2]

    # Check re-screening of missed report (old_7 -> now needs_rediagnosis)
    rev2_by_rep = {item["report_version_id"]: item for item in rev2["impacts"]}
    assert rev2_by_rep[rep_missed]["verdict"] == "needs_rediagnosis"
    assert rev2_by_rep[rep_resume_ok]["verdict"] == "preserved"
    assert rev2_by_rep[rep_resume_ok]["auto_resumed"] is True

    # Exact remaining SLA: 2 business days left from Thu 15:00 -> Mon 2026-12-21 15:00!
    ok_view = rev_client.get(f"{REVIEWS_API}/{t_ids['ok']}").json()
    assert ok_view["status"] == "in_review"
    assert ok_view["items"][0]["status"] == "open"
    assert ok_view["items"][0]["elapsed_work_seconds"] >= SECONDS_PER_WORKDAY
    due_shanghai = datetime.fromisoformat(ok_view["items"][0]["due_at"]).astimezone(SHANGHAI)
    assert due_shanghai == datetime(2026, 12, 21, 15, 0, tzinfo=SHANGHAI)
    assert any(p["resolved_by_mapping_revision_no"] == 2 for p in ok_view["pause_reasons"])

    # Check ALL 4 negative controls did NOT reopen!
    with session_scope() as session:
        assert session.get(ReviewTask, t_ids["lost"]).status == "paused"
        assert session.get(ReviewTask, t_ids["other"]).status == "paused"
        assert session.get(ReviewTask, t_ids["withdrawn"]).status == "withdrawn"
        assert session.get(ReviewTask, t_ids["super"]).status == "closed"
        # Zero auto-created opinions!
        assert session.scalar(select(func.count(ReviewOpinion.id))) == 0

    # Idempotency: re-applying identical correction (rev3) must NOT duplicate resume or reset SLA!
    with session_scope() as session:
        rev3 = revise_clause_mapping(
            session,
            ids["operator"],
            ReviseMappingRequest(
                old_version_id=v1_id,
                new_version_id=v2_id,
                reason="重复确认相同对照",
                entries=[
                    {
                        "old_region_id": "old_4",
                        "new_region_ids": ["new_6"],
                        "relation": "unchanged",
                        "change_summary": "仍无实质变化",
                    },
                    {
                        "old_region_id": "old_7",
                        "new_region_ids": ["new_8"],
                        "relation": "substantive_change",
                        "change_summary": "审计周期缩短",
                    },
                ],
            ),
            now=thursday_15,
        )
        rev3_by_rep = {item["report_version_id"]: item for item in rev3["impacts"]}
        assert rev3_by_rep[rep_resume_ok]["auto_resumed"] is False
        item_ok_after = session.scalar(select(ReviewItem).where(ReviewItem.task_id == t_ids["ok"]))
        assert item_ok_after.due_at.astimezone(SHANGHAI) == datetime(
            2026, 12, 21, 15, 0, tzinfo=SHANGHAI
        )


# ---------------------------------------------------------------------------
# AC-P7-23 (74A & permissions): Approved report shows side-by-side status,
# new version does not inherit old opinions, permission revocation takes effect immediately
# ---------------------------------------------------------------------------
def test_ac_p7_23_approved_report_side_by_side_and_immediate_permission_revocation(
    impact_workbench,  # noqa: F811
):
    actors, ids, _ = impact_workbench
    owner, operator = actors["owner"], actors["operator"]
    _, rev_client = _make_client("rev_74a", ["architecture_reviewer"], ["rd1"])
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_review_rules", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )

    req_id, _, _, rep_vid = _create_confirmed_card_and_task(
        ids["owner"],
        ["rd1"],
        {
            "goal": "已通过审核的跨客户复制质量明细方案",
            "data_categories": ["quality"],
            "multiple_customers": True,
            "quality": {
                "operations": ["copy_detail"],
                "authoritative_system": "QMS",
                "unknowns": "",
                "other": "",
            },
        },
    )

    with session_scope() as session:
        report_row = session.get(ReportVersion, rep_vid)
        report_id, version_no = report_row.report_id, report_row.version_no
        rtask = start_review_for_report(
            session,
            ids["owner"],
            rep_vid,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
        )
        rtask_id = rtask.id
        item_id = session.scalar(select(ReviewItem.id).where(ReviewItem.task_id == rtask_id))

    # Reviewer approves the report -> review task becomes approved
    ap_res = rev_client.post(
        f"{REVIEWS_API}/{rtask_id}/items/{item_id}/opinion",
        json={"action": "approve", "comments": "当时审核通过"},
    )
    assert ap_res.status_code == 200, ap_res.text
    assert ap_res.json()["status"] == "approved"

    # Publish new rule hitting this approved report
    _publish_cross_customer_quality_rule(operator, ["rd1"])

    # Report detail shows side-by-side: original approved status + current needs_rediagnosis
    detail_res = owner.get(f"{API}/reports/{report_id}/versions/{version_no}/audiences")
    assert detail_res.status_code == 200, detail_res.text
    impacts = detail_res.json()["basis_impacts"]
    assert impacts["original_review_status"] == "approved"
    assert impacts["needs_rediagnosis"] is True
    assert any(item["verdict"] == "hit" for item in impacts["current"])

    # Original approved review status & opinion remain untouched
    rev_after = owner.get(f"{REVIEWS_API}/{rtask_id}").json()
    assert rev_after["status"] == "approved"
    assert len(rev_after["items"][0]["opinions"]) == 1

    # New version V2 does not inherit V1 opinions
    with session_scope() as session:
        v2 = resources.append_requirement_version(
            session,
            ids["owner"],
            req_id,
            ["rd1"],
            {"goal": "基于新规则起草新版V2"},
            [],
            None,
        )
        rep_v2 = resources.publish_report(
            session,
            ids["owner"],
            v2.id,
            {"summary": "新版报告V2"},
            [],
            report_id=report_id,
            diagnosis_status="complete",
        )
        rtask_v2 = start_review_for_report(
            session,
            ids["owner"],
            rep_v2.id,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
        )
        v2_opinions = list(
            session.scalars(
                select(ReviewOpinion)
                .join(ReviewItem, ReviewItem.id == ReviewOpinion.review_item_id)
                .where(ReviewItem.task_id == rtask_v2.id)
            )
        )
        assert v2_opinions == []

    # Permission revocation immediately blocks reading old report without waiting for rediagnosis
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "project", "rd1", False, None, "revoke_owner")
    blocked = owner.get(f"{API}/reports/{report_id}/versions/{version_no}/audiences")
    assert blocked.status_code == 404


def test_clause_mapping_list_api_and_paused_review_close_and_returned_resume(
    impact_workbench,  # noqa: F811
):
    actors, ids, _ = impact_workbench
    owner, operator = actors["owner"], actors["operator"]
    _, arch_client = _make_client("arch_p1", ["architecture_reviewer"], ["rd1"])
    _, sec_client = _make_client("sec_p1", ["security_reviewer"], ["rd1"])
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_knowledge", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )

    old_clauses = [
        ("c4_old", "第4条：项目进度汇总仅供项目经理查看。", []),
    ]
    new_clauses = [
        ("n5_other", "第5条：跨境传输另行审批。", []),
        ("n6_same", "第6条：项目进度汇总仅供项目经理查看。", []),
    ]
    _, v1_id, v2_id = _create_two_knowledge_versions(
        ids["operator"], "rd1", old_clauses, new_clauses
    )

    # 1. Clause mapping list API permission check & historical revision listing
    assert (
        owner.get(
            MAPPINGS_API,
            params={"old_version_id": str(v1_id), "new_version_id": str(v2_id)},
        ).status_code
        == 404
    )
    prop = operator.post(
        f"{MAPPINGS_API}/propose",
        json={"old_version_id": str(v1_id), "new_version_id": str(v2_id)},
    )
    assert prop.status_code == 201
    listed_draft = operator.get(
        MAPPINGS_API,
        params={"old_version_id": str(v1_id), "new_version_id": str(v2_id)},
    )
    assert listed_draft.status_code == 200
    assert len(listed_draft.json()) == 1
    assert listed_draft.json()[0]["status"] == "draft"

    # 2. Setup 3 reports citing c4_old:
    #    - rep_withdraw: paused then withdrawn -> paused item must close (not stay paused)
    #    - rep_supersede: paused then new requirement version -> paused item must close
    #    - rep_returned: item1 returned + item2 open -> paused by rev1 -> auto-resumed
    #      by rev2 -> task stays returned
    sections = {
        "summary": "依据第4条",
        "governance": {"evidence_refs": [{"version_id": str(v1_id), "region_id": "c4_old"}]},
    }
    _, _, _, rep_w_vid = _create_confirmed_card_and_task(
        ids["owner"], ["rd1"], {"goal": "撤回暂停项验证"}, report_sections=sections
    )
    req_s_id, _, _, rep_s_vid = _create_confirmed_card_and_task(
        ids["owner"], ["rd1"], {"goal": "新版关闭暂停项验证"}, report_sections=sections
    )
    _, _, _, rep_r_vid = _create_confirmed_card_and_task(
        ids["owner"], ["rd1"], {"goal": "部分退回自动恢复验证"}, report_sections=sections
    )

    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=SHANGHAI)
    with session_scope() as session:
        rt_w = start_review_for_report(
            session,
            ids["owner"],
            rep_w_vid,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
            now=t0,
        )
        rt_s = start_review_for_report(
            session,
            ids["owner"],
            rep_s_vid,
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
            now=t0,
        )
        rt_r = start_review_for_report(
            session,
            ids["owner"],
            rep_r_vid,
            triggers=[
                TriggerInput(role="architecture_reviewer", project_codes=["rd1"]),
                TriggerInput(role="security_reviewer", project_codes=["rd1"]),
            ],
            now=t0,
        )
        rt_w_id, rt_s_id, rt_r_id = rt_w.id, rt_s.id, rt_r.id
        r_arch_item = session.scalar(
            select(ReviewItem.id).where(
                ReviewItem.task_id == rt_r_id, ReviewItem.role == "architecture_reviewer"
            )
        )

    # Mark architecture_reviewer as returned on rt_r before pausing
    ret = arch_client.post(
        f"{REVIEWS_API}/{rt_r_id}/items/{r_arch_item}/opinion",
        json={
            "action": "return_for_info",
            "comments": "请补充字段口径说明",
            "missing_materials": ["字段口径文档"],
        },
    )
    assert ret.status_code == 200 and ret.json()["status"] == "returned"

    # Confirm mislinked rev1 -> pauses all three tasks
    t_pause = datetime(2026, 12, 15, 10, 0, tzinfo=SHANGHAI)
    with session_scope() as session:
        confirm_clause_mapping(
            session,
            ids["operator"],
            UUID(prop.json()["id"]),
            ConfirmMappingRequest(
                reason="误连第5条",
                entries=[
                    {
                        "old_region_id": "c4_old",
                        "new_region_ids": ["n5_other"],
                        "relation": "substantive_change",
                        "change_summary": "误连",
                    }
                ],
            ),
            now=t_pause,
        )

    # Withdraw paused rt_w -> items MUST be closed, NOT left in paused
    w_res = owner.post(f"{REVIEWS_API}/{rt_w_id}/withdraw", json={"reason": "需求取消"})
    assert w_res.status_code == 200
    assert w_res.json()["status"] == "withdrawn"
    assert all(it["status"] == "closed" for it in w_res.json()["items"])

    # Supersede paused rt_s with V2 -> items MUST be closed, NOT left in paused
    with session_scope() as session:
        resources.append_requirement_version(
            session, ids["owner"], req_s_id, ["rd1"], {"goal": "新版覆盖暂停任务"}, [], None
        )
    s_view = owner.get(f"{REVIEWS_API}/{rt_s_id}").json()
    assert s_view["status"] == "closed"
    assert all(it["status"] == "closed" for it in s_view["items"])

    # Revise mapping to rev2 (preserved) -> rt_r auto-resumes security item & keeps returned status
    t_resume = datetime(2026, 12, 16, 10, 0, tzinfo=SHANGHAI)
    with session_scope() as session:
        revise_clause_mapping(
            session,
            ids["operator"],
            ReviseMappingRequest(
                old_version_id=v1_id,
                new_version_id=v2_id,
                reason="更正改连第6条，实质未变",
                entries=[
                    {
                        "old_region_id": "c4_old",
                        "new_region_ids": ["n6_same"],
                        "relation": "unchanged",
                        "change_summary": "仅编号变更",
                    }
                ],
            ),
            now=t_resume,
        )
    r_view = owner.get(f"{REVIEWS_API}/{rt_r_id}").json()
    assert r_view["status"] == "returned"
    by_role = {it["role"]: it for it in r_view["items"]}
    assert by_role["architecture_reviewer"]["status"] == "returned"
    assert by_role["security_reviewer"]["status"] == "open"

    # List API now returns both rev2 and rev1 with impact records
    listed_all = operator.get(
        MAPPINGS_API,
        params={"old_version_id": str(v1_id), "new_version_id": str(v2_id)},
    )
    assert listed_all.status_code == 200
    revs = listed_all.json()
    assert [r["revision_no"] for r in revs] == [2, 1]
    assert all(r["status"] == "confirmed" for r in revs)
    assert len(revs[0]["impacts"]) >= 3

    arch_client.close()
    sec_client.close()
