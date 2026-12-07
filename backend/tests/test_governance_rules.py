from datetime import date
from uuid import UUID, uuid4

from sqlalchemy import select, text
from test_diagnosis_intake import create, edit
from test_resources import API, PASSWORD, workbench  # noqa: F401

from app.database import session_scope
from app.main import app
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.governance.engine import PublishedRule, evaluate_review_rules, evaluate_risk_rules
from app.modules.governance.schemas import (
    BoundaryExposure,
    EvidenceRef,
    ExtractedFacts,
    QualityAnomalyFact,
    RequiredConditionEvidence,
    RequirementItemRef,
    ReviewRuleConfig,
    RiskFact,
    RiskRuleConfig,
    RuleScope,
    SolutionChangeFact,
    UncoveredMatter,
)
from app.modules.identity import admin
from app.modules.identity.models import AuditLog
from app.modules.resources.models import (
    Report,
    ReportVersion,
    Requirement,
    RequirementVersion,
    ReviewItem,
    ReviewTask,
)

RULES_API = f"{API}/rules"
EVAL_API = f"{API}/governance/evaluate"
TODAY = date(2026, 12, 7)


def _grant_permission(account_id: UUID, permission: str, enabled: bool = True):
    with session_scope() as session:
        admin.set_grant(session, None, account_id, "permission", permission, enabled, None, "test")


def _publish_via_api(client, rule_type: str, payload: dict, samples: list[dict]) -> dict:
    created = client.post(f"{RULES_API}/{rule_type}", json=payload)
    assert created.status_code == 201, created.text
    draft = created.json()
    trial = client.post(
        f"{RULES_API}/{rule_type}/{draft['id']}/trial-run",
        json={"revision": draft["revision"], "samples": samples},
    )
    assert trial.status_code == 200, trial.text
    trial_data = trial.json()
    assert trial_data["status"] == "trial_passed", trial_data
    published = client.post(
        f"{RULES_API}/{rule_type}/{draft['id']}/publish",
        json={"revision": trial_data["revision"], "trial_run_id": trial_data["trial_run_id"]},
    )
    assert published.status_code == 200, published.text
    return published.json()


def test_governance_routes_are_registered():
    paths = app.openapi()["paths"]
    assert "get" in paths[f"{RULES_API}/access"]
    assert {"get", "post"} <= paths[f"{RULES_API}/{{rule_type}}"].keys()
    assert {"get", "patch"} <= paths[f"{RULES_API}/{{rule_type}}/{{rule_id}}"].keys()
    assert "post" in paths[f"{RULES_API}/{{rule_type}}/{{rule_id}}/trial-run"]
    assert "post" in paths[f"{RULES_API}/{{rule_type}}/{{rule_id}}/publish"]
    assert "post" in paths[EVAL_API]


