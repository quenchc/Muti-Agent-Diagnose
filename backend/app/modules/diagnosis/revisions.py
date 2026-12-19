"""Candidate revisions are private to a task. They never grant access or approve a report."""

import re
from dataclasses import replace
from typing import Literal

from pydantic import Field

from app.modules.assets.delivery_models import StatRequest
from app.modules.diagnosis.agent_contracts import Message
from app.modules.diagnosis.collaboration import (
    Board,
    CollaborationRun,
    answer,
    consume,
    coverage_reply,
    submit,
)
from app.modules.diagnosis.domain_agents import RISK_PENDING
from app.modules.diagnosis.execution_tools import assessed_assets, statistics_period
from app.modules.diagnosis.execution_types import KnowledgeCall, Observation
from app.modules.diagnosis.fit_types import FitGap, SolutionFit
from app.modules.diagnosis.lookup import MAX_LOOKUP_ROUNDS, PERMISSION, REVIEW, policy_targets
from app.modules.diagnosis.schemas import Strict
from app.modules.diagnosis.solution_agent import (
    Outcome,
    _conflicts,
    _digest,
    _missing,
    _verified_sources,
)
from app.modules.diagnosis.solution_fit import assess, requirements, technical_suggestions
from app.modules.governance.extractor import extract_facts_from_diagnosis

DETAIL = "明细授权不足，不能直接复用"
AGGREGATE = "项目级聚合口径、期间或授权未核实"


class Plan(Strict):
    plan_id: Literal["reuse"] = "reuse"
    version: Literal[1, 2]
    grain: Literal["detail", "project", "original"]
    reason: str
    prerequisites: list[str]
    references: list[str]
    coverage: str
    conflicts: dict[str, list[str]]
    fit: SolutionFit
    risk_level: str | None = None
    review_roles: list[str] = Field(default_factory=list)
    manual_review: list[str] = Field(default_factory=list)
    rule_versions: list[dict] = Field(default_factory=list)


class RevisionBoard(Board):
    knowledge_calls: dict[str, Literal["solutions", "compliance"]] = Field(default_factory=dict)
    plans: list[Plan] = Field(default_factory=list, max_length=2)
    revising: bool = False
    question: str | None = None
    asset_gaps: list[str] = Field(default_factory=list)
    quality: list[Observation] = Field(default_factory=list)

    def check(self, req):
        super().check(req)
        for index, plan in enumerate(self.plans, 1):
            if (
                plan.version != index
                or plan.fit.requirement_version_id != req.requirement_version_id
                or any(
                    k not in self.evidence or _digest(self.evidence[k]) != k
                    for k in plan.references
                )
            ):
                raise ValueError("候选版本或依赖证据无效")
        if self.plans and self.plan_versions.get("reuse") != len(self.plans):
            raise ValueError("当前方案与历史不匹配")


def _block(fit, *gaps):
    fit.pending_checks = list(dict.fromkeys([*fit.pending_checks, *gaps]))
    fit.recommendations = []
    for candidate in fit.candidates.values():
        candidate.direct_reuse = False


def _detail(card):
    return [i for i in card.items if "明细" in i.text] + [
        a for a in card.audiences if a.grain == "record_detail"
    ]


def technical_scope(card):
    """The requested recommendation is about capability, not data access."""
    scope = " ".join([card.goal, card.scope_text, card.audience_context])
    return (
        not card.batch_id
        and not card.across_projects
        and len(card.project_codes) == 1
        and not card.audiences
        and not card.multiple_customers
        and not card.customer_codes
        and not PERMISSION.search(scope)
        and not REVIEW.search(scope)
        and not _detail(card)
        and not card.needs_quality_check
        and not card.needs_delivery_rate
        and not any(item.assets for item in card.items)
        and not set(card.expected_outputs).intersection({"assets", "preview"})
        and not any(policy_targets(card))
    )


def constraint_checks(card):
    checks = []
    if card.quality.unknowns.strip():
        checks.append("质量数据用途仍有未确认项：" + card.quality.unknowns)
    if card.across_projects is None and len(card.project_codes) > 1:
        checks.append("未确认是否允许跨项目合并，按项目分别核实")
    text = " ".join(
        [
            card.goal,
            card.scope_text,
            card.audience_context,
            *(item.text for item in card.items),
            *(row.scope for row in card.audiences),
        ]
    )
    if re.search(r"不得|禁止|不允许|不能|仅限|只允许|尚未确认|未知|未经授权|不可|严禁", text):
        checks.append("需逐项核实原始范围中的限制及未知条件，不得据此扩大授权")
    return checks


