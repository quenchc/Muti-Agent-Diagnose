from datetime import date
from uuid import UUID

import pytest
from test_agent_decisions import observation
from test_data_batches import data_workspace, register  # noqa: F401
from test_diagnosis_intake import create, edit
from test_m07_b3_reviews import REVIEWS_API, _make_client, _make_report
from test_resources import API, publish, workbench  # noqa: F401

from app.database import session_scope
from app.modules.assets.batch_store import set_current_batch
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.agent_contracts import CONFIG_KEY, REVISION_GRAPH, STATE_KEY
from app.modules.diagnosis.collaboration import answer
from app.modules.diagnosis.domain_agents import DomainRun
from app.modules.diagnosis.execution import SolutionRun, _asset_calls
from app.modules.diagnosis.execution_types import AssetRef, ToolResult, ToolScope
from app.modules.diagnosis.lookup import PolicyFinding, SourceProof, policy_targets
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.diagnosis.progress import ClauseRef
from app.modules.diagnosis.solution_fit import validate_snapshot
from app.modules.governance.engine import PublishedRule, evaluate_review_rules, evaluate_risk_rules
from app.modules.governance.schemas import ReviewRuleConfig, RuleScope
from tools.b0 import request, uid


@pytest.mark.parametrize("scope,blocked", [("研发复盘", False), ("不得跨项目查看", True)])
def test_single_capability_preserves_limits(scope, blocked):
    from app.modules.diagnosis.domain_agents import RISK_PENDING
    from app.modules.diagnosis.revisions import RevisionBoard, RevisionRun
    from app.modules.diagnosis.schemas import Card, Item

    req = request("D01", {"required": False})
    req.card = Card(
        project_codes=["rd1"],
        scope_text=scope,
        expected_outputs=["reuse"],
        items=[Item(text="系统集成", priority="required")],
    )

    def invoke(expert, call):
        assert expert == "compliance"
        return ToolResult(status="no_result", scope=ToolScope(project_codes=["rd1"]))

    domains = DomainRun(
        SolutionRun(req, lambda call: observation(req), None), _asset_calls(req.card), invoke, 8
    )
    board = RevisionBoard(task_id=req.task_id, requirement_version_id=req.requirement_version_id)
    run = RevisionRun(domains, board, {})
    for _ in range(8):
        if run.run():
            board.domain.gaps.append(RISK_PENDING)
            run.record_review()
        if board.phase == "done":
            break
    assert board.phase == "done"
    assert RISK_PENDING in board.domain.gaps
    fit = run.single_diagnosis(None).solution_fit
    assert bool(fit.recommendations) is not blocked
    assert RISK_PENDING in fit.pending_checks
    assert not fit.candidates["bi"].direct_reuse
    validate_snapshot(fit)


@pytest.mark.parametrize(
    "status,scope,allowed",
    [
        ("insufficient", "研发复盘", True),
        ("forbidden", "研发复盘", False),
        ("insufficient", "仅限内部查看", False),
    ],
)
def test_technical_suggestion_never_authorizes_data(status, scope, allowed):
    from app.modules.diagnosis.domain_agents import RISK_PENDING
    from app.modules.diagnosis.revisions import RevisionBoard, RevisionRun
    from app.modules.diagnosis.schemas import Card, Item

    req = request("D01", {"required": False})
    req.card = Card(
        project_codes=["rd1"],
        scope_text=scope,
        expected_outputs=["reuse"],
        data_categories=["milestone"],
        items=[Item(text="系统集成", priority="required")],
    )

    def invoke(expert, call):
        state = {"metadata": status, "catalog": "no_result", "knowledge": "ok"}[call.tool]
        return ToolResult(status=state, scope=ToolScope(project_codes=["rd1"]))

    domains = DomainRun(
        SolutionRun(req, lambda call: observation(req), None), _asset_calls(req.card), invoke, 8
    )
    board = RevisionBoard(task_id=req.task_id, requirement_version_id=req.requirement_version_id)
    run = RevisionRun(domains, board, {})
    for _ in range(8):
        if run.run():
            board.domain.gaps.append(RISK_PENDING)
            run.record_review()
        if board.phase == "done":
            break
    fit = run.single_diagnosis(None).solution_fit
    assert bool(fit.recommendations) is allowed
    assert fit.pending_checks and not fit.candidates["bi"].direct_reuse
    assert board.domain.gaps and not board.fit.recommendations
    validate_snapshot(fit)
    if allowed:
        assert fit.recommendations[0].technical_only
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from app.modules.evaluation.adapters import capture_report

        result = run.single_diagnosis(None)
        report = SimpleNamespace(
            sections=result.report_sections(),
            id=uid("report"),
            created_at=datetime.now(UTC),
            requirement_version_id=req.requirement_version_id,
        )
        captured = capture_report(report, result, state="incomplete_evidence", behavior="partial")
        assert "asset:bi" in captured.conclusions
        assert captured.behavior == "partial"
        fit.recommendations[0].technical_only = False
        with pytest.raises(ValueError):
            validate_snapshot(fit)