def test_ac_p7_01_rule_lifecycle_validation_permissions_and_traceability(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner, operator = actors["owner"], actors["operator"]

    # Unauthorized accounts receive 404 (no existence leak)
    assert owner.get(f"{RULES_API}/risk").status_code == 404
    assert operator.get(f"{RULES_API}/risk").status_code == 404
    assert operator.get(f"{RULES_API}/review").status_code == 404
    assert operator.get(f"{RULES_API}/access").json() == {
        "publish_risk_rules": False,
        "publish_review_rules": False,
    }

    # Separate permissions: publish_risk_rules does NOT grant publish_review_rules
    _grant_permission(ids["operator"], "publish_risk_rules")
    assert operator.get(f"{RULES_API}/access").json() == {
        "publish_risk_rules": True,
        "publish_review_rules": False,
    }
    assert operator.get(f"{RULES_API}/risk").status_code == 200
    assert operator.get(f"{RULES_API}/review").status_code == 404

    # Cross-origin mutation rejected by require_same_origin
    assert (
        operator.post(
            f"{RULES_API}/risk",
            headers={"Origin": "https://evil.example"},
            json={
                "rule_code": "evil-rule",
                "name": "跨站规则",
                "scope": {"valid_from": "2026-01-01"},
                "config": {
                    "kind": "fact_match",
                    "severity": "high",
                    "fact_key": "export_raw",
                    "trigger_values": ["yes"],
                    "mitigation": "禁止导出",
                    "reason": "csrf check",
                },
            },
        ).status_code
        == 403
    )

    # Backend rejects arbitrary SQL / unknown fields in config
    bad = operator.post(
        f"{RULES_API}/risk",
        json={
            "rule_code": "bad-sql",
            "name": "非法规则",
            "scope": {"valid_from": "2026-01-01"},
            "config": {
                "kind": "fact_match",
                "severity": "high",
                "fact_key": "export_raw",
                "trigger_values": ["yes"],
                "sql": "SELECT * FROM account",
                "mitigation": "无",
                "reason": "attempt sql",
            },
        },
    )
    assert bad.status_code == 422

    # Create draft, edit with optimistic revision, cannot publish before trial
    created = operator.post(
        f"{RULES_API}/risk",
        json={
            "rule_code": "export-control",
            "name": "原始数据导出控制",
            "scope": {"valid_from": "2026-01-01"},
            "config": {
                "kind": "fact_match",
                "severity": "medium",
                "fact_key": "raw_export",
                "trigger_values": ["yes"],
                "mitigation": "改为脱敏汇总导出",
                "reason": "首版发布",
                "authority_ref": {
                    "document_name": "企业数据安全管理规范",
                    "issuing_authority": "信息安全委员会",
                    "version": "v2.0",
                    "clause_ref": "第 4.2 条",
                    "checked_on": "2026-12-01",
                },
            },
        },
    )
    assert created.status_code == 201, created.text
    v1 = created.json()
    assert (v1["version_no"], v1["revision"], v1["status"]) == (1, 1, "draft")

    # Cannot publish before trial
    assert (
        operator.post(
            f"{RULES_API}/risk/{v1['id']}/publish",
            json={"revision": v1["revision"], "trial_run_id": str(uuid4())},
        ).status_code
        == 409
    )

    # Stale revision edit rejected
    assert (
        operator.patch(
            f"{RULES_API}/risk/{v1['id']}",
            json={
                "revision": 99,
                "name": "过时编辑",
                "scope": v1["scope"],
                "config": v1["config"],
            },
        ).status_code
        == 409
    )

    # Valid edit upgrades severity to high
    edited = operator.patch(
        f"{RULES_API}/risk/{v1['id']}",
        json={
            "revision": v1["revision"],
            "name": "原始数据导出控制（修订）",
            "scope": v1["scope"],
            "config": v1["config"] | {"severity": "high"},
        },
    )
    assert edited.status_code == 200, edited.text
    v1 = edited.json()
    assert v1["revision"] == 2

    # Failing trial blocks publish
    failed_trial = operator.post(
        f"{RULES_API}/risk/{v1['id']}/trial-run",
        json={
            "revision": v1["revision"],
            "samples": [
                {
                    "name": "预期低风险但实际高风险",
                    "facts": {
                        "project_codes": ["rd1"],
                        "as_of": "2026-12-07",
                        "risk_facts": [
                            {
                                "fact_key": "raw_export",
                                "value": "yes",
                                "checked": True,
                                "evidence_sufficient": True,
                            }
                        ],
                    },
                    "expected_overall_level": "low",
                }
            ],
        },
    )
    assert failed_trial.status_code == 200
    v1 = failed_trial.json()
    assert v1["status"] == "draft"
    assert v1["latest_trial"]["passed"] is False
    assert (
        operator.post(
            f"{RULES_API}/risk/{v1['id']}/publish",
            json={"revision": v1["revision"], "trial_run_id": v1["trial_run_id"]},
        ).status_code
        == 409
    )

    # Passing trial unlocks publish
    passed_trial = operator.post(
        f"{RULES_API}/risk/{v1['id']}/trial-run",
        json={
            "revision": v1["revision"],
            "samples": [
                {
                    "name": "命中高风险",
                    "facts": {
                        "project_codes": ["rd1"],
                        "as_of": "2026-12-07",
                        "risk_facts": [
                            {
                                "fact_key": "raw_export",
                                "value": "yes",
                                "checked": True,
                                "evidence_sufficient": True,
                            }
                        ],
                    },
                    "expected_overall_level": "high",
                    "expected_triggered": True,
                }
            ],
        },
    )
    assert passed_trial.status_code == 200
    v1 = passed_trial.json()
    assert v1["status"] == "trial_passed"
    assert v1["latest_trial"]["passed"] is True

    published = operator.post(
        f"{RULES_API}/risk/{v1['id']}/publish",
        json={"revision": v1["revision"], "trial_run_id": v1["trial_run_id"]},
    )
    assert published.status_code == 200
    v1_pub = published.json()
    assert v1_pub["status"] == "published"
    assert v1_pub["published_by"] == str(ids["operator"])

    # Published version is immutable
    assert (
        operator.patch(
            f"{RULES_API}/risk/{v1_pub['id']}",
            json={
                "revision": v1_pub["revision"],
                "name": "不可修改",
                "scope": v1_pub["scope"],
                "config": v1_pub["config"],
            },
        ).status_code
        == 409
    )

    # New version supersedes v1 cleanly and records audit log
    v2_pub = _publish_via_api(
        operator,
        "risk",
        {
            "rule_code": "export-control",
            "name": "原始数据导出控制 v2",
            "scope": {"valid_from": "2026-01-01"},
            "config": v1_pub["config"] | {"severity": "medium", "reason": "调整为中风险"},
            "replaces": v1_pub["id"],
        },
        [
            {
                "name": "新版命中中风险",
                "facts": {
                    "project_codes": ["rd1"],
                    "as_of": "2026-12-07",
                    "risk_facts": [
                        {
                            "fact_key": "raw_export",
                            "value": "yes",
                            "checked": True,
                            "evidence_sufficient": True,
                        }
                    ],
                },
                "expected_overall_level": "medium",
            }
        ],
    )
    assert v2_pub["version_no"] == 2
    old_detail = operator.get(f"{RULES_API}/risk/{v1_pub['id']}").json()
    assert old_detail["status"] == "superseded"
    assert old_detail["superseded_by"] == v2_pub["id"]
    with session_scope() as session:
        audits = list(
            session.scalars(
                select(AuditLog).where(AuditLog.action == "governance.risk_rule.publish")
            )
        )
        assert len(audits) == 2


def test_ac_p6_02_zero_hit_summary_and_all_negative_controls():
    risk_rules = [
        PublishedRule(
            id=uuid4(),
            rule_type="risk",
            rule_code=f"check-{i:02d}",
            version_no=1,
            name=f"适用规则 {i}",
            scope=RuleScope(project_codes=["rd1"], valid_from=date(2026, 1, 1)),
            config=RiskRuleConfig(
                kind="fact_match",
                severity="low",
                fact_key=f"fact_{i:02d}",
                trigger_values=["hit"],
                mitigation="整改措施",
                reason="12项适用规则验收",
            ),
        )
        for i in range(1, 13)
    ]
    arch_rule = PublishedRule(
        id=uuid4(),
        rule_type="review",
        rule_code="arch-trigger",
        version_no=1,
        name="IT 架构审核触发",
        scope=RuleScope(project_codes=["rd1"], valid_from=date(2026, 1, 1)),
        config=ReviewRuleConfig(kind="architecture_change_or_gap", reason="改造触发架构审核"),
    )

    def make_facts(**overrides) -> ExtractedFacts:
        base_facts = [
            RiskFact(fact_key=f"fact_{i:02d}", value="ok", checked=True, evidence_sufficient=True)
            for i in range(1, 13)
        ]
        data = {
            "project_codes": ["rd1"],
            "as_of": TODAY,
            "risk_facts": base_facts,
        } | overrides
        return ExtractedFacts.model_validate(data)

    # Positive case: 12 applicable rules, all checked, sufficient evidence, 0 hits
    zero_hit = evaluate_risk_rules(make_facts(), risk_rules, TODAY)
    assert zero_hit.overall_status == "no_risk_found"
    assert zero_hit.overall_level is None
    assert zero_hit.assessment_complete is True
    assert zero_hit.zero_hit_summary == "本次检查未发现风险项，已检查 12 项适用规则"
    assert len(zero_hit.items) == 12
    assert all(item.rule_version == 1 and item.status == "no_risk" for item in zero_hit.items)

    # Negative 1: last rule not yet checked
    facts_unchecked = make_facts()
    facts_unchecked.risk_facts[-1].checked = False
    r1 = evaluate_risk_rules(facts_unchecked, risk_rules, TODAY)
    assert r1.zero_hit_summary is None
    assert r1.overall_status == "incomplete"
    assert r1.checked_rule_count == 11

    # Negative 2: last rule missing necessary evidence
    facts_missing = make_facts()
    facts_missing.risk_facts[-1].evidence_sufficient = False
    facts_missing.risk_facts[-1].missing_evidence = ["缺少制度条款原文"]
    r2 = evaluate_risk_rules(facts_missing, risk_rules, TODAY)
    assert r2.zero_hit_summary is None
    assert r2.overall_status == "pending"
    assert r2.overall_level is None

    # Negative 3: no applicable rules
    r3 = evaluate_risk_rules(make_facts(risk_facts=[]), [], TODAY)
    assert r3.zero_hit_summary is None
    assert r3.overall_status == "no_applicable_rules"
    assert r3.overall_level is None

    # Negative 4: hits 1 low risk
    facts_low = make_facts()
    facts_low.risk_facts[-1].value = "hit"
    r4 = evaluate_risk_rules(facts_low, risk_rules, TODAY)
    assert r4.zero_hit_summary is None
    assert r4.overall_status == "assessed"
    assert r4.overall_level == "low"

    # Case 5: zero-hit risk check + adaptation triggers IT architecture review simultaneously
    facts_adapt = make_facts(
        solution_change=SolutionChangeFact(delivery_mode="adapt", required_conditions=[])
    )
    risk_zero = evaluate_risk_rules(facts_adapt, risk_rules, TODAY)
    review_arch = evaluate_review_rules(facts_adapt, risk_zero, [arch_rule], TODAY)
    assert risk_zero.zero_hit_summary == "本次检查未发现风险项，已检查 12 项适用规则"
    assert review_arch.review_required is True
    assert [item.role for item in review_arch.triggered_roles] == ["architecture_reviewer"]


def test_ac_p7_05_risk_grading_highest_level_incomplete_and_all_pending():
    rules = [
        PublishedRule(
            id=uuid4(),
            rule_type="risk",
            rule_code="r-high",
            version_no=1,
            name="高风险规则",
            scope=RuleScope(valid_from=date(2026, 1, 1)),
            config=RiskRuleConfig(
                kind="fact_match",
                severity="high",
                fact_key="f_high",
                trigger_values=["hit"],
                mitigation="立即整改",
                reason="高风险",
            ),
        ),
        PublishedRule(
            id=uuid4(),
            rule_type="risk",
            rule_code="r-med",
            version_no=1,
            name="中风险规则",
            scope=RuleScope(valid_from=date(2026, 1, 1)),
            config=RiskRuleConfig(
                kind="fact_match",
                severity="medium",
                fact_key="f_med",
                trigger_values=["hit"],
                mitigation="限期整改",
                reason="中风险",
            ),
        ),
    ]

    # Mixed: medium hit + pending (insufficient evidence) + rule_uncovered -> medium + incomplete
    facts_mixed = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        risk_facts=[
            RiskFact(
                fact_key="f_high",
                value="unknown",
                checked=True,
                evidence_sufficient=False,
                missing_evidence=["缺少隔离条款"],
            ),
            RiskFact(fact_key="f_med", value="hit", checked=True, evidence_sufficient=True),
        ],
        uncovered_matters=[UncoveredMatter(title="新型外部共享接口", explanation="无现行规则覆盖")],
    )
    res_mixed = evaluate_risk_rules(facts_mixed, rules, TODAY)
    assert res_mixed.overall_level == "medium"
    assert res_mixed.overall_status == "incomplete"
    assert res_mixed.assessment_complete is False
    assert res_mixed.pending_count == 2
    assert any(item.pending_reason == "rule_uncovered" for item in res_mixed.items)

    # All pending -> NO risk level generated (never low!)
    facts_all_pending = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        risk_facts=[
            RiskFact(
                fact_key="f_high",
                value="",
                checked=True,
                evidence_sufficient=False,
                missing_evidence=["证据不足"],
            ),
            RiskFact(
                fact_key="f_med",
                value="",
                checked=True,
                evidence_sufficient=False,
                missing_evidence=["证据不足"],
            ),
        ],
    )
    res_pending = evaluate_risk_rules(facts_all_pending, rules, TODAY)
    assert res_pending.overall_status == "pending"
    assert res_pending.overall_level is None
    assert res_pending.assessment_complete is False