def project_card(card):
    proposed = card.model_copy(deep=True)
    proposed.items = [i for i in proposed.items if "明细" not in i.text]
    for audience in proposed.audiences:
        if audience.grain == "record_detail":
            audience.grain = "summary"
    return proposed


def _aggregate(card, checks):
    """Bind both the registered aggregate and the observed statistic to the same snapshot."""
    if not card.needs_delivery_rate or not card.period or not card.batch_id:
        return []
    selected = {c["tool"]: c for c in checks if c["tool"] in {"aggregate", "statistics"}}
    if len(selected) != 2:
        return []
    aggregate, stats = selected["aggregate"], selected["statistics"]
    facts = aggregate["facts"]
    version = aggregate["scope"].get("asset_version")
    projects = set(card.project_codes)
    for check in (aggregate, stats):
        scope = check["scope"]
        if (
            check["status"] != "ok"
            or not version
            or scope["asset"] != "milestone"
            or scope["asset_version"] != version
            or scope["data_batch_id"] != card.batch_id
            or set(scope["project_codes"]) != projects
            or {
                (r.get("asset"), r.get("asset_version"), r.get("project_code"))
                for r in check["refs"]
            }
            != {("milestone", version, p) for p in projects}
        ):
            return []
    if any(
        c["tool"] == "mapping"
        and c["scope"].get("asset") == "milestone"
        and c["scope"].get("asset_version") != version
        for c in checks
    ):
        return []
    period = StatRequest(
        batch_id=card.batch_id,
        project_codes=card.project_codes,
        period=statistics_period(card.period),
    ).business_period
    if (
        facts.get("grain") != "project"
        or facts.get("metric") != "delivery"
        or not facts.get("coverage_batch_id")
        or facts["coverage_batch_id"] != stats.get("coverage_batch_id")
        or stats["period"] != period.model_dump(mode="json")
        or set(stats["projects"]) != projects
        or any(
            p["coverage"] != "verified" or p["rate_percent"] is None
            for p in stats["projects"].values()
        )
    ):
        return []
    return aggregate["refs"]


