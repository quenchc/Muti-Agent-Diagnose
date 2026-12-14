import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from app.modules.diagnosis.execution_types import (
    AssetRef,
    CatalogCall,
    KnowledgeCall,
    PreviewCall,
    QualityCall,
    Reference,
    RoundResult,
    StatisticsCall,
    ToolCall,
)
from app.modules.diagnosis.fit_types import (
    CandidateSources,
    FitScope,
    SolutionFit,
    independent_source_count,
)
from app.modules.diagnosis.progress import ClauseRef, ExpertName
from app.modules.diagnosis.schemas import Card, Strict
from app.modules.diagnosis.solution_fit import assess, requirements

Priority = Literal["permission", "review", "required", "negotiable"]
StopReason = Literal["sufficient", "no_progress", "budget", "round_limit"]
PRIORITY = {"permission": 0, "review": 1, "required": 2, "negotiable": 3}
MAX_LOOKUP_ROUNDS = 4
PERMISSION = re.compile(r"权限|授权|隔离|查看人群|访问范围|查看.{0,8}(?:明细|详情)|谁.{0,5}可查看")
REVIEW = re.compile(
    r"必审|(?:审核|审批|审查|评审)(?:路径|流程)|(?:必须|必需|须经|需经|通过|经过).{0,16}(?:审核|审批|审查|评审)"
)


class SourceProof(Strict):
    document_id: UUID
    ref: ClauseRef
    origin: str | None = None
    citation: dict | None = None


class PolicyFinding(Strict):
    key: str
    scope: FitScope
    status: Literal["verified", "unknown", "conflict"]
    value: str | None = None
    proofs: list[SourceProof] = Field(default_factory=list)


class LookupGap(Strict):
    expert: ExpertName
    priority: Priority
    key: str
    label: str
    number: str | None = None
    scope: FitScope | None = None
    candidate: str | None = None
    min_sources: Literal[1, 2] = 1
    asset_call: ToolCall | None = None

    def tool_call(self, clarification: str = "") -> ToolCall:
        if self.asset_call:
            return self.asset_call
        topic = (
            "生效制度 查看人群 适用范围" if self.expert == "compliance" else "系统能力已审核说明"
        )
        text = " ".join(part for part in (self.label, self.candidate, topic, clarification) if part)
        return KnowledgeCall(query=text[:2000])


class Finding(Strict):
    status: Literal["unknown", "partial", "conflict", "verified", "unsupported"] = "unknown"
    value: str | None = None
    source_count: Annotated[int, Field(ge=0, le=2)] = 0
    evidence: list[Reference] = Field(default_factory=list)
    asset_fields: list[str] = Field(default_factory=list)


class LookupStep(Strict):
    round: Annotated[int, Field(ge=1, le=MAX_LOOKUP_ROUNDS)]
    target: LookupGap
    before: Finding
    after: Finding
    inspected: list[ClauseRef] = Field(default_factory=list, max_length=12)
    execution_failed: bool = False
    change: (
        Literal[
            "fact_verified",
            "conflict_resolved",
            "candidate_excluded",
            "scope_narrowed",
            "independent_source",
        ]
        | None
    ) = None


class VerifiedPolicy(Strict):
    target: LookupGap
    finding: Finding


class LookupReport(Strict):
    requirement_version_id: UUID
    stop_reason: StopReason
    history: list[LookupStep] = Field(max_length=MAX_LOOKUP_ROUNDS)
    unresolved: list[LookupGap]
    verified_policies: list[VerifiedPolicy] = Field(default_factory=list)
    clarification: str | None = None


class DiagnosisResult(Strict):
    initial: RoundResult
    solution_fit: SolutionFit | None
    lookup: LookupReport
    pause_reason: str | None = None
    required_reservation: str | None = None
    reservation_ceilings: tuple[int, int] | None = None
    lookup_rounds: list[RoundResult] = Field(default_factory=list, exclude=True)
    report_inputs: list[dict] | None = Field(default=None, exclude=True)

    @property
    def history(self):
        return self.lookup.history

    @property
    def unresolved(self):
        return self.lookup.unresolved

    @property
    def stop_reason(self):
        return self.lookup.stop_reason

    @property
    def clarification(self):
        return self.lookup.clarification

    def report_sections(self) -> dict:
        sections = {"targeted_lookup": self.lookup.model_dump(mode="json")}
        if self.solution_fit is not None:
            sections["solution_fit"] = self.solution_fit.model_dump(mode="json")
        return sections


def policy_targets(card: Card):
    for row in requirements(card):
        for condition in row.conditions:
            if condition.dimension == "权限隔离" or PERMISSION.search(condition.label):
                priority = "permission"
            elif REVIEW.search(condition.label):
                priority = "review"
            else:
                continue
            for scope in row.scopes:
                yield LookupGap(
                    expert="compliance",
                    priority=priority,
                    key=condition.key,
                    label=condition.label,
                    scope=scope,
                    number=row.number,
                    min_sources=row.min_sources,
                )