def test_ac_p7_09_architecture_review_trigger_and_independence():
    arch_rule = PublishedRule(
        id=uuid4(),
        rule_type="review",
        rule_code="arch-rule",
        version_no=1,
        name="IT 架构审核规则",
        scope=RuleScope(valid_from=date(2026, 1, 1)),
        config=ReviewRuleConfig(kind="architecture_change_or_gap", reason="FR-07 IT 架构触发"),
    )
    sec_rule = PublishedRule(
        id=uuid4(),
        rule_type="review",
        rule_code="sec-rule",
        version_no=1,
        name="安全合规审核规则",
        scope=RuleScope(valid_from=date(2026, 1, 1)),
        config=ReviewRuleConfig(kind="security_scope_check", reason="独立安全审核"),
    )
    ev = EvidenceRef(
        evidence_no="E1", label="进度看板能力说明 v1.2", excerpt="支持项目级进度汇总与权限过滤"
    )
    req_items = [
        RequirementItemRef(
            number="R1", text="按项目展示进度汇总", priority="required", assets=["milestone"]
        )
    ]

    # Case 1: direct reuse, all required conditions covered by reviewed docs -> NO IT arch review
    facts_reuse = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        requirement_items=req_items,
        solution_change=SolutionChangeFact(
            delivery_mode="direct_reuse",
            target_system="progress_board",
            target_version="v1.2",
            required_conditions=[
                RequiredConditionEvidence(
                    number="R1",
                    label="按项目展示进度汇总",
                    covered=True,
                    reviewed=True,
                    evidence_refs=[ev],
                )
            ],
        ),
        # Independent security review still triggers even when IT arch does not!
        boundary_exposures=[
            BoundaryExposure(
                scope_kind="cross_project",
                audience="研发成员",
                authorized_scope="rd1",
                proposed_exposure="跨项目明细",
                authorization_status="authorization_evidence_missing",
                missing_evidence=["缺少跨项目授权制度"],
            )
        ],
    )
    risk = evaluate_risk_rules(facts_reuse, [], TODAY)
    rev_reuse = evaluate_review_rules(facts_reuse, risk, [arch_rule, sec_rule], TODAY)
    roles_reuse = [item.role for item in rev_reuse.triggered_roles]
    assert "architecture_reviewer" not in roles_reuse
    assert "security_reviewer" in roles_reuse

    # Case 2/3/4: adapt (new interface), combine, build -> all trigger IT arch review
    for mode in ("adapt", "combine", "build"):
        facts_change = ExtractedFacts(
            project_codes=["rd1"],
            as_of=TODAY,
            requirement_items=req_items,
            solution_change=SolutionChangeFact(
                delivery_mode=mode,
                required_conditions=[
                    RequiredConditionEvidence(
                        number="R1",
                        label="进度汇总",
                        covered=True,
                        reviewed=True,
                        evidence_refs=[ev],
                    )
                ],
            ),
        )
        rev = evaluate_review_rules(facts_change, risk, [arch_rule], TODAY)
        assert [item.role for item in rev.triggered_roles] == ["architecture_reviewer"]

    # Case 5: missing capability evidence for target version -> triggers IT arch review & gaps
    facts_gap = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        requirement_items=req_items,
        solution_change=SolutionChangeFact(
            delivery_mode="direct_reuse",
            target_system="progress_board",
            target_version="v2.0",
            required_conditions=[
                RequiredConditionEvidence(
                    number="R1",
                    label="按项目展示进度汇总",
                    covered=False,
                    reviewed=False,
                    gap="目标版本 v2.0 缺少已审核的项目级权限过滤证明",
                )
            ],
        ),
    )
    rev_gap = evaluate_review_rules(facts_gap, risk, [arch_rule], TODAY)
    assert [item.role for item in rev_gap.triggered_roles] == ["architecture_reviewer"]
    assert any("v2.0" in gap for gap in rev_gap.triggered_roles[0].gaps)