def scripted_domains(req, case, calls, mutate=None):
    card = req.card

    def invoke(expert, call, target=None):
        calls.append(call.tool)
        if expert == "solutions":
            return observation(req, conflict=case == "D06")
        scope = ToolScope(project_codes=card.project_codes, data_batch_id=card.batch_id)
        refs = []
        data = {}
        status = "ok"
        if expert == "compliance":
            ref = ClauseRef(version_id=uid(call.query), region_id="r1")
            refs = [ref]
            data["policies"] = [
                PolicyFinding(
                    key=t.key,
                    scope=t.scope,
                    status="verified",
                    value="按项目隔离，允许项目级聚合",
                    proofs=[SourceProof(document_id=uid("policy"), ref=ref)],
                ).model_dump(mode="json")
                for t in policy_targets(card)
            ]
        else:
            scope.asset = "milestone"
            scope.asset_version = "ms-v1"
            refs = [
                AssetRef(asset="milestone", asset_version="ms-v1", project_code=p)
                for p in card.project_codes
            ]
            if call.tool == "metadata":
                data = dict(restricted=case != "D06")
            if call.tool == "mapping":
                missing = 2 if case == "D10" else 0
                status = "insufficient" if missing else "ok"
                data = dict(
                    required=25, matched=25 - missing, missing=missing, mapping_version="map-v1"
                )
                refs.extend(
                    AssetRef(asset="source_project_mapping", asset_version="map-v1", project_code=p)
                    for p in card.project_codes
                )
            if call.tool == "aggregate":
                data = dict(grain="project", metric="delivery", coverage_batch_id="delivery1")
                if case == "D05":
                    status, refs, data = "forbidden", [], {}
            if call.tool == "statistics":
                data = dict(
                    coverage_batch_id="delivery1",
                    period=dict(start="2026-07-01", end="2026-09-30"),
                    projects={
                        p: dict(coverage_state="verified", full_period=dict(rate_percent=90))
                        for p in card.project_codes
                    },
                )
        result = ToolResult(status=status, scope=scope, evidence_refs=refs, data=data)
        if mutate:
            mutate(call, result)
        return result

    return DomainRun(
        SolutionRun(req, lambda call: invoke("solutions", call)),
        _asset_calls(card, all_projects=True),
        invoke,
        8,
    )


def scenario(case, mutate=None, *, request_mapping=False):
    from app.modules.diagnosis.revisions import RevisionBoard, RevisionRun

    req = request(case, {"required": case == "D08"})
    card = req.card
    calls = []
    domains = scripted_domains(req, case, calls, mutate)
    board = RevisionBoard(task_id=req.task_id, requirement_version_id=req.requirement_version_id)
    for _ in range(15):
        run = RevisionRun(domains, board, {})
        outcome = run.run()
        if request_mapping and board.phase == "route" and outcome is not None:
            run.request_mapping(outcome.diagnosis)
        if outcome:
            facts = run.governance_facts(None, card, outcome.diagnosis)
            today = date(2026, 12, 19)
            rules = [
                PublishedRule(
                    id=uid("arch"),
                    rule_type="review",
                    rule_code="arch",
                    version_no=1,
                    name="交付方式待确认",
                    scope=RuleScope(valid_from=date(2026, 1, 1)),
                    config=ReviewRuleConfig(
                        kind="architecture_change_or_gap",
                        reason="交付方式待确认",
                    ),
                )
            ]
            risk = evaluate_risk_rules(facts, rules, today)
            review = evaluate_review_rules(facts, risk, rules, today)
            board.domain.review_roles = [r.role for r in review.triggered_roles]
            board.domain.risk_level = risk.overall_level
            run.record_review()
        board = RevisionBoard.model_validate_json(board.model_dump_json())
        board.check(req)
        if board.phase == "done":
            validate_snapshot(board.fit)
            return req, board, calls
    pytest.fail("未终止")


