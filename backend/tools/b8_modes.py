"""Development-only adapters. The production task factory never imports these."""

import re
from datetime import date

from app.modules.diagnosis.domain_agents import DomainRun, policy_query, run_assets
from app.modules.diagnosis.domain_tools import AggregateCall, MappingCall, MetadataCall
from app.modules.diagnosis.execution import DiagnosisRun, SolutionRun, _asset_calls
from app.modules.diagnosis.execution_types import KnowledgeCall, RoundResult
from app.modules.diagnosis.lookup import DiagnosisResult, LookupReport
from app.modules.diagnosis.presentation import comparison
from app.modules.diagnosis.revisions import (
    RevisionBoard,
    RevisionRun,
    _aggregate,
    _block,
    project_card,
)
from app.modules.diagnosis.solution_agent import _conflicts, _verified_sources
from app.modules.diagnosis.solution_fit import assess
from app.modules.governance.engine import PublishedRule, evaluate_review_rules, evaluate_risk_rules
from app.modules.governance.extractor import extract_facts_from_diagnosis
from app.modules.governance.schemas import ReviewRuleConfig, RuleScope
from tools.b0 import uid


def roles(facts):
    day = date(2026, 12, 19)
    rules = [
        PublishedRule(
            id=uid("arch"),
            rule_type="review",
            rule_code="arch",
            version_no=1,
            name="交付方式待确认",
            scope=RuleScope(valid_from=date(2026, 1, 1)),
            config=ReviewRuleConfig(kind="architecture_change_or_gap", reason="交付方式待确认"),
        )
    ]
    risk = evaluate_risk_rules(facts, rules, day)
    return [r.role for r in evaluate_review_rules(facts, risk, rules, day).triggered_roles]


def review(card, diagnosis):
    facts = extract_facts_from_diagnosis(None, card, diagnosis)
    if facts.solution_change:
        numbers = {r.number: f"R{i}" for i, r in enumerate(diagnosis.solution_fit.rows, 1)}
        for condition in facts.solution_change.required_conditions:
            condition.number = numbers.get(condition.number, condition.number)
    return roles(facts)


def result(fit, *, gaps=(), coverage="", revised=False, roles=(), **extra):
    gaps = list(dict.fromkeys([*fit.pending_checks, *gaps]))
    return dict(
        reuse=bool(fit.recommendations),
        conflicts=_conflicts(fit),
        gaps=gaps,
        coverage=coverage,
        revised=revised,
        roles=list(roles),
        fit=fit.model_dump(mode="json"),
        **extra,
    )


def single(req, invoke):
    """One scripted decision maker, no inter-agent messages or specialist graphs."""
    card = req.card
    version = req.requirement_version_id

    def capability(card, query):
        observation = invoke("solutions", KnowledgeCall(query=query))
        return assess(card, version, _verified_sources(req, observation))

    fit = capability(card, card.goal)
    checks, gaps = run_assets(req, _asset_calls(card, all_projects=True), invoke)
    policy = invoke("compliance", policy_query(card, checks, fit))
    data = {c.call.tool: c.result for c in checks}
    summaries = [c.summary() for c in checks]
    stats = data["statistics"]
    for summary in summaries:
        if summary["tool"] == "statistics":
            summary["coverage_batch_id"] = stats.data.get("coverage_batch_id")
    mapping = data["mapping"].data
    coverage = f"{mapping['matched']}/{mapping['required']}"
    question = None
    revised = False
    if data["metadata"].data["restricted"]:
        if any("明细" in i.text and i.priority == "required" for i in card.items):
            question = "员工级明细受限，是否调整需求？"
        elif (
            _aggregate(card, summaries)
            and policy.status == "ok"
            and all("允许项目级聚合" in p["value"] for p in policy.data["policies"])
            and policy.data["policies"]
        ):
            card = project_card(card)
            fit = capability(card, "项目级交付聚合接入")
            gaps = [g for g in gaps if "员工级明细授权" not in g]
            revised = True
    manual = policy.data.get("reviewer") is None
    if manual:
        gaps.append("转人工核查：必审负责人缺失")
    if gaps:
        _block(fit, *gaps)
    diagnosis = DiagnosisResult(
        initial=RoundResult(
            task_id=req.task_id,
            requirement_version_id=version,
            round_number=0,
            status="insufficient" if gaps else "ready",
        ),
        solution_fit=fit,
        lookup=LookupReport(
            requirement_version_id=version,
            stop_reason="no_progress" if gaps else "sufficient",
            history=[],
            unresolved=[],
        ),
    )
    return result(
        fit,
        gaps=gaps,
        coverage=coverage,
        revised=revised,
        question=question,
        manual=manual,
        roles=review(card, diagnosis),
    )


def augmented(req, invoke):
    """Keep the legacy planner. Supply the extra registered observations in its catalog."""

    def enriched(expert, call):
        observation = invoke(expert, call)
        if call.tool == "catalog":
            for check in [
                MetadataCall(asset="milestone"),
                MappingCall(asset="milestone"),
                AggregateCall(),
            ]:
                item = invoke("assets", check)
                observation.data[check.tool] = item.model_dump(mode="json")
        return observation

    diagnosis = DiagnosisRun(req, enriched, propose=lambda expert, request, plan: plan).run()
    return result(
        diagnosis.solution_fit,
        roles=review(req.card, diagnosis),
        lookup=diagnosis.lookup.model_dump(mode="json"),
    )


def collaborative(req, invoke):
    domains = DomainRun(
        SolutionRun(req, lambda call: invoke("solutions", call)),
        _asset_calls(req.card, all_projects=True),
        invoke,
        8,
    )
    board = RevisionBoard(task_id=req.task_id, requirement_version_id=req.requirement_version_id)
    for _ in range(15):
        run = RevisionRun(domains, board, {})
        outcome = run.run()
        if board.phase == "route" and outcome is not None:
            run.request_mapping(outcome.diagnosis)
        if outcome:
            facts = run.governance_facts(None, req.card, outcome.diagnosis)
            board.domain.review_roles = roles(facts)
            run.record_review()
        board = RevisionBoard.model_validate_json(board.model_dump_json())
        board.check(req)
        if board.phase == "done":
            revised = len(board.plans) == 2
            match = re.search(r"\d+/\d+", board.plans[-1].coverage)
            return result(
                board.fit,
                coverage=match[0] if match else "",
                revised=revised,
                roles=board.domain.review_roles,
                manual=bool(board.domain.manual_review),
                question=board.question,
                timeline=comparison(board)["timeline"] if revised else [],
                requests=[t.request.subject for t in board.tickets.values()],
                board=board.model_dump(mode="json"),
            )
    raise TimeoutError("graph step limit")