def test_ac_p7_10_11_12_cross_customer_and_same_customer_identifiability():
    ident_rule = PublishedRule(
        id=uuid4(),
        rule_type="risk",
        rule_code="identifiability",
        version_no=1,
        name="跨边界越权可识别性定级",
        scope=RuleScope(valid_from=date(2026, 1, 1)),
        config=RiskRuleConfig(
            kind="cross_boundary_identifiability",
            boundary="any",
            mitigation="限制筛选维度或收窄至授权范围，提交安全合规审核",
            reason="FR-07 跨客户与同客户跨项目可识别性规则",
        ),
    )
    sec_rule = PublishedRule(
        id=uuid4(),
        rule_type="review",
        rule_code="sec-scope",
        version_no=1,
        name="安全合规审核触发",
        scope=RuleScope(valid_from=date(2026, 1, 1)),
        config=ReviewRuleConfig(kind="security_scope_check", reason="FR-07 越权或依据不足必审"),
    )
    arch_rule = PublishedRule(
        id=uuid4(),
        rule_type="review",
        rule_code="arch-check",
        version_no=1,
        name="架构独立检查",
        scope=RuleScope(valid_from=date(2026, 1, 1)),
        config=ReviewRuleConfig(kind="architecture_change_or_gap", reason="验证其他规则继续执行"),
    )

    # AC-P7-10 Case 1: authorized summary -> security rule does NOT trigger, other rules still run
    facts_auth = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        boundary_exposures=[
            BoundaryExposure(
                scope_kind="cross_customer",
                audience="事业部总监",
                authorized_scope="授权查看跨客户汇总",
                proposed_exposure="跨客户整体汇总看板",
                authorization_status="authorized_within_scope",
                evidence_refs=[EvidenceRef(evidence_no="P1", label="跨客户汇总授权制度 v1")],
            )
        ],
        solution_change=SolutionChangeFact(delivery_mode="adapt"),
    )
    risk_auth = evaluate_risk_rules(facts_auth, [ident_rule], TODAY)
    rev_auth = evaluate_review_rules(facts_auth, risk_auth, [sec_rule, arch_rule], TODAY)
    assert risk_auth.overall_status == "no_risk_found"
    assert [item.role for item in rev_auth.triggered_roles] == ["architecture_reviewer"]

    # AC-P7-10 Case 3: missing customer isolation evidence -> triggers security review + lists gaps
    facts_missing_iso = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        boundary_exposures=[
            BoundaryExposure(
                scope_kind="cross_customer",
                audience="研发经理",
                authorized_scope="rd1",
                proposed_exposure="跨客户看板",
                authorization_status="authorization_evidence_missing",
                missing_evidence=["缺少客户隔离条件证明"],
            )
        ],
    )
    risk_iso = evaluate_risk_rules(facts_missing_iso, [ident_rule], TODAY)
    rev_iso = evaluate_review_rules(facts_missing_iso, risk_iso, [sec_rule], TODAY)
    assert risk_iso.overall_status == "pending" and risk_iso.overall_level is None
    assert [item.role for item in rev_iso.triggered_roles] == ["security_reviewer"]
    assert "缺少客户隔离条件证明" in rev_iso.triggered_roles[0].gaps

    # AC-P7-11 (cross_customer) & AC-P7-12 (same-customer cross_project): identical 3 outcomes!
    for scope_kind, audience, auth_scope, proposed in (
        ("cross_customer", "客户 C01 经理", "仅客户 C01", "全公司跨客户整体准时交付率"),
        (
            "cross_project",
            "客户 C01 甲项目经理",
            "客户 C01 甲项目",
            "客户 C01 甲乙两项目准时交付率（可推断乙项目延期）",
        ),
    ):
        # 1. Fully verified non-identifiable summary -> medium risk + security review
        f_med = ExtractedFacts(
            project_codes=["rd1"],
            as_of=TODAY,
            boundary_exposures=[
                BoundaryExposure(
                    scope_kind=scope_kind,
                    audience=audience,
                    authorized_scope=auth_scope,
                    proposed_exposure=proposed,
                    authorization_status="exceeds_authorization",
                    summary_only_label=True,
                    definition_verified=True,
                    filter_drilldown_verified=True,
                    combinable_info_verified=True,
                    can_identify_individual=False,
                )
            ],
        )
        r_med = evaluate_risk_rules(f_med, [ident_rule], TODAY)
        rv_med = evaluate_review_rules(f_med, r_med, [sec_rule], TODAY)
        assert r_med.overall_level == "medium"
        assert "拟议暴露" in (r_med.items[0].exposure_disclaimer or "")
        assert [item.role for item in rv_med.triggered_roles] == ["security_reviewer"]

        # 2. Filter leaves 1 identifiable customer/project -> high risk + security review
        f_high = ExtractedFacts(
            project_codes=["rd1"],
            as_of=TODAY,
            boundary_exposures=[
                BoundaryExposure(
                    scope_kind=scope_kind,
                    audience=audience,
                    authorized_scope=auth_scope,
                    proposed_exposure=proposed,
                    authorization_status="exceeds_authorization",
                    summary_only_label=True,
                    can_identify_individual=True,
                )
            ],
        )
        r_high = evaluate_risk_rules(f_high, [ident_rule], TODAY)
        rv_high = evaluate_review_rules(f_high, r_high, [sec_rule], TODAY)
        assert r_high.overall_level == "high"
        assert [item.role for item in rv_high.triggered_roles] == ["security_reviewer"]

        # 3. Screenshot / summary label only, filters unknown -> pending + security review
        f_pend = ExtractedFacts(
            project_codes=["rd1"],
            as_of=TODAY,
            boundary_exposures=[
                BoundaryExposure(
                    scope_kind=scope_kind,
                    audience=audience,
                    authorized_scope=auth_scope,
                    proposed_exposure=proposed,
                    authorization_status="exceeds_authorization",
                    summary_only_label=True,
                    definition_verified=False,
                    filter_drilldown_verified=False,
                    combinable_info_verified=False,
                    can_identify_individual=None,
                    missing_evidence=["仅提供看板截图，筛选与下钻能力未知"],
                )
            ],
        )
        r_pend = evaluate_risk_rules(f_pend, [ident_rule], TODAY)
        rv_pend = evaluate_review_rules(f_pend, r_pend, [sec_rule], TODAY)
        assert r_pend.overall_status == "pending"
        assert r_pend.overall_level is None
        assert r_pend.items[0].pending_reason == "identifiability_unknown"
        assert any("汇总" in m for m in r_pend.items[0].missing_evidence)
        assert [item.role for item in rv_pend.triggered_roles] == ["security_reviewer"]