@pytest.mark.parametrize("case", ["D04", "D10"])
def test_revision_and_late_reply(case, request):
    req, b, calls = scenario(case)
    first, current = b.plans
    assert first.version == 1 and first.fit.rows[0].cells["bi"].status == "supported"
    assert not first.fit.recommendations and first.review_roles == ["architecture_reviewer"]
    assert current.version == 2 and current.grain == "project" and current.reason
    assert current.review_roles == ([] if case == "D04" else ["architecture_reviewer"])
    assert current.references and set(first.references) - set(current.references)
    assert all("明细" not in r.text for r in current.fit.rows)
    assert b.fit == current.fit and b.plan_versions["reuse"] == 2
    assert bool(b.fit.recommendations) == (case == "D04")
    if case == "D10":
        assert any("23/25" in g for g in b.fit.pending_checks)
    old = next(t for t in b.tickets.values() if t.request.plan_version == 1)
    assert not answer(req, b, old, "旧批准", basis=b.basis)
    assert old.request.correlation_id in b.late and b.fit == current.fit
    request.node.user_properties.extend(
        [("tools", len(calls)), ("rounds", b.round_number), ("coverage", current.coverage)]
    )


def test_d05_no_aggregate():
    _, b, _ = scenario("D05")
    assert len(b.plans) == 1 and not b.fit.recommendations
    assert any("聚合" in g for g in b.fit.pending_checks)


def test_d06_conflict():
    _, b, _ = scenario("D06")
    assert b.plans[0].conflicts == {"bi": ["R-01"]}
    assert not b.fit.recommendations


def test_d08_ask_without_downgrade():
    req, b, _ = scenario("D08")
    assert b.question and "新需求版本" in b.question
    assert len(b.plans) == 1 and not b.fit.recommendations
    assert req.card.items[-1].priority == "required"


@pytest.mark.parametrize(
    "initial, revised, expected",
    [
        ({"reviewer": None}, {}, (True, False)),
        ({}, {"reviewer": None}, (False, True)),
        ({}, {"mandatory": False, "reviewer": None}, (False, False)),
        ({}, {"reviewer": "assigned"}, (False, False)),
    ],
)
def test_reviewer_is_checked_per_candidate(initial, revised, expected):
    signals = iter([initial, revised])

    def change(call, observation):
        if "policies" in observation.data:
            observation.data.update(next(signals))

    _, board, _ = scenario("D04", change, request_mapping=True)
    assert tuple(bool(p.manual_review) for p in board.plans) == expected
    assert bool(board.fit.recommendations) is not expected[-1]
    assert bool(board.domain.manual_review) == expected[-1]
    assert any("必审负责人" in gap for gap in board.fit.pending_checks) == expected[-1]


def test_rule_evaluation_preserves_policy_triage_without_duplicate_gaps():
    from types import SimpleNamespace

    from app.modules.diagnosis.domain_agents import record_governance

    def change(call, observation):
        if "policies" in observation.data:
            observation.data["reviewer"] = None

    _, board, _ = scenario("D04", change)
    role = SimpleNamespace(role="architecture_reviewer", assignment_status="unassigned")
    governance = SimpleNamespace(
        review=SimpleNamespace(triggered_roles=[role], manual_triage_items=[]),
        rule_versions_used=[],
        risk=SimpleNamespace(
            assessment_complete=True, applicable_rule_count=1, overall_level="low"
        ),
    )
    for _ in range(2):
        record_governance(board.domain, governance)
    assert board.domain.manual_review == ["必审负责人缺失", "architecture_reviewer"]
    assert board.domain.gaps.count("转人工核查：必审负责人缺失") == 1
    assert board.domain.gaps.count("转人工核查：architecture_reviewer") == 1
    assert board.domain.risk_level is None