def _source_key(scope: FitScope):
    return scope.project_code, scope.customer_code


def _settled(gap: LookupGap, finding: Finding) -> bool:
    return finding.status == "unsupported" or (
        finding.status == "verified" and finding.source_count >= gap.min_sources
    )


def change_for(gap: LookupGap, before: Finding, after: Finding):
    if _settled(gap, after) and not _settled(gap, before):
        if before.status == "conflict":
            return "conflict_resolved"
        if after.status == "unsupported":
            return "candidate_excluded"
        if before.status == "verified" and gap.min_sources == 2:
            return "independent_source"
        return "fact_verified"
    if (
        gap.min_sources == 2
        and after.status == "verified"
        and after.source_count > before.source_count
    ):
        return "scope_narrowed"  # A first reviewed source leaves only corroboration open.
    if before.status == "unknown" and after.status == "partial" and after.evidence:
        return "scope_narrowed"
    if before.status == "conflict" and after.status == "partial" and after.evidence:
        return "scope_narrowed"
    return None


class LookupState:
    def __init__(self, card: Card, first: RoundResult, assets: list[ToolCall]):
        self.card = card
        self.first = first
        self.fit = first.solution_fit
        solutions = first.experts.get("solutions")
        self.limits = [
            message
            for tool in (solutions.tools if solutions else [])
            if tool.result.status != "ok"
            for message in tool.result.limitations
        ]
        self.sources: dict[str, CandidateSources] = {}
        self.policies: dict[tuple, PolicyFinding] = {}
        selected_assets = [
            call
            for call in assets
            if not isinstance(call, CatalogCall)
            or "assets" in card.expected_outputs
            or ("reuse" in card.expected_outputs and card.data_categories)
        ]
        self.assets = [
            LookupGap(
                expert="assets", priority="required", key=call.tool, label=label, asset_call=call
            )
            for call in selected_assets
            for label in [self._asset_label(call)]
        ]
        self.asset_evidence: dict[str, Finding] = {}
        self.add(first)

    @staticmethod
    def _asset_label(call):
        if isinstance(call, PreviewCall):
            return f"{call.project_code} 的 {call.asset} 样例预览"
        if isinstance(call, QualityCall):
            return f"{call.asset} 的质量检查"
        return "准时交付统计" if isinstance(call, StatisticsCall) else "数据资产目录"

    def add(self, result: RoundResult, target: LookupGap | None = None):
        for expert, review in result.experts.items():
            for tool in review.tools:
                if expert == "solutions":
                    for content in tool.result.data.get("candidate_sources", []):
                        self._add_candidate(CandidateSources.model_validate(content), target)
                elif expert == "compliance":
                    for content in tool.result.data.get("policies", []):
                        finding = PolicyFinding.model_validate(content)
                        if target and (finding.key, finding.scope) != (target.key, target.scope):
                            continue
                        self.policies[(finding.key, _source_key(finding.scope))] = finding
                elif tool.result.status == "ok":
                    for gap in self.assets:
                        call = gap.asset_call
                        if tool.tool != call.tool or (target and gap != target):
                            continue
                        scope = tool.result.scope
                        if (
                            isinstance(call, (PreviewCall, QualityCall))
                            and call.asset != scope.asset
                        ):
                            continue
                        if (
                            isinstance(call, PreviewCall)
                            and call.project_code not in scope.project_codes
                        ):
                            continue
                        self.asset_evidence[gap.label] = Finding(
                            status="verified",
                            source_count=1,
                            evidence=list(
                                {
                                    (
                                        ref.project_code,
                                        ref.asset,
                                        ref.asset_version,
                                    ): ref.model_copy(update={"row_ref": None})
                                    for ref in tool.result.evidence_refs
                                    if isinstance(ref, AssetRef)
                                }.values()
                            )
                            if isinstance(call, PreviewCall)
                            else tool.result.evidence_refs,
                            asset_fields=scope.fields if isinstance(call, PreviewCall) else [],
                        )
        if target is not None and target.expert == "solutions" and self.sources:
            self.fit = assess(
                self.card, self.first.requirement_version_id, self.sources.values(), self.limits
            )

    def final_fit(self, gaps: list[LookupGap]) -> SolutionFit | None:
        if not self.fit:
            return None
        pending = [
            gap.label
            for gap in gaps
            if gap.expert == "assets" or gap.priority in ("permission", "review")
        ]
        if not pending:
            return self.fit
        fit = self.fit.model_copy(deep=True)
        fit.pending_checks = list(dict.fromkeys(pending))
        fit.limitations.append("直接复用仍需核实：" + "、".join(fit.pending_checks))
        fit.recommendations = []
        for candidate in fit.candidates.values():
            candidate.direct_reuse = False
        return fit

    def verified_policies(self) -> list[VerifiedPolicy]:
        return [
            VerifiedPolicy(target=gap, finding=finding)
            for gap in policy_targets(self.card)
            if _settled(gap, finding := self.finding(gap))
        ]

    def report_inputs(self):
        return [
            proof.model_dump(mode="json") | {"status": "verified"}
            for source in self.sources.values()
            for proof in source.citations
        ] + [
            proof.citation
            for policy in self.policies.values()
            for proof in policy.proofs
            if proof.citation is not None
        ]

    def _add_candidate(self, source: CandidateSources, target: LookupGap | None):
        if target:
            if target.candidate and target.candidate != source.code:
                return
            found = [
                fact
                for fact in source.facts
                if (fact.key, fact.scope) == (target.key, target.scope)
            ]
            if not found:
                return
            source = source.model_copy(update={"facts": found})
        old = self.sources.get(source.code)
        if old is None:
            self.sources[source.code] = source
        else:
            if target:
                old.facts = [
                    fact
                    for fact in old.facts
                    if (fact.key, fact.scope) != (target.key, target.scope)
                ]
            old.facts.extend(source.facts)
            old.citations = list(
                {proof.key: proof for proof in [*old.citations, *source.citations]}.values()
            )

    def pending(self) -> list[LookupGap]:
        # Keep catalog observations for candidates discovered in later rounds.
        # Only request extra proof for an actual reuse recommendation unless
        # the user explicitly requested the catalog itself.
        require_catalog = "assets" in self.card.expected_outputs or bool(
            self.fit and self.fit.recommendations
        )
        gaps = list(policy_targets(self.card))
        gaps.extend(
            gap
            for gap in self.assets
            if require_catalog or not isinstance(gap.asset_call, CatalogCall)
        )
        for row in self.fit.rows if self.fit else ():
            for condition in row.conditions:
                # An access rule is a separate check even if a candidate has a filtering feature.
                permission = condition.dimension == "权限隔离" or PERMISSION.search(condition.label)
                review = REVIEW.search(condition.label)
                if (permission or review) and not row.cells:
                    continue
                for candidate in row.cells or {None: None}:
                    for scope in row.scopes:
                        gaps.append(
                            LookupGap(
                                expert="solutions",
                                priority=row.priority,
                                key=condition.key,
                                label=condition.label,
                                candidate=candidate,
                                number=row.number,
                                scope=scope,
                                min_sources=row.min_sources,
                            )
                        )
        return sorted(
            (gap for gap in gaps if not _settled(gap, self.finding(gap))),
            key=lambda gap: (PRIORITY[gap.priority], gap.number or "", gap.candidate or ""),
        )

    def finding(self, target: LookupGap) -> Finding:
        if target.expert == "assets":
            return self.asset_evidence.get(target.label, Finding())
        if target.expert == "compliance":
            record = self.policies.get((target.key, _source_key(target.scope)))
            if record:
                return Finding(
                    status=record.status,
                    value=record.value,
                    evidence=list(
                        {
                            (proof.ref.version_id, proof.ref.region_id): proof.ref
                            for proof in record.proofs
                        }.values()
                    ),
                    source_count=independent_source_count(
                        (proof.document_id, proof.origin) for proof in record.proofs
                    )
                    if record.status == "verified"
                    else 0,
                )
            return Finding()
        matches = (
            [
                scoped
                for row in self.fit.rows
                if row.number == target.number
                for code, cell in row.cells.items()
                if target.candidate is None or code == target.candidate
                for condition in cell.conditions
                if condition.key == target.key
                for scoped in condition.scopes
                if scoped.scope == target.scope
            ]
            if self.fit
            else []
        )
        for scoped in sorted(
            matches,
            key=lambda entry: (
                {"supported": 0, "unsupported": 1, "partial": 2, "unknown": 3}[
                    entry.fact_status or entry.status
                ],
                -entry.source_count,
            ),
        ):
            state = scoped.fact_status or scoped.status
            return Finding(
                status="conflict"
                if scoped.conflict
                else "verified"
                if state == "supported"
                else state,
                source_count=scoped.source_count,
                evidence=[
                    ClauseRef(version_id=proof.version_id, region_id=proof.region_id)
                    for ref in scoped.evidence
                    if (proof := self.fit.evidence.get(ref))
                ],
            )
        return Finding()


def clarification_for(gaps: list[LookupGap]) -> str | None:
    if not gaps:
        return None
    labels = list(dict.fromkeys(gap.label for gap in gaps))
    questions = "、".join(label[:160] for label in labels[:3])
    return f"请补充可核实的依据及适用范围，帮助确认{questions}。"
