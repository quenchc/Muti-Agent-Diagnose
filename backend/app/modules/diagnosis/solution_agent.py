"""Bounded, knowledge-only decisions for the solutions expert."""

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from app.modules.diagnosis.agent_contracts import (
    SharedState,
    action_for,
    merge,
)
from app.modules.diagnosis.execution_types import DiagnosisInput, KnowledgeCall, ToolResult
from app.modules.diagnosis.fit_types import DIMENSIONS, CandidateSources, SolutionFit
from app.modules.diagnosis.lookup import MAX_LOOKUP_ROUNDS, policy_targets
from app.modules.diagnosis.progress import ClauseRef, ToolStatus
from app.modules.diagnosis.schemas import Strict
from app.modules.diagnosis.solution_fit import assess, fact_key
from app.modules.models.deepseek import GatewayError

MAX_CONTEXT = 4096
TERMS = {
    "initial": "已有系统 方案 复用",
    "interface": "数据源 接口 接入规范",
    "isolation": "权限隔离 项目过滤 授权条件",
    "alternate": "看板 集成指南 API 数据对接",
    "verify": "适用版本 生效范围 冲突说明",
}


class Strategy(Strict):
    strategy: Literal["initial", "interface", "isolation", "alternate", "verify"]


class Trace(Strict):
    stop: str
    strategies: list[str]
    statuses: list[ToolStatus]
    references: list[str]
    unresolved: list[str]
    conflicts: dict[str, list[str]]
    candidates: dict[str, dict[str, str]]


class SolutionState(SharedState):
    solution: Trace | None = None


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _conflicts(fit):
    conflicts = {}
    for row in fit.rows:
        for code, cell in row.cells.items():
            if any(scope.conflict for part in cell.conditions for scope in part.scopes):
                conflicts.setdefault(code, []).append(row.number)
    return conflicts


def _missing(fit):
    return [
        row
        for row in fit.rows
        if not row.cells or any(cell.status != "supported" for cell in row.cells.values())
    ]


def _dimension(value):
    return value if value in DIMENSIONS else "其他已确认需求"


def _verified_sources(req, result):
    refs = {
        (ref.version_id, ref.region_id)
        for ref in result.evidence_refs
        if isinstance(ref, ClauseRef)
    }
    projects = set(result.scope.project_codes)
    if not projects or not projects <= set(req.card.project_codes):
        raise ValueError("检索范围已改变")
    candidates = result.data.get("candidate_sources", [])
    if not isinstance(candidates, list):
        raise ValueError("候选材料格式无效")
    for raw in candidates:
        source = CandidateSources.model_validate(raw)
        for fact in source.facts:
            expected = fact_key(fact.key, fact.scope)
            if any(
                p.fact_key != expected
                or not p.statement_id
                or p.project_code != fact.scope.project_code
                for p in fact.citations
            ):
                raise ValueError("引用与已登记能力不匹配")
        for proof in [*source.citations, *(p for fact in source.facts for p in fact.citations)]:
            if (
                proof.project_code not in projects
                or proof.system_code != source.code
                or (proof.version_id, proof.region_id) not in refs
            ):
                raise ValueError("无法核对检索引用")
        yield source


@dataclass
class Outcome:
    stop: str
    queries: list[str]
    fit: SolutionFit
    shared: SolutionState