@pytest.mark.parametrize("bad", ["batch", "scope", "period", "metric"])
def test_unrelated_aggregate_is_rejected(bad):
    def change(call, result):
        if call.tool == "aggregate":
            if bad == "batch":
                result.data["coverage_batch_id"] = "wrong"
            if bad == "scope":
                result.evidence_refs.pop()
            if bad == "metric":
                result.data["metric"] = "other"
        if call.tool == "statistics" and bad == "period":
            result.data["period"]["start"] = "2025-07-01"

    _, b, _ = scenario("D04", change)
    assert not b.fit.recommendations


@pytest.mark.parametrize(
    "value", ["按项目隔离，禁止项目级聚合", "仅允许员工明细", "允许项目级聚合，尚未生效"]
)
def test_policy_must_apply_to_aggregate(value):
    def change(call, result):
        for rule in result.data.get("policies", []):
            rule["value"] = value

    _, b, _ = scenario("D04", change)
    assert not b.fit.recommendations
    assert any("聚合" in g for g in b.fit.pending_checks)


def test_approval_is_bound_to_report(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner = actors["owner"]
    _, reviewer = _make_client("revision_sec", ["security_reviewer"], ["rd1"])
    req, report, first = _make_report(ids, owner)

    def start(version):
        response = owner.post(
            REVIEWS_API,
            json=dict(
                report_version_id=str(version),
                triggers=[dict(role="security_reviewer", project_codes=["rd1"])],
            ),
        )
        assert response.is_success, response.text
        return response.json()

    old = start(first)
    url = f"{REVIEWS_API}/{old['id']}/items/{old['items'][0]['id']}/opinion"
    assert (
        reviewer.post(url, json=dict(action="approve", comments="仅本版")).json()["status"]
        == "approved"
    )
    root = f"{API}/requirements/{req['requirement_id']}"
    draft = owner.get(root + "/draft").json()
    edit = owner.patch(
        root + "/draft",
        json=dict(
            revision=draft["revision"],
            project_codes=["rd1"],
            fields=dict(goal="按项目聚合"),
            attachment_version_ids=[],
        ),
    ).json()
    new = owner.post(root + "/confirm", json=dict(revision=edit["revision"])).json()
    second, _ = publish(ids, new, [], report_id=report)
    item = start(second)["items"][0]
    assert item["status"] == "open" and not item["opinions"]


def test_d08_queue_reply_cannot_grant_access(data_workspace, monkeypatch):  # noqa: F811
    actors, _ = data_workspace
    register("confirmed")
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "confirmed")
    for key in (
        "CXO_SOLUTION_AGENT",
        "CXO_DOMAIN_AGENTS",
        "CXO_AGENT_COLLABORATION",
        "CXO_AGENT_REVISIONS",
    ):
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    owner = actors["owner"]
    url, draft = create(owner, text="诊断 rd1 里程碑能否复用")
    draft = edit(
        owner,
        url,
        draft,
        audience_context="研发复盘",
        expected_outputs=["reuse"],
        items=[dict(text="员工级明细权限", priority="required")],
    )
    task = owner.post(url + "/confirm", json=dict(revision=draft["revision"])).json()["task"]
    monkeypatch.delenv("CXO_AGENT_REVISIONS")
    original = execution.execute_tool

    def tool(session, actor, req, manifest, expert, call, **kw):
        if call.tool == "knowledge":
            return ToolResult(status="no_result", scope=ToolScope(project_codes=["rd1"]))
        return original(session, actor, req, manifest, expert, call, **kw)

    monkeypatch.setattr(execution, "execute_tool", tool)
    for _ in range(12):
        if not queue.run_next():
            break
    path = f"{API}/diagnoses/{task['id']}"
    view = owner.get(path).json()
    assert view["state"] == "awaiting_clarification", view
    reply = owner.post(
        path + "/reply", json=dict(id=view["clarification"]["id"], text="我同意授权")
    )
    assert reply.is_success
    assert not queue.run_next()
    with session_scope() as session:
        saved = session.get(DiagnosisTask, UUID(task["id"]))
        assert saved.progress[CONFIG_KEY]["graph_version"] == REVISION_GRAPH
        assert saved.state == "incomplete" and not saved.execution_report_version_id
        assert str(saved.requirement_version_id) == task["requirement_version_id"]
        assert len(saved.progress[STATE_KEY]["plans"]) == 1
        assert not saved.progress[STATE_KEY]["fit"]["recommendations"]