def test_ac_p7_13_dq_anomaly_impact_mapping_and_no_risk_level():
    dq_rule = PublishedRule(
        id=uuid4(),
        rule_type="review",
        rule_code="dq-impact",
        version_no=1,
        name="数据质量异常影响映射",
        scope=RuleScope(valid_from=date(2026, 1, 1)),
        config=ReviewRuleConfig(kind="dq_required_impact", reason="T-09/T-10"),
    )
    arch_rule = PublishedRule(
        id=uuid4(),
        rule_type="review",
        rule_code="arch-other",
        version_no=1,
        name="其他审核规则继续执行",
        scope=RuleScope(valid_from=date(2026, 1, 1)),
        config=ReviewRuleConfig(kind="architecture_change_or_gap", reason="验证并行规则"),
    )
    risk = evaluate_risk_rules(ExtractedFacts(project_codes=["rd1"], as_of=TODAY), [], TODAY)

    # Case 1: anomaly hits required item -> affects_required + data_owner, risk_level=None
    f_req = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        requirement_items=[
            RequirementItemRef(
                number="R1", priority="required", assets=["milestone.first_commitment_date"]
            ),
            RequirementItemRef(number="R2", priority="negotiable", assets=["milestone.owner_ref"]),
        ],
        quality_anomalies=[
            QualityAnomalyFact(
                asset="milestone",
                rule_id="required_planned",
                fields=["first_commitment_date"],
                anomaly_count=12,
                project_codes=["rd1"],
            )
        ],
    )
    rev_req = evaluate_review_rules(f_req, risk, [dq_rule], TODAY)
    assert rev_req.dq_impacts[0].impact == "affects_required"
    assert rev_req.dq_impacts[0].triggers_data_owner is True
    assert rev_req.dq_impacts[0].risk_level is None
    assert [r.role for r in rev_req.triggered_roles] == ["data_owner"]

    # Case 2: required item has no asset/field list -> impact_unknown -> triggers data_owner
    f_unk = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        requirement_items=[
            RequirementItemRef(number="R1", priority="required", assets=[]),
        ],
        quality_anomalies=[
            QualityAnomalyFact(
                asset="milestone",
                rule_id="unique",
                fields=["milestone_no"],
                anomaly_count=5,
                project_codes=["rd1"],
            )
        ],
    )
    rev_unk = evaluate_review_rules(f_unk, risk, [dq_rule], TODAY)
    assert rev_unk.dq_impacts[0].impact == "impact_unknown"
    assert rev_unk.dq_impacts[0].triggers_data_owner is True
    assert [r.role for r in rev_unk.triggered_roles] == ["data_owner"]

    # Case 3: anomaly ONLY hits negotiable item -> does_not_affect_required -> no trigger,
    # still recorded in dq_impacts, and other review rules still execute!
    f_neg = ExtractedFacts(
        project_codes=["rd1"],
        as_of=TODAY,
        requirement_items=[
            RequirementItemRef(
                number="R1", priority="required", assets=["milestone.first_commitment_date"]
            ),
            RequirementItemRef(number="R2", priority="negotiable", assets=["milestone.owner_ref"]),
        ],
        quality_anomalies=[
            QualityAnomalyFact(
                asset="milestone",
                rule_id="owner_check",
                fields=["owner_ref"],
                anomaly_count=3,
                project_codes=["rd1"],
            )
        ],
        solution_change=SolutionChangeFact(delivery_mode="combine"),
    )
    rev_neg = evaluate_review_rules(f_neg, risk, [dq_rule, arch_rule], TODAY)
    assert rev_neg.dq_impacts[0].impact == "does_not_affect_required"
    assert rev_neg.dq_impacts[0].triggers_data_owner is False
    assert rev_neg.dq_impacts[0].risk_level is None
    assert [r.role for r in rev_neg.triggered_roles] == ["architecture_reviewer"]


