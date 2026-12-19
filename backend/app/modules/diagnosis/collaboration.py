"""Task-local mailbox. Each queue lease commits at most one graph transition."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Literal

from pydantic import Field

from app.modules.diagnosis.agent_contracts import Message, SharedState, merge
from app.modules.diagnosis.domain_agents import DomainRun, DomainState, policy_query, run_assets
from app.modules.diagnosis.execution_tools import assessed_assets
from app.modules.diagnosis.execution_types import ExpertResult, Observation, RoundResult
from app.modules.diagnosis.fit_types import SolutionFit
from app.modules.diagnosis.lookup import (
    MAX_LOOKUP_ROUNDS,
    PRIORITY,
    LookupGap,
    LookupReport,
    LookupState,
    policy_targets,
)
from app.modules.diagnosis.schemas import Strict
from app.modules.diagnosis.solution_agent import Outcome, _digest

PRIORITIES = {"isolation": "permission", "review": "review", "coverage": "required"}
ROUTES = {"coverage": "assets", "isolation": "compliance", "review": "compliance"}


class Ticket(Strict):
    request: Message
    status: Literal["pending", "dispatched", "answered", "consumed", "stale", "unresolved"] = (
        "pending"
    )
    reason: str | None = None
    reply: Message | None = None
    verified: bool = False


class Board(DomainState):
    basis: str = ""
    fit: SolutionFit | None = None
    lookup: LookupReport | None = None
    # The task primary key and JSONB object keys give one durable slot per request.
    # The worker holds the task row lock while replacing the entire snapshot.
    tickets: dict[str, Ticket] = Field(default_factory=dict)
    plan_versions: dict[str, int] = Field(default_factory=dict)
    evidence: dict[str, dict] = Field(default_factory=dict)
    receipts: dict[str, dict[str, str]] = Field(default_factory=dict)
    late: list[str] = Field(default_factory=list)
    targets: list[LookupGap] = Field(default_factory=list)
    round_number: int = Field(default=0, ge=0, le=MAX_LOOKUP_ROUNDS)
    phase: Literal["start", "route", "domains", "lookup", "done"] = "start"

    def check(self, req):
        super().check(req)
        # Recheck persisted envelopes before a worker can dispatch or consume.
        messages = {m.message_id: m for m in self.messages}
        if len(messages) != len(self.messages):
            raise ValueError("重复消息编号")
        for ticket in self.tickets.values():
            msg = ticket.request
            msg.check(req)
            if (
                msg.type != "REQUEST"
                or messages.get(msg.message_id) != msg
                or msg.scope.batch != req.card.batch_id
                or not set(msg.scope.projects) <= set(req.card.project_codes)
            ):
                raise ValueError("请求范围或关联记录不匹配")
            reply = ticket.reply
            if not reply:
                if ticket.status in {"answered", "consumed"}:
                    raise ValueError("缺少回复")
                continue
            reply.check(req)
            if (
                messages.get(reply.message_id) != reply
                or reply.type != "RESPONSE"
                or (reply.sender, reply.receiver) != (msg.receiver, msg.sender)
                or reply.scope != msg.scope
                or (reply.plan_id, reply.plan_version, reply.subject, reply.correlation_id)
                != (msg.plan_id, msg.plan_version, msg.subject, msg.correlation_id)
                or any(
                    k not in self.evidence or _digest(self.evidence[k]) != k
                    for k in reply.evidence_refs
                )
            ):
                raise ValueError("回复或引用与请求不匹配")


def _cycle(board, msg):
    frontier = [msg.receiver]
    seen = set()
    while frontier:
        expert = frontier.pop()
        if expert == msg.sender:
            return True
        if expert not in seen:
            seen.add(expert)
            frontier.extend(
                t.request.receiver
                for t in board.tickets.values()
                if t.status in {"pending", "dispatched"} and t.request.sender == expert
            )
    return False


def submit(req, board, msg):
    board.check(req)
    msg.check(req)
    if msg.type != "REQUEST":
        raise ValueError("需要协作请求")
    requests = SharedState(
        task_id=req.task_id,
        requirement_version_id=req.requirement_version_id,
        messages=[t.request for t in board.tickets.values()],
    )
    merge(req, requests, [msg])
    key = _digest(
        [
            str(req.task_id),
            str(req.requirement_version_id),
            msg.plan_id,
            msg.plan_version,
            msg.sender,
            msg.receiver,
            msg.subject,
            sorted(set(msg.payload.required_facts)),
            sorted(msg.scope.projects),
            msg.scope.batch,
            board.basis,
        ]
    )
    if key in board.tickets:
        return board.tickets[key]
    ticket = Ticket(request=msg)
    current = board.plan_versions.setdefault(msg.plan_id, msg.plan_version)
    if msg.plan_version > current:
        board.plan_versions[msg.plan_id] = msg.plan_version
        for previous in board.tickets.values():
            if previous.request.plan_id == msg.plan_id and previous.status in {
                "pending",
                "dispatched",
                "answered",
            }:
                previous.status = "stale"
    cycle = _cycle(board, msg)
    board.tickets[key] = ticket
    board.messages.append(msg)
    if msg.plan_version < current:
        ticket.status = "stale"
    elif (
        board.domain
        and msg.receiver == ROUTES.get(msg.subject)
        and msg.payload.required_facts == [msg.subject]
        and set(msg.scope.projects) == set(req.card.project_codes)
        and (msg.subject == "coverage" or not _missing(board, msg.subject))
    ):
        ticket.status = "dispatched"
        _respond(req, board, ticket)
    elif cycle:
        ticket.status = "unresolved"
        ticket.reason = "cycle"
    return ticket


def answer(req, board, ticket, summary, *, basis, refs=(), verified=False):
    board.check(req)
    msg = ticket.request
    msg.check(req)
    if not any(t is ticket for t in board.tickets.values()):
        raise ValueError("无效待办")
    if (
        basis != board.basis
        or ticket.status == "stale"
        or msg.plan_version != board.plan_versions.get(msg.plan_id)
    ):
        if msg.correlation_id not in board.late:
            board.late.append(msg.correlation_id)
        return False
    if ticket.status != "dispatched":
        return False
    ids = []
    for ref in refs:
        key = _digest(ref)
        board.evidence[key] = ref
        if key not in ids:
            ids.append(key)
    if len(ids) > 32:
        summary = "引用超过消息上限，保留缺口"
        ids = []
    reply = Message(
        **(
            msg.model_dump()
            | dict(
                type="RESPONSE",
                message_id="reply-" + _digest(msg.message_id),
                sender=msg.receiver,
                receiver=msg.sender,
                payload=dict(summary=summary),
                evidence_refs=ids,
            )
        )
    )
    ticket.verified = verified and bool(ids)
    ticket.status = "answered"
    ticket.reply = reply
    board.messages.append(reply)
    return True


def consume(board):
    """Resume only the requesting expert. Domain facts cannot prove technical fit."""
    resumed = []
    for ticket in board.tickets.values():
        if ticket.status != "answered":
            continue
        reply = ticket.reply
        inbox = board.receipts.setdefault(reply.receiver, {})
        if reply.correlation_id not in inbox:
            inbox[reply.correlation_id] = reply.payload.summary
            if reply.receiver == "solutions" and board.fit and not ticket.verified:
                # Preserve the capability matrix. An open prerequisite blocks reuse.
                board.fit.pending_checks.append(reply.payload.summary)
                board.fit.recommendations = []
                for candidate in board.fit.candidates.values():
                    candidate.direct_reuse = False
            if reply.receiver not in resumed:
                resumed.append(reply.receiver)
        ticket.status = "consumed"
    board.blocked = sorted(
        {t.request.sender for t in board.tickets.values() if t.status in {"pending", "dispatched"}}
    )
    return resumed


def coverage_reply(req, report):
    summaries = []
    refs = []
    remaining = set(assessed_assets(req.card))
    complete = bool(remaining)
    for check in report.checks:
        if check["tool"] != "mapping":
            continue
        scope = check["scope"]
        facts = check.get("facts", {})
        required = facts.get("required", 0)
        matched = facts.get("matched", 0)
        projects = set(req.card.project_codes)
        expected = {
            (p, name, version)
            for p in projects
            for name, version in (
                (scope["asset"], scope["asset_version"]),
                ("source_project_mapping", facts.get("mapping_version")),
            )
        }
        actual = {(r["project_code"], r["asset"], r["asset_version"]) for r in check["refs"]}
        if (
            check["status"] not in {"ok", "insufficient"}
            or not 0 <= matched <= required
            or not required
            or scope["asset"] not in remaining
            or not req.card.batch_id
            or scope["data_batch_id"] != req.card.batch_id
            or projects != set(scope["project_codes"])
            or actual != expected
        ):
            complete = False
            summaries.append("映射覆盖待确认")
            continue
        remaining.remove(scope["asset"])
        full = matched == required and check["status"] == "ok"
        complete &= full
        label = "完整" if full else "部分"
        summaries.append(
            f"{scope['asset']} {label}覆盖 {matched}/{required}（{matched / required:.2%}）"
        )
        refs.extend(check["refs"])
    if remaining:
        summaries.append("部分资产未核实")
    return "；".join(summaries) or "映射覆盖待确认", refs, complete and not remaining and bool(refs)


def _missing(board, subject):
    return [gap for gap in board.lookup.unresolved if gap.priority == PRIORITIES[subject]]


def _respond(req, board, ticket):
    subject = ticket.request.subject
    if subject == "coverage":
        summary, refs, verified = coverage_reply(req, board.domain)
    else:
        policies = [p for p in board.domain.policies if p.target.priority == PRIORITIES[subject]]
        refs = [r.model_dump(mode="json") for p in policies for r in p.finding.evidence]
        verified = bool(refs) and not _missing(board, subject)
        summary = "已核实适用制度依据" if verified else "制度条件待确认"
        restrictions = [
            c
            for c in board.domain.checks
            if c["tool"] == "metadata"
            and (c.get("facts", {}).get("restricted") or c["status"] == "forbidden")
        ]
        if subject == "isolation" and restrictions:
            refs.extend(r for c in restrictions if c["status"] == "ok" for r in c["refs"])
            verified = False
            summary += "，存在字段限制，明细授权待核实"
    answer(req, board, ticket, summary, basis=board.basis, refs=refs, verified=verified)


@dataclass
class CollaborationRun:
    domains: DomainRun
    board: Board
    inputs: dict

    def run(self, *, checkpoint=None):
        board = self.board
        req = self.domains.solutions.request
        board.check(req)
        if checkpoint:
            checkpoint()
        if board.phase == "start":
            board.basis = _digest(self.inputs)
            result = self.domains.solutions.run(checkpoint=checkpoint)
            board.solution = result.shared.solution
            board.fit = result.fit
            board.round_number = max(0, len(result.queries) - 1)
            for msg in result.shared.messages:
                submit(req, board, msg)
            board.blocked = sorted({t.request.sender for t in board.tickets.values()})
            board.phase = "route"
        elif board.basis != _digest(self.inputs):
            invalidate(board)
        elif board.phase == "route":
            self.route(req)
        elif board.phase == "domains":
            return self.initial_domains(req, checkpoint)
        elif board.phase == "lookup":
            self.investigate(req)
        return None

    def route(self, req):
        board = self.board
        consume(board)
        pending = sorted(
            (t for t in board.tickets.values() if t.status in {"pending", "dispatched"}),
            key=lambda t: PRIORITY[PRIORITIES[t.request.subject]],
        )
        for ticket in pending:
            msg = ticket.request
            if (
                msg.receiver != ROUTES[msg.subject]
                or msg.sender != "solutions"
                or set(msg.scope.projects) != set(req.card.project_codes)
                or msg.payload.required_facts != [msg.subject]
            ):
                raise ValueError("请求与专家职责或范围不符")
            ticket.status = "dispatched"
            if board.domain is None:
                continue
            missing = _missing(board, msg.subject)
            if missing and board.round_number < MAX_LOOKUP_ROUNDS and not ticket.reason:
                board.targets.append(missing[0])
                board.round_number += 1
                board.phase = "lookup"
                return
            if missing and not ticket.reason:
                ticket.reason = "round_limit"
                board.resource_limit = "lookup_round_limit"
            _respond(req, board, ticket)
        if board.domain is None:
            board.phase = "domains"
        else:
            consume(board)
            board.phase = "done"

    def capability_only(self, card):
        return False

    def initial_domains(self, req, checkpoint):
        board = self.board
        run = self.domains
        # Independent initial checks share only the confirmed card and candidate snapshot.
        query = policy_query(req.card, [], board.fit)
        # Ask about both paths up front since metadata may arrive after policy retrieval.
        query.query += " 字段授权限制 项目级聚合使用条件"
        technical = self.capability_only(req.card)
        calls = [c for c in run.calls if not technical or c.tool != "catalog"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            policy_future = pool.submit(run.invoke, "compliance", query)
            checks, gaps = run_assets(req, calls, run.invoke, run.limit, checkpoint, state=board)
            policy = policy_future.result()
        if policy.status != "ok" and not (technical and policy.status == "no_result"):
            gaps.append(f"制度依据：{policy.status}")
        result = run.conclude(
            Outcome(board.solution.stop, [], board.fit, board), board, checks, gaps, policy
        )
        board.lookup = result.diagnosis.lookup
        for ticket in board.tickets.values():
            if ticket.status != "dispatched":
                continue
            subject = ticket.request.subject
            if (
                subject != "coverage"
                and _missing(board, subject)
                and policy.status not in {"failed", "forbidden"}
            ):
                continue
            _respond(req, board, ticket)
        board.blocked = sorted(
            {
                t.request.sender
                for t in board.tickets.values()
                if t.status in {"pending", "dispatched", "answered"}
            }
        )
        board.phase = "route"
        return result

    def investigate(self, req):
        board = self.board
        target = board.targets[-1]
        (ticket,) = [
            t
            for t in board.tickets.values()
            if t.status == "dispatched" and PRIORITIES[t.request.subject] == target.priority
        ]
        if target not in _missing(board, ticket.request.subject) or target not in list(
            policy_targets(req.card)
        ):
            raise ValueError("补查目标不匹配")
        result = self.domains.invoke("compliance", target.tool_call(req.latest_reply), target)
        if result.status == "ok":
            first = RoundResult(
                task_id=req.task_id,
                requirement_version_id=req.requirement_version_id,
                round_number=board.round_number,
                status="ready",
                experts={
                    "compliance": ExpertResult(
                        status=result.status, tools=[Observation(tool="knowledge", result=result)]
                    )
                },
            )
            lookup = LookupState(req.card, first, [])
            for hit in lookup.verified_policies():
                if hit.target == target:
                    board.domain.policies.append(hit)
                    board.lookup.verified_policies.append(hit)
                    board.lookup.unresolved.remove(target)
                    gap = f"{target.number} {target.scope.project_code} 制度条件待确认"
                    if not any(
                        g.number == target.number
                        and g.scope.project_code == target.scope.project_code
                        for g in board.lookup.unresolved
                    ):
                        for gaps in (board.domain.gaps, board.fit.pending_checks):
                            if gap in gaps:
                                gaps.remove(gap)
        if target in board.lookup.unresolved:
            ticket.reason = "no_progress"
        if ticket.reason or not _missing(board, ticket.request.subject):
            _respond(req, board, ticket)
        board.phase = "route"


def invalidate(board):
    for ticket in board.tickets.values():
        if ticket.status in {"pending", "dispatched", "answered"}:
            ticket.status = "stale"
    board.blocked = []
    board.phase = "done"