class DecisionLoop:
    """Ephemeral graph state. Durable tool results and ledger receipts drive replay."""

    def __init__(self, request: DiagnosisInput, lookup, decide, checkpoint):
        self.request = request
        self.lookup = lookup
        self.choose = decide
        self.checkpoint = checkpoint
        self.queries = []
        self.strategies = []
        self.statuses = []
        self.refs = set()
        self.sources = []
        self.fit = assess(request.card, request.requirement_version_id, [])
        self.constraints = {"permission": [], "review": []}
        for gap in policy_targets(request.card):
            if gap.number not in self.constraints[gap.priority]:
                self.constraints[gap.priority].append(gap.number)
        self.stop = None
        self.signature = None
        self.pending = None

    def context(self):
        if self.checkpoint:
            self.checkpoint()
        missing = _missing(self.fit)
        conflicts = _conflicts(self.fit)
        if self.fit.recommendations and not conflicts:
            self.stop = "sufficient"
            return
        if len(self.queries) >= 1 + MAX_LOOKUP_ROUNDS:
            self.stop = "limit"
            return
        # Never send free text, document excerpts, identifiers or raw samples to the planner.
        dimensions = sorted({_dimension(c.dimension) for row in missing for c in row.conditions})
        self.context_data = {
            "tools": ["knowledge"],
            "step": len(self.queries),
            "tried": list(self.strategies),
            "last": self.statuses[-1] if self.statuses else None,
            "requirements": [
                [
                    r.number,
                    r.priority,
                    _dimension(r.dimension),
                    r.min_sources,
                    sorted({cell.status for cell in r.cells.values()}),
                ]
                for r in self.fit.rows
            ],
            "missing": [r.number for r in missing],
            "dimensions": dimensions,
            "conflict": bool(conflicts),
            "candidate_count": len(self.fit.candidates),
            "evidence_count": len(self.refs),
            "observation_digest": self.signature,
            "project_count": len(self.request.card.project_codes),
            "constraints": self.constraints,
            "permission_required": bool(
                self.request.card.audiences
                or self.constraints["permission"]
                or self.request.card.multiple_customers
            ),
        }

    def decide(self):
        ctx = self.context_data
        if not self.strategies:
            options = ["initial"]
        elif ctx["conflict"]:
            options = ["verify", "interface"]
        elif ctx["last"] == "no_result":
            options = ["alternate", "interface", "isolation"]
        elif ctx["permission_required"]:
            options = ["isolation", "interface", "verify"]
        else:
            options = ["interface", "alternate", "verify"]
        available = [s for s in options if s not in self.strategies]
        if not available:
            self.stop = "no_progress"
            return
        ctx["available"] = available
        if len(json.dumps(ctx, ensure_ascii=False)) > MAX_CONTEXT:
            self.stop = "context_limit"
            return
        try:
            self.pending = self.choose(ctx) if self.choose else {"strategy": available[0]}
        except GatewayError as exc:
            self.stop = "invalid_action" if exc.kind == "structured_output" else "model_failure"

    def validate(self):
        try:
            strategy = Strategy.model_validate(self.pending).strategy
            if strategy in self.strategies:
                self.stop = "duplicate_query"
                return
            if strategy not in self.context_data["available"]:
                raise ValueError("检索策略不适用")
            req = self.request
            systems = " ".join(sorted(self.fit.candidates)[:3])
            focus = next((row.text for row in _missing(self.fit) if row.priority == "required"), "")
            query = " ".join(
                filter(
                    None, (TERMS[strategy], systems, focus[:300], req.latest_reply, req.card.goal)
                )
            )[:2000].strip()
            action = action_for(
                req,
                "solutions",
                dict(
                    task_id=req.task_id,
                    requirement_version_id=req.requirement_version_id,
                    expert="solutions",
                    kind="CALL_TOOL",
                    reason=TERMS[strategy],
                    call=KnowledgeCall(query=query),
                ),
            )
            self.call = action.call
            self.strategies.append(strategy)
        except ValueError:
            self.stop = "invalid_action"

    def execute(self):
        self.queries.append(self.call.query)
        self.observation: ToolResult = self.lookup(self.call)

    def observe(self):
        result = self.observation
        self.statuses.append(result.status)
        if result.status not in {"ok", "no_result"}:
            self.stop = result.status
            return
        if result.status == "ok":
            try:
                sources = list(_verified_sources(self.request, result))
            except ValueError:
                self.stop = "invalid_evidence"
                return
            self.sources.extend(sources)
            self.refs.update(
                f"{r.version_id}:{r.region_id}"
                for r in result.evidence_refs
                if isinstance(r, ClauseRef)
            )
        self.fit = assess(self.request.card, self.request.requirement_version_id, self.sources)
        # Compare accumulated facts, not retrieval order, duplicate hits or generated prose.
        facts = sorted(
            (
                row.number,
                code,
                part.key,
                fact_key(part.key, scope.scope),
                scope.status,
                scope.conflict,
                sorted(scope.evidence),
            )
            for row in self.fit.rows
            for code, cell in row.cells.items()
            for part in cell.conditions
            for scope in part.scopes
        )
        signature = _digest([sorted(self.refs), sorted(self.fit.evidence), facts])
        if self.signature == signature:
            self.stop = "no_progress"
        self.signature = signature

    def cells(self):
        return {
            code: {row.number: row.cells[code].status for row in self.fit.rows}
            for code in self.fit.candidates
        }

    def finish(self):
        req = self.request
        state = SolutionState(
            task_id=req.task_id, requirement_version_id=req.requirement_version_id
        )
        missing = _missing(self.fit)
        requests = []
        if self.stop in {"no_progress", "limit", "duplicate_query", "insufficient"}:
            unresolved = {row.number for row in missing}
            for expert, subject in [
                ("assets", "coverage"),
                ("compliance", "isolation"),
                ("compliance", "review"),
            ]:
                if expert == "assets":
                    needed = any("覆盖" in row.text or "映射" in row.text for row in missing)
                else:
                    key = "permission" if subject == "isolation" else "review"
                    needed = bool(unresolved.intersection(self.constraints[key]))
                if needed:
                    requests.append(
                        dict(
                            task_id=req.task_id,
                            requirement_version_id=req.requirement_version_id,
                            message_id=f"request-{subject}",
                            plan_id="reuse",
                            plan_version=1,
                            type="REQUEST",
                            correlation_id=subject,
                            subject=subject,
                            sender="solutions",
                            receiver=expert,
                            scope=dict(projects=req.card.project_codes, batch=req.card.batch_id),
                            payload=dict(required_facts=[subject]),
                        )
                    )
        state = merge(req, state, requests)
        state.blocked = ["assets", "compliance"]
        state.solution = Trace(
            stop=self.stop,
            strategies=self.strategies,
            statuses=self.statuses,
            references=sorted(self.refs | set(self.fit.evidence)),
            unresolved=[r.number for r in missing],
            conflicts=_conflicts(self.fit),
            candidates=self.cells(),
        )
        return Outcome(self.stop, self.queries, self.fit, state)