class RevisionRun(CollaborationRun):
    def capability_only(self, card):
        return technical_scope(card) and not assessed_assets(card)

    def report_fit(self, card):
        board = self.board
        fit = board.fit.model_copy(deep=True)
        if (
            not technical_scope(card)
            or constraint_checks(card)
            or board.solution.stop != "sufficient"
            or board.lookup.unresolved
            or board.domain.manual_review
            or board.domain.review_roles
            or not fit.pending_checks
            or board.question
            or board.resource_limit
        ):
            return fit
        # No permission or mapping failure can be downgraded to a deployment caveat.
        allowed = {RISK_PENDING}
        for check in board.domain.checks:
            tool, status = check["tool"], check["status"]
            if tool == "catalog" and status == "ok":
                continue
            if not (
                (tool == "catalog" and status in {"no_result", "insufficient"})
                or (tool == "metadata" and status == "insufficient")
            ):
                return fit
            if check.get("gap"):
                allowed.add(check["gap"])
        if set(fit.pending_checks) <= allowed:
            fit.recommendations = technical_suggestions(fit)
        return fit

    def request_mapping(self, diagnosis=None):
        req = self.domains.solutions.request
        b = self.board
        if not req.card.batch_id or not (
            req.card.across_projects or len(req.card.project_codes) > 1
        ):
            return
        if any(t.request.subject == "coverage" for t in b.tickets.values()):
            return
        # Automatic coordination waits for the initial checks. Explicit expert
        # requests already on the board and the mapping tool itself are untouched.
        if diagnosis is not None and b.fit.recommendations and not b.fit.pending_checks:
            tools = diagnosis.initial.experts["assets"].tools
            catalog = next((o.result for o in tools if o.tool == "catalog"), None)
            if catalog and catalog.status == "ok" and coverage_reply(req, b.domain)[2]:
                keys = catalog.data.get("join_keys")
                if keys is None or (
                    isinstance(keys, list)
                    and len(keys) == len(req.card.project_codes)
                    and all(isinstance(key, str) and key and key == keys[0] for key in keys)
                ):
                    return
        submit(
            req,
            b,
            Message(
                task_id=req.task_id,
                requirement_version_id=req.requirement_version_id,
                message_id="request-coverage",
                plan_id="reuse",
                plan_version=1,
                type="REQUEST",
                correlation_id="coverage",
                subject="coverage",
                sender="solutions",
                receiver="assets",
                scope=dict(projects=req.card.project_codes, batch=req.card.batch_id),
                payload=dict(required_facts=["coverage"]),
            ),
        )
        b.blocked = ["solutions"]

    def can_publish_single(self):
        b = self.board
        return (
            b.phase == "done"
            and not b.question
            and not b.revising
            and b.basis == _digest(self.inputs)
            and b.lookup is not None
            and b.domain is not None
            and b.solution.stop in {"sufficient", "insufficient", "no_progress", "duplicate_query"}
        )

    def single_diagnosis(self, session):
        """Rebuild from checked evidence after routing, without replaying tools."""
        from app.modules.diagnosis.execution_types import ExpertResult, RoundResult, ToolResult
        from app.modules.diagnosis.lookup import DiagnosisResult
        from app.modules.diagnosis.models import DiagnosisCall

        b = self.board
        req = self.domains.solutions.request
        fit = self.report_fit(req.card)
        result = DiagnosisResult(
            initial=RoundResult(
                task_id=req.task_id,
                requirement_version_id=req.requirement_version_id,
                round_number=0,
                status="insufficient" if b.fit.pending_checks else "ready",
                solution_fit=fit,
                experts={
                    "assets": ExpertResult(
                        status="insufficient" if b.asset_gaps else "ok",
                        gaps=b.asset_gaps,
                        tools=b.quality,
                    ),
                },
            ),
            solution_fit=fit,
            lookup=b.lookup,
        )
        # Only resolve calls recorded by this board, never older attempts on the same task.
        if not b.knowledge_calls:
            return result
        for key, expert in b.knowledge_calls.items():
            row = session.get(DiagnosisCall, (req.task_id, key))
            if not row or row.dispatched or row.retry_at:
                raise ValueError("知识工具调用尚未完成")
            tool = ToolResult.model_validate(row.result)
            if not set(tool.scope.project_codes) <= set(req.card.project_codes):
                raise ValueError("检索项目范围已改变")
            tool.data = {
                k: tool.data[k] for k in ("evaluation_inputs", "evaluation_trace") if k in tool.data
            }
            entry = result.initial.experts.setdefault(expert, ExpertResult(status=tool.status))
            entry.tools.append(Observation(tool="knowledge", result=tool))
        result.report_inputs = [
            proof.model_dump(mode="json") | {"status": "verified"}
            for proof in b.fit.evidence.values()
        ]
        return result

    def governance_facts(self, session, card, diagnosis, *, source_resolutions=None):
        if len(self.board.plans) == 2:
            card = project_card(card)
        facts = extract_facts_from_diagnosis(
            session, card, diagnosis, source_resolutions=source_resolutions
        )
        # The governance engine joins R1 to R1. Fit rows use R-01 and also
        # include derived obligations after the explicit card items.
        if facts.solution_change:
            rows = iter(diagnosis.solution_fit.rows)
            numbers = {}
            for item, reference in zip(card.items, facts.requirement_items, strict=True):
                if item.text and item.priority:
                    row = next(rows)
                    if (row.text, row.priority) != (item.text, item.priority):
                        raise ValueError("方案条件与需求项不一致")
                    numbers[row.number] = reference.number
            for condition in facts.solution_change.required_conditions:
                condition.number = numbers.get(condition.number, condition.number)
        return facts

    def initial_domains(self, req, checkpoint):
        result = super().initial_domains(req, checkpoint)
        b = self.board
        if not req.card.batch_id and (limits := constraint_checks(req.card)):
            b.domain.gaps.extend(limits)
            _block(b.fit, *limits)
        if not b.fit.candidates and not req.card.batch_id:
            # An empty matrix still leaves each mandatory condition unresolved.
            b.fit.gaps = [
                FitGap(
                    key=part.key,
                    label=part.label,
                    status="unknown",
                    scopes=row.scopes,
                    numbers=[row.number],
                    candidates=[],
                    evidence=[],
                )
                for row in b.fit.rows
                if row.priority == "required"
                for part in row.conditions
            ]
        assets = result.diagnosis.initial.experts["assets"].tools
        for obs in assets:
            if obs.tool == "statistics":
                for check in b.domain.checks:
                    if check["tool"] == "statistics":
                        check["coverage_batch_id"] = obs.result.data.get("coverage_batch_id")
            elif obs.tool == "quality":
                data = obs.result.data
                safe = {
                    k: data[k]
                    for k in ("check_id", "asset", "rule_id", "project_codes")
                    if k in data
                }
                safe["summary"] = {
                    k: v
                    for k, v in (data.get("summary") or {}).items()
                    if k in {"anomaly_count", "anomaly_rate"}
                }
                b.quality.append(
                    Observation(tool="quality", result=obs.result.model_copy(update={"data": safe}))
                )
        b.asset_gaps = [
            g
            for g in b.domain.gaps
            if not g.startswith(("方案依据不足", "制度依据", "R-", "转人工核查："))
            and "员工级明细授权" not in g
        ]
        detail = _detail(req.card)
        restricted = any(
            c["tool"] == "metadata" and (c["status"] != "ok" or c["facts"].get("restricted"))
            for c in b.domain.checks
        )
        restricted |= not any(c["tool"] == "metadata" for c in b.domain.checks)
        restricted |= any(
            re.search(r"(禁止|不得|不允许|无权).{0,12}明细", p.finding.value or "")
            for p in b.domain.policies
        )
        if detail and restricted:
            _block(b.fit, DETAIL)
        self.snapshot(req, 1, "detail" if detail else "original", "首轮能力与使用条件核验")
        return result

    def snapshot(self, req, version, grain, reason):
        b = self.board
        coverage, refs, complete = coverage_reply(req, b.domain)
        if (
            req.card.across_projects
            or len(req.card.project_codes) > 1
            or any("覆盖" in i.text or "映射" in i.text for i in req.card.items)
        ) and not complete:
            _block(b.fit, coverage)
        conflicts = _conflicts(b.fit)
        if conflicts:
            _block(b.fit, "同一适用范围的能力条款冲突，需核实生效版本")
        refs.extend(
            r
            for c in b.domain.checks
            if c["tool"] in ({"metadata"} if version == 1 else {"aggregate", "statistics"})
            and c["status"] == "ok"
            for r in c["refs"]
        )
        refs.extend(
            r.model_dump(mode="json") for p in b.domain.policies for r in p.finding.evidence
        )
        evidence = {_digest(r): r for r in refs}
        b.evidence.update(evidence)
        b.plan_versions["reuse"] = version
        b.plans.append(
            Plan(
                version=version,
                grain=grain,
                reason=reason,
                coverage=coverage,
                prerequisites=["项目范围与权限隔离", "完整映射", "必审条件"]
                + (
                    ["明细授权"]
                    if grain == "detail"
                    else ["项目级交付统计"]
                    if grain == "project"
                    else []
                ),
                references=sorted(evidence),
                fit=b.fit.model_copy(deep=True),
                conflicts=conflicts,
            )
        )

    def record_review(self):
        b = self.board
        plan = b.plans[-1]
        report = b.domain
        plan.review_roles = report.review_roles
        plan.manual_review = report.manual_review
        plan.rule_versions = report.rule_versions
        plan.risk_level = report.risk_level
        if report.gaps:
            _block(b.fit, *report.gaps)
        plan.fit = b.fit.model_copy(deep=True)

    def route(self, req):
        b = self.board
        super().route(req)
        if b.phase != "done":
            return
        plan = b.plans[0]
        plan.fit = b.fit.model_copy(deep=True)
        if DETAIL not in b.fit.pending_checks:
            return
        if any(i.priority != "negotiable" for i in _detail(req.card)):
            b.question = (
                "员工级明细尚未获授权。保留明细并申请授权，还是考虑项目级聚合备选？"
                "变更范围须确认新需求版本，回复不能授予权限。"
            )
            return
        if not _aggregate(req.card, b.domain.checks):
            _block(b.fit, AGGREGATE)
            plan.fit = b.fit.model_copy(deep=True)
            return
        if not b.fit.candidates:
            return
        if b.round_number >= MAX_LOOKUP_ROUNDS:
            b.resource_limit = "lookup_round_limit"
            _block(b.fit, "补查轮次已满，未修订")
            plan.fit = b.fit.model_copy(deep=True)
            return
        for sender, receiver, subject in [
            ("compliance", "solutions", "revise"),
            ("solutions", "assets", "aggregate"),
        ]:
            ticket = submit(
                req,
                b,
                Message(
                    task_id=req.task_id,
                    requirement_version_id=req.requirement_version_id,
                    message_id="request-" + subject,
                    plan_id="reuse",
                    plan_version=1,
                    type="REQUEST",
                    correlation_id=subject,
                    subject=subject,
                    sender=sender,
                    receiver=receiver,
                    scope=dict(projects=req.card.project_codes, batch=req.card.batch_id),
                    payload=dict(required_facts=[subject]),
                ),
            )
            ticket.status = "dispatched"
        b.revising = True
        b.blocked = ["solutions", "compliance"]
        b.round_number += 1
        b.phase = "route"

    def run(self, *, checkpoint=None):
        b = self.board
        if b.phase == "done" or not b.revising or b.basis != _digest(self.inputs):
            return super().run(checkpoint=checkpoint)
        req = self.domains.solutions.request
        b.check(req)
        if checkpoint:
            checkpoint()
        refs = _aggregate(req.card, b.domain.checks)
        if not refs:
            raise ValueError("聚合依据已变化")
        card = project_card(req.card)
        proposed = req.model_copy(update={"card": card})
        result = self.domains.solutions.lookup(
            KnowledgeCall(query="项目级聚合看板 接入接口 跨项目汇总 权限隔离 生效版本")
        )
        sources = list(_verified_sources(proposed, result)) if result.status == "ok" else []
        keys = {part.key for row in requirements(card) for part in row.conditions}
        sources = [s for s in sources if s.code in b.fit.candidates]
        for source in sources:
            source.facts = [f for f in source.facts if f.key in keys]
            source.citations = [p for f in source.facts for p in f.citations]
        fit = assess(card, req.requirement_version_id, sources)
        policy = self.domains.invoke(
            "compliance",
            KnowledgeCall(query="项目级聚合使用条件 跨项目授权隔离 适用范围 生效版本 必审角色"),
        )
        gaps = list(b.asset_gaps)
        if b.plans[0].conflicts:
            gaps.append("原能力冲突尚未核实适用版本")
        if policy.status != "ok":
            gaps.append("聚合制度待确认")
        if not set(fit.candidates).intersection(b.fit.candidates):
            gaps.append("原系统的聚合能力尚未核实")
        for t in b.tickets.values():
            if t.status == "dispatched":
                asset = t.request.subject == "aggregate"
                proofs = (
                    refs if asset else [p.model_dump(mode="json") for p in result.evidence_refs]
                )
                answer(
                    req,
                    b,
                    t,
                    "已核实项目级交付统计" if asset else "改查聚合接入能力",
                    basis=b.basis,
                    refs=proofs,
                    verified=asset or bool(fit.recommendations),
                )
        consume(b)
        checks = b.domain.checks
        b.fit = fit
        b.solution.unresolved = [r.number for r in _missing(fit)]
        b.solution.conflicts = _conflicts(fit)
        b.solution.references = sorted(fit.evidence)
        b.solution.candidates = {
            code: {row.number: row.cells[code].status for row in fit.rows}
            for code in fit.candidates
        }
        b.solution.stop = "sufficient" if fit.recommendations else "insufficient"
        domains = replace(self.domains, solutions=replace(self.domains.solutions, request=proposed))
        outcome = domains.conclude(Outcome(b.solution.stop, [], fit, b), b, [], gaps, policy)
        # Verified describes provenance. Only explicit, scoped aggregate terms
        # are understood here. Ambiguous free text remains a manual check.
        permissions = [p for p in b.domain.policies if p.target.priority == "permission"]
        if {p.target.scope.project_code for p in permissions} != set(card.project_codes) or any(
            not p.finding.evidence
            or any(ref not in policy.evidence_refs for ref in p.finding.evidence)
            or not re.fullmatch(
                r"(?:(?:按项目隔离|按项目授权过滤)[，,。])?(?:允许|可使用|允许使用)项目级聚合(?:统计|数据)?[。]?",
                p.finding.value or "",
            )
            for p in permissions
        ):
            gap = "缺少明确适用于各项目的聚合使用依据"
            b.domain.gaps.append(gap)
            _block(fit, gap)
            outcome.diagnosis.lookup.stop_reason = "no_progress"
        outcome.diagnosis.initial.experts["assets"].tools = b.quality
        b.domain.checks = checks
        b.lookup = outcome.diagnosis.lookup
        self.snapshot(req, 2, "project", "明细使用受限，改用已核验的项目级交付聚合")
        b.revising = False
        b.phase = "done"
        return outcome
