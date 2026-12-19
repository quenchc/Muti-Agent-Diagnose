"""B3 domain checks. No expert may grant access or publish a report."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field

from app.modules.assets.template_schema import TEMPLATES
from app.modules.diagnosis.domain_tools import (
    EXTRA_TOOLS,
    MAPPING,
    AggregateCall,
    MappingCall,
    MetadataCall,
)
from app.modules.diagnosis.execution_tools import assessed_assets
from app.modules.diagnosis.execution_types import (
    ExpertResult,
    KnowledgeCall,
    Observation,
    RoundResult,
    ToolCall,
    ToolResult,
)
from app.modules.diagnosis.lookup import (
    DiagnosisResult,
    LookupReport,
    LookupState,
    VerifiedPolicy,
    policy_targets,
)
from app.modules.diagnosis.schemas import Strict
from app.modules.diagnosis.solution_agent import Outcome, SolutionState


class DomainReport(Strict):
    checks: list[dict[str, Any]]
    gaps: list[str]
    policies: list[VerifiedPolicy]
    risk_level: str | None = None
    review_roles: list[str] = Field(default_factory=list)
    manual_review: list[str] = Field(default_factory=list)
    rule_versions: list[dict] = Field(default_factory=list)


MISSING_REVIEWER = "必审负责人缺失"
RISK_PENDING = "风险规则未完整覆盖，定级待确认"


class DomainState(SolutionState):
    domain: DomainReport | None = None
    resource_limit: Literal["expert_tool_limit", "lookup_round_limit"] | None = None


@dataclass
class Check:
    call: ToolCall | MetadataCall | MappingCall | AggregateCall
    result: ToolResult

    def gap(self):
        return f"{_label(self.call)}：{self.result.status} " + "、".join(self.result.limitations)

    def summary(self):
        result = self.result
        entry = dict(
            tool=self.call.tool,
            status=result.status,
            scope=result.scope.model_dump(mode="json"),
            refs=[r.model_dump(mode="json", exclude={"row_ref"}) for r in result.evidence_refs],
            limitations=result.limitations,
        )
        if self.call.tool in {"metadata", "catalog"} and result.status != "ok":
            entry["gap"] = self.gap()
        if self.call.tool in EXTRA_TOOLS:
            entry["facts"] = result.data
        elif self.call.tool == "preview":
            entry["row_count"] = len(result.data.get("rows", []))
        elif self.call.tool == "statistics":
            entry["period"] = result.data.get("period")
            entry["projects"] = {
                code: {
                    "coverage": p["coverage_state"],
                    "rate_percent": (p.get("full_period") or {}).get("rate_percent"),
                }
                for code, p in result.data.get("projects", {}).items()
            }
        return entry


def _label(call):
    return "/".join(str(value) for value in call.model_dump().values())


def run_assets(request, required, invoke, limit=8, checkpoint=None, *, state=None):
    card = request.card
    assets = assessed_assets(card)
    # Materialize every obligation before choosing an order, including those past the cap.
    pending = list(required)
    checks = []
    gaps = []
    needs_mapping = (
        card.across_projects
        or len(card.project_codes) > 1
        or any("映射" in i.text or "覆盖" in i.text for i in card.items)
    )
    if ("preview" in card.expected_outputs or card.needs_quality_check) and not assets:
        gaps.append("缺少已确认的预览或质量检查资产")
    mapping_assets = [a for a in assets if MAPPING in TEMPLATES[a].parents]
    if needs_mapping and not mapping_assets:
        gaps.append("未登记适用的映射来源，缺少生产依据")
    pending[1:1] = [MetadataCall(asset=a) for a in assets]
    if needs_mapping:
        pending.extend(MappingCall(asset=a) for a in mapping_assets)
    if card.needs_delivery_rate and "milestone" in assets:
        pending.append(AggregateCall())
    while pending and len(checks) < limit:
        if checkpoint:
            checkpoint()
        call = pending.pop(0)
        result = invoke("assets", call)
        checks.append(Check(call, result))
        if result.status != "ok":
            gaps.append(checks[-1].gap())
        if call.tool == "catalog":
            if result.status == "forbidden":
                break
        elif call.tool == "metadata":
            if needs_mapping and call.asset in mapping_assets:
                pending.sort(key=lambda item: item != MappingCall(asset=call.asset))
            if result.data.get("restricted") or result.status == "forbidden":
                if any("明细" in item.text for item in card.items) or any(
                    audience.grain == "record_detail" for audience in card.audiences
                ):
                    gaps.append(f"{call.asset} 存在不可读字段，员工级明细授权待核实")
                pending.sort(key=lambda item: item.tool != "aggregate")
        elif call.tool == "statistics" and result.status != "forbidden":
            period = card.period
            label = (period.value or f"{period.start} 至 {period.end}") if period else "未确认期间"
            for project in card.project_codes:
                stat = result.data.get("projects", {}).get(project, {})
                if stat.get("coverage_state") != "verified" or not stat.get("full_period"):
                    gaps.append(f"{project} {label} 准时交付统计覆盖待核实")
                elif stat["full_period"].get("rate_percent") is None:
                    gaps.append(f"{project} {label} 无可计算的准时交付率")
    else:
        if pending and state is not None:
            state.resource_limit = "expert_tool_limit"
    gaps.extend(f"未执行：{_label(c)}" for c in pending)
    return checks, gaps


def policy_query(card, checks, fit):
    terms = ["适用制度 权限隔离 审核"]
    if fit.candidates:
        terms.append("已有系统复用 接入前提")
    if any(
        c.result.data.get("restricted") or c.result.status == "forbidden"
        for c in checks
        if c.call.tool == "metadata"
    ) or any("明细" in item.text for item in card.items):
        terms.append("员工明细 字段授权")
    if any(c.call.tool == "aggregate" for c in checks):
        terms.append("项目级聚合 使用条件")
    if len(card.project_codes) > 1:
        terms.append("跨项目 授权范围")
    if card.quality.operations:
        terms.append("质量记录 数据负责人")
    return KnowledgeCall(query=" ".join(terms))


def assess_review(review):
    return [r.role for r in review.triggered_roles if r.assignment_status == "unassigned"] + [
        item.reason for item in review.manual_triage_items
    ]


def record_governance(report, governance):
    # Rule evaluation can add unassigned roles; it cannot erase a scoped policy gap.
    policy_gaps = [item for item in report.manual_review if item == MISSING_REVIEWER]
    report.manual_review = list(dict.fromkeys([*policy_gaps, *assess_review(governance.review)]))
    report.review_roles = [r.role for r in governance.review.triggered_roles]
    report.rule_versions = [r.model_dump(mode="json") for r in governance.rule_versions_used]
    for role in report.manual_review:
        gap = f"转人工核查：{role}"
        if gap not in report.gaps:
            report.gaps.append(gap)
    if not governance.risk.assessment_complete or not governance.risk.applicable_rule_count:
        report.gaps.append(RISK_PENDING)
    level = governance.risk.overall_level
    report.risk_level = None if report.gaps and level == "low" else level


@dataclass
class DomainOutcome(Outcome):
    diagnosis: DiagnosisResult


@dataclass
class DomainRun:
    solutions: Any
    calls: list[ToolCall]
    invoke: Callable
    limit: int

    def run(self, *, checkpoint=None):
        req = self.solutions.request
        result = self.solutions.run(checkpoint=checkpoint)
        state = DomainState.model_validate(result.shared.model_dump())
        checks, gaps = run_assets(req, self.calls, self.invoke, self.limit, checkpoint, state=state)
        if checkpoint:
            checkpoint()
        policy = self.invoke("compliance", policy_query(req.card, checks, result.fit))
        if policy.status != "ok":
            gaps.append(f"制度依据：{policy.status}")
        return self.conclude(result, state, checks, gaps, policy)

    def conclude(self, result, state, checks, gaps, policy):
        req = self.solutions.request
        first = RoundResult(
            task_id=req.task_id,
            requirement_version_id=req.requirement_version_id,
            round_number=0,
            status="insufficient",
            solution_fit=result.fit,
            experts={
                "assets": ExpertResult(
                    status="insufficient" if gaps else "ok",
                    tools=[
                        Observation(tool=c.call.tool, result=c.result)
                        for c in checks
                        if c.call.tool not in EXTRA_TOOLS
                    ],
                ),
                "compliance": ExpertResult(
                    status=policy.status, tools=[Observation(tool="knowledge", result=policy)]
                ),
            },
        )
        lookup = LookupState(req.card, first, self.calls)
        verified = lookup.verified_policies() if policy.status == "ok" else []
        manual = []
        if (
            verified
            and policy.data.get("mandatory", True)
            and "reviewer" in policy.data
            and policy.data["reviewer"] is None
        ):
            manual.append(MISSING_REVIEWER)
            gaps.append(f"转人工核查：{MISSING_REVIEWER}")
        unresolved = [
            gap
            for gap in policy_targets(req.card)
            if not any(hit.target == gap for hit in verified)
        ]
        gaps.extend(f"{gap.number} {gap.scope.project_code} 制度条件待确认" for gap in unresolved)
        # A different candidate's missing feature cannot invalidate a fully proven one.
        if not result.fit.recommendations:
            gaps.extend(f"{num} 能力待确认" for num in state.solution.unresolved)
        if result.stop != "sufficient":
            gaps.append("方案依据不足：" + result.stop)
        if gaps:
            result.fit.pending_checks = list(dict.fromkeys(gaps))
            result.fit.recommendations = []
            for candidate in result.fit.candidates.values():
                candidate.direct_reuse = False
        diagnosis = DiagnosisResult(
            initial=first,
            solution_fit=result.fit,
            lookup=LookupReport(
                requirement_version_id=req.requirement_version_id,
                stop_reason="no_progress" if gaps else "sufficient",
                history=[],
                unresolved=unresolved,
                verified_policies=verified,
            ),
        )
        state.blocked = []
        state.domain = DomainReport(
            checks=[c.summary() for c in checks],
            gaps=list(dict.fromkeys(gaps)),
            policies=verified,
            manual_review=manual,
        )
        return DomainOutcome(result.stop, result.queries, result.fit, state, diagnosis)