def test_ac_p7_06_dynamic_assignment_catalog_owner_workload_and_independence(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner, operator = actors["owner"], actors["operator"]
    _grant_permission(ids["operator"], "publish_review_rules")
    _grant_permission(ids["operator"], "publish_risk_rules")

    # Seed reviewers & asset_catalog owner + open review todo to verify workload tie-breaking (T-15)
    with session_scope() as session:

        def make_user(username: str, roles: list[str], projects: list[str]) -> UUID:
            acc = admin.create_account(
                session, username, PASSWORD, actor=None, action="account.fixture", reason="m07-b1"
            )
            acc.must_change_password = False
            for role in roles:
                admin.set_grant(session, None, acc.id, "role", role, True, None, "test")
            for proj in projects:
                admin.set_grant(session, None, acc.id, "project", proj, True, "read", "test")
            return acc.id

        arch_busy = make_user("arch_a", ["architecture_reviewer"], ["rd1"])
        arch_free = make_user("arch_b", ["architecture_reviewer"], ["rd1"])
        sec_only = make_user("sec_1", ["security_reviewer"], ["rd1"])
        dual_owner = make_user("data_dual", ["data_owner", "security_reviewer"], ["rd1"])
        # Register asset_catalog owner for milestone -> data_dual
        session.execute(
            text(
                """
                INSERT INTO asset_catalog
                    (asset_code, dictionary_version, label, owner_ref, definition)
                VALUES ('milestone', 'v1', '里程碑与交付', 'data_dual', '{}'::jsonb)
                """
            )
        )
        # Create an open ReviewItem for arch_a so arch_b (0 todos) beats arch_a (1 todo)
        req = Requirement(owner_id=ids["owner"])
        session.add(req)
        session.flush()
        rv = RequirementVersion(
            requirement_id=req.id,
            version_no=1,
            project_codes=["rd1"],
            fields={},
            confirmed_by=ids["owner"],
        )
        session.add(rv)
        session.flush()
        rep = Report(requirement_id=req.id)
        session.add(rep)
        session.flush()
        rep_v = ReportVersion(
            report_id=rep.id,
            version_no=1,
            requirement_version_id=rv.id,
            sections={},
            diagnosis_status="complete",
        )
        session.add(rep_v)
        session.flush()
        rt = ReviewTask(report_version_id=rep_v.id)
        session.add(rt)
        session.flush()
        session.add(ReviewItem(task_id=rt.id, role="architecture_reviewer", assignee_id=arch_busy))

    # Publish all three review rules
    for code, kind in (
        ("arch-r", "architecture_change_or_gap"),
        ("sec-r", "security_scope_check"),
        ("dq-r", "dq_required_impact"),
    ):
        _publish_via_api(
            operator,
            "review",
            {
                "rule_code": code,
                "name": code,
                "scope": {"valid_from": "2026-01-01"},
                "config": {"kind": kind, "reason": "T-15 验收"},
            },
            [{"name": "基础样本", "facts": {"project_codes": ["rd1"], "as_of": "2026-12-07"}}],
        )

    # Outsider without rd1 access gets 404 on /governance/evaluate
    eval_payload = {
        "facts": {
            "project_codes": ["rd1"],
            "as_of": "2026-12-07",
            "requirement_items": [
                {
                    "number": "R1",
                    "priority": "required",
                    "assets": ["milestone.first_commitment_date"],
                }
            ],
            "solution_change": {"delivery_mode": "adapt", "required_conditions": []},
            "boundary_exposures": [
                {
                    "scope_kind": "cross_project",
                    "audience": "研发组",
                    "authorized_scope": "rd1",
                    "proposed_exposure": "跨项目明细",
                    "authorization_status": "exceeds_authorization",
                    "can_identify_individual": True,
                }
            ],
            "quality_anomalies": [
                {
                    "asset": "milestone",
                    "rule_id": "required_planned",
                    "fields": ["first_commitment_date"],
                    "anomaly_count": 4,
                    "project_codes": ["rd1"],
                }
            ],
        }
    }
    assert actors["outsider"].post(EVAL_API, json=eval_payload).status_code == 404

    # Owner evaluates -> arch_b (fewest open todos), data_dual (catalog owner), sec_1 (independent!)
    resp = owner.post(EVAL_API, json=eval_payload)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    by_role = {item["role"]: item for item in result["review"]["triggered_roles"]}
    assert by_role["architecture_reviewer"]["suggested_assignee"]["username"] == "arch_b"
    assert by_role["architecture_reviewer"]["suggested_assignee"]["open_todo_count"] == 0
    assert by_role["data_owner"]["suggested_assignee"]["username"] == "data_dual"
    assert by_role["data_owner"]["suggested_assignee"]["source"] == "asset_catalog_owner"
    assert by_role["security_reviewer"]["suggested_assignee"]["username"] == "sec_1"
    assert result["review"]["review_status"] == "pending_review"
    assert len({item["suggested_assignee"]["account_id"] for item in by_role.values()}) == 3

    # Revoke sec_1 -> data_dual is already data_owner so security_reviewer stays unassigned
    with session_scope() as session:
        admin.set_grant(
            session, None, sec_only, "role", "security_reviewer", False, None, "remove sec_1"
        )
    resp2 = owner.post(EVAL_API, json=eval_payload)
    assert resp2.status_code == 200
    by_role2 = {item["role"]: item for item in resp2.json()["review"]["triggered_roles"]}
    assert by_role2["data_owner"]["suggested_assignee"]["username"] == "data_dual"
    assert by_role2["security_reviewer"]["assignment_status"] == "unassigned"
    assert "独立审核人选" in by_role2["security_reviewer"]["unassigned_reason"]
    assert resp2.json()["review"]["review_status"] == "pending_assignment"

    # Verify triggering review did NOT grant owner access to prod1 (AC-P7-10/13 invariant)
    assert owner.post(EVAL_API, json={"facts": {"project_codes": ["prod1"]}}).status_code == 404
    assert arch_free != arch_busy and dual_owner != sec_only


def test_diagnosis_execution_attaches_governance_section_to_report(workbench, monkeypatch):  # noqa: F811
    actors, ids, _ = workbench
    owner, operator = actors["owner"], actors["operator"]
    _grant_permission(ids["operator"], "publish_risk_rules")
    _grant_permission(ids["operator"], "publish_review_rules")

    _publish_via_api(
        operator,
        "risk",
        {
            "rule_code": "ident-e2e",
            "name": "跨边界识别性",
            "scope": {"valid_from": "2026-01-01"},
            "config": {
                "kind": "cross_boundary_identifiability",
                "boundary": "any",
                "mitigation": "收窄访问范围",
                "reason": "e2e",
            },
        },
        [{"name": "无越权样本", "facts": {"project_codes": ["rd1"], "as_of": "2026-12-07"}}],
    )
    _publish_via_api(
        operator,
        "review",
        {
            "rule_code": "arch-e2e",
            "name": "架构触发",
            "scope": {"valid_from": "2026-01-01"},
            "config": {"kind": "architecture_change_or_gap", "reason": "e2e"},
        },
        [{"name": "直接复用", "facts": {"project_codes": ["rd1"], "as_of": "2026-12-07"}}],
    )

    url, draft = create(owner, text="诊断 rd1 里程碑看板")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="研发团队",
        expected_outputs=["reuse", "risks"],
        items=[{"text": "展示项目进度汇总", "priority": "negotiable"}],
    )
    confirm = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert confirm.status_code == 201, confirm.text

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
    assert len(reports) == 1
    rep = reports[0]
    detail = owner.get(f"{API}/reports/{rep['report_id']}/versions/{rep['version_no']}/audiences")
    assert detail.status_code == 200, detail.text
    gov = detail.json()["governance"]
    assert gov["risk"]["overall_status"] == "no_risk_found"
    assert gov["risk"]["zero_hit_summary"] == "本次检查未发现风险项，已检查 1 项适用规则"
    assert len(gov["rule_versions_used"]) == 2
    # Outsider cannot read report or its governance section
    assert (
        actors["outsider"]
        .get(f"{API}/reports/{rep['report_id']}/versions/{rep['version_no']}/audiences")
        .status_code
        == 404
    )
