"""Version-one collaboration contracts. Only the worker supplies authority and evidence."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.modules.diagnosis.execution_types import (
    AssetRef,
    DiagnosisInput,
    PreviewCall,
    QualityCall,
    QualityRef,
    Reference,
    StatisticsCall,
    ToolCall,
    ToolResult,
)
from app.modules.diagnosis.progress import ExpertName
from app.modules.diagnosis.schemas import Strict, Utterance
from app.modules.resources.api import ProjectCode

CONFIG_KEY = "_execution_profile"
STATE_KEY = "_collaboration"
SOLUTION_GRAPH = "collaborative-solutions-v1"
DOMAIN_GRAPH = "collaborative-domains-v1"
REVISION_GRAPH = "collaborative-revisions-v1"
COMM_GRAPH = "collaborative-messages-v1"
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")]
Version = Annotated[int, Field(strict=True, ge=1)]
StateVersion = Annotated[int, Field(strict=True, ge=1, le=1)]
Mode = Literal["legacy", "collaborative"]


class Profile(Strict):
    mode: Mode
    state_version: StateVersion
    graph_version: Literal[
        "legacy-v1",
        "collaborative-mock-v1",
        "collaborative-solutions-v1",
        "collaborative-domains-v1",
        "collaborative-messages-v1",
        "collaborative-revisions-v1",
    ]

    @model_validator(mode="after")
    def supported(self):
        if (self.mode == "legacy") != (self.graph_version == "legacy-v1"):
            raise ValueError("执行模式和图版本不匹配")
        return self


def new_profile(
    mode: str, *, solutions=False, domains=False, communication=False, revisions=False
) -> Profile:
    graph = "legacy-v1"
    if mode == "collaborative":
        graph = "collaborative-mock-v1"
        if solutions:
            graph = DOMAIN_GRAPH if domains else SOLUTION_GRAPH
            if domains and communication:
                graph = REVISION_GRAPH if revisions else COMM_GRAPH
    return Profile(
        mode=mode,
        state_version=1,
        graph_version=graph,
    )


def profile(progress: dict) -> Profile:
    if CONFIG_KEY not in progress:
        if STATE_KEY in progress:
            raise ValueError("协作状态缺少执行版本")
        return new_profile("legacy")
    saved = Profile.model_validate(progress[CONFIG_KEY])
    if saved.mode == "legacy" and STATE_KEY in progress:
        raise ValueError("旧任务不能读取协作状态")
    return saved


class Bound(Strict):
    task_id: UUID
    requirement_version_id: UUID

    def check(self, request: DiagnosisInput):
        if (self.task_id, self.requirement_version_id) != (
            request.task_id,
            request.requirement_version_id,
        ):
            raise ValueError("任务或需求版本不匹配")


class Scope(Strict):
    projects: list[ProjectCode] = Field(min_length=1, max_length=50)
    batch: Identifier | None = None


class Payload(Strict):
    required_facts: list[Identifier] = Field(default_factory=list, max_length=32)
    summary: Utterance | None = None


class Message(Bound):
    message_id: Identifier
    plan_id: Identifier
    plan_version: Version
    sender: ExpertName
    receiver: ExpertName
    type: Literal["REQUEST", "RESPONSE", "FINDING", "CONSTRAINT", "CONFLICT", "REVISION"]
    correlation_id: Identifier
    subject: Identifier
    scope: Scope
    payload: Payload
    evidence_refs: list[Identifier] = Field(default_factory=list, max_length=32)
    priority: Literal["high", "normal", "low"] = "normal"
    status: Literal["pending"] = "pending"

    @model_validator(mode="after")
    def meaningful(self):
        if self.sender == self.receiver or len(set(self.scope.projects)) != len(
            self.scope.projects
        ):
            raise ValueError("无效接收方或项目范围")
        if self.type == "REQUEST":
            if not self.payload.required_facts:
                raise ValueError("请求缺少所需事实")
        elif not self.payload.summary or self.payload.required_facts:
            raise ValueError("消息需要摘要")
        if self.type in {"FINDING", "CONSTRAINT"} and not self.evidence_refs:
            raise ValueError("事实和约束必须有可核实的引用")
        return self


MESSAGE_ACTIONS = {
    "REQUEST_HELP": "REQUEST",
    "PUBLISH_FINDING": "FINDING",
    "PUBLISH_CONSTRAINT": "CONSTRAINT",
    "REVISE": "REVISION",
}


class Action(Bound):
    expert: ExpertName
    kind: Literal[
        "CALL_TOOL",
        "REQUEST_HELP",
        "PUBLISH_FINDING",
        "PUBLISH_CONSTRAINT",
        "REVISE",
        "ASK_USER",
        "FINISH",
        "BLOCKED",
    ]
    reason: Utterance
    call: ToolCall | None = None
    message: Message | None = None
    evidence_refs: list[Identifier] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def one_operation(self):
        if (self.kind == "CALL_TOOL") != (self.call is not None):
            raise ValueError("工具参数与动作不符")
        if MESSAGE_ACTIONS.get(self.kind) != (self.message.type if self.message else None):
            raise ValueError("消息类型与动作不符")
        return self


class Evidence(Bound):
    """One server-resolved reference from a currently readable tool observation."""

    result: ToolResult
    reference: Reference


def _refs(request, refs, evidence, projects):
    for ref in refs:
        entry = evidence.get(ref) if evidence else None
        if entry is None:
            raise ValueError("证据不存在或不可读")
        entry.check(request)
        result = entry.result
        scope = result.scope
        if (
            result.status != "ok"
            or entry.reference not in result.evidence_refs
            or not scope.project_codes
            or not set(scope.project_codes) <= set(projects)
            or scope.data_batch_id not in (None, request.card.batch_id)
        ):
            raise ValueError("证据范围不匹配")
        source = entry.reference
        if isinstance(source, QualityRef) and not scope.data_batch_id:
            raise ValueError("质量检查缺少批次")
        if isinstance(source, AssetRef) and (
            source.project_code not in scope.project_codes
            or scope.data_batch_id != request.card.batch_id
            or scope.asset not in (None, source.asset)
            or scope.asset_version not in (None, source.asset_version)
        ):
            raise ValueError("资产引用不匹配")


def _message(request, msg, evidence):
    msg.check(request)
    if (
        not set(msg.scope.projects) <= set(request.card.project_codes)
        or msg.scope.batch != request.card.batch_id
    ):
        raise ValueError("消息超出已确认范围")
    _refs(request, msg.evidence_refs, evidence, msg.scope.projects)


def action_for(
    request: DiagnosisInput,
    expert: ExpertName,
    raw: dict,
    evidence: Mapping[str, Evidence] | None = None,
) -> Action:
    from app.modules.diagnosis.execution_tools import TOOLS, assessed_assets

    action = Action.model_validate(raw)
    action.check(request)
    card = request.card
    if action.expert != expert or not card.project_codes:
        raise ValueError("专家或项目范围无效")
    _refs(request, action.evidence_refs, evidence, card.project_codes)
    if msg := action.message:
        _message(request, msg, evidence)
        if msg.type in {"CONFLICT", "REVISION"} and not msg.evidence_refs:
            raise ValueError("冲突或修订必须引用来源")
        if msg.sender != expert:
            raise ValueError("不能代表其他专家发送消息")
    if call := action.call:
        if expert not in TOOLS[call.tool].experts:
            raise ValueError("专家无权调用该工具")
        if isinstance(call, (PreviewCall, QualityCall)) and call.asset not in assessed_assets(card):
            raise ValueError("资产超出已确认范围")
        if isinstance(call, PreviewCall) and (
            call.project_code not in card.project_codes or "preview" not in card.expected_outputs
        ):
            raise ValueError("未确认预览范围")
        if isinstance(call, QualityCall) and (
            not card.needs_quality_check or call.rule_id != "unique"
        ):
            raise ValueError("未确认质量检查规则")
        if isinstance(call, StatisticsCall) and not (card.needs_delivery_rate and card.period):
            raise ValueError("未确认统计期间")
        if isinstance(call, (PreviewCall, QualityCall, StatisticsCall)) and not card.batch_id:
            raise ValueError("缺少已确认批次")
    return action


class SharedState(Bound):
    state_version: StateVersion = 1
    messages: list[Message] = Field(default_factory=list)
    blocked: list[ExpertName] = Field(default_factory=list)


def _order(msg, requests):
    # A reply inherits the request's scheduling position even if its priority differs.
    anchor = requests[msg.correlation_id] if msg.type == "RESPONSE" else msg
    return (
        ("high", "normal", "low").index(anchor.priority),
        msg.plan_id,
        msg.plan_version,
        msg.correlation_id,
        msg.type != "REQUEST",
        msg.message_id,
    )


def merge(
    request: DiagnosisInput,
    state: SharedState,
    updates: Iterable[dict],
    evidence: Mapping[str, Evidence] | None = None,
) -> SharedState:
    """Validate the whole parallel batch before returning a new snapshot."""
    state.check(request)
    messages = {}
    requests = {}
    for msg in [*state.messages, *(Message.model_validate(raw) for raw in updates)]:
        _message(request, msg, evidence)
        if messages.setdefault(msg.message_id, msg) != msg:
            raise ValueError("同一消息编号出现不同内容")
        if msg.type == "REQUEST" and requests.setdefault(msg.correlation_id, msg) != msg:
            raise ValueError("关联编号已绑定其他请求")
    for msg in messages.values():
        if msg.type != "RESPONSE":
            continue
        original = requests.get(msg.correlation_id)
        if (
            not original
            or (msg.receiver, msg.sender, msg.plan_id, msg.plan_version, msg.subject)
            != (
                original.sender,
                original.receiver,
                original.plan_id,
                original.plan_version,
                original.subject,
            )
            or not set(msg.scope.projects) <= set(original.scope.projects)
        ):
            raise ValueError("回复与原请求不匹配")
    ordered = sorted(messages.values(), key=lambda msg: _order(msg, requests))
    return state.model_copy(update={"messages": ordered}).model_copy(deep=True)


@dataclass(frozen=True)
class Simulation:
    """B1 never dispatches tools or publishes a report."""

    request: DiagnosisInput
    state: SharedState

    def run(self, *, checkpoint=None) -> SharedState:
        if checkpoint:
            checkpoint()
        state = merge(self.request, self.state, [])
        blocked = []
        for expert in ("solutions", "assets", "compliance"):
            action = action_for(
                self.request,
                expert,
                dict(
                    task_id=state.task_id,
                    requirement_version_id=state.requirement_version_id,
                    expert=expert,
                    kind="BLOCKED",
                    reason="模拟调度，尚未启用专家执行",
                ),
            )
            blocked.append(action.expert)
        return state.model_copy(update={"blocked": blocked})
