from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError
from pydantic_core import to_jsonable_python
from sqlalchemy.exc import SQLAlchemyError

from app.modules.assets import batch_store, batch_tools
from app.modules.assets.delivery_models import CustomPeriod, Month, Quarter
from app.modules.assets.preview import list_asset_versions
from app.modules.assets.quality_admin_models import Snapshot
from app.modules.assets.quality_rule_validation import field_scopes
from app.modules.assets.template_schema import LABELS
from app.modules.diagnosis.domain_tools import (
    AggregateCall,
    MappingCall,
    MetadataCall,
    inspect_asset,
)
from app.modules.diagnosis.execution_types import (
    AssetRef,
    CatalogCall,
    DiagnosisInput,
    KnowledgeCall,
    PreviewCall,
    QualityCall,
    QualityRef,
    StatisticsCall,
    ToolCall,
    ToolName,
    ToolResult,
    ToolScope,
)
from app.modules.diagnosis.fit_sources import collect_candidates, collect_policies
from app.modules.diagnosis.progress import ClauseRef, ExpertName
from app.modules.diagnosis.reliability import transient
from app.modules.diagnosis.schemas import Card
from app.modules.identity.errors import IdentityError
from app.modules.knowledge import pipeline
from app.modules.knowledge.api import RetrievalQuery

CATEGORY_ASSESSED_ASSETS = {
    "milestone": "milestone",
    "research": "research_task",
    "production": "production_batch",
    "quality": "quality_record",
}


def assessed_assets(card: Card):
    return tuple(
        dict.fromkeys(
            CATEGORY_ASSESSED_ASSETS[category]
            for category in card.data_categories
            if category in CATEGORY_ASSESSED_ASSETS
        )
    ) or (("project",) if "catalog" in card.data_categories else ())


def unavailable(status, message, *, retryable=False):
    return ToolResult(status=status, scope=ToolScope(), limitations=[message], retryable=retryable)


def knowledge(
    session, actor_id, request, manifest, call: KnowledgeCall, *, target=None, corpus_id=None
):
    options = {"corpus_id": corpus_id} if corpus_id is not None else {}
    result = pipeline.execute(
        session,
        actor_id,
        RetrievalQuery(
            query=call.query,
            project_codes=[target.scope.project_code] if target else request.card.project_codes,
            system_code=target.candidate if target else None,
        ),
        **options,
    )
    state = result["state"]
    if state == "scope_changed":
        return unavailable("forbidden", "检索期间的授权范围或证据版本已变化")
    status, message = {
        "ready": ("ok", None),
        "no_result": ("no_result", "当前检索范围未发现相关条款"),
        "indexing": ("insufficient", "检索索引仍在构建"),
        "needs_verification": ("insufficient", "命中的条款出处待核实"),
        "needs_clarification": ("insufficient", "术语或适用系统需要澄清"),
        "budget_exhausted": ("insufficient", "检索上下文限额内没有可用摘录"),
    }.get(state, ("failed", "检索服务暂不可用"))
    context = result["context"]
    refs = {(row["version_id"], row["region_id"]) for row in context}
    limitations = [message] if message else []
    if state == "ready" and (
        result["keyword_status"] != "ready" or result["vector_status"] != "ready"
    ):
        status = "insufficient"
        limitations.append("索引覆盖或检索通道不完整")
    return ToolResult(
        status=status,
        retryable=state in {"sources_unavailable", "rerank_unavailable", "budget_unavailable"},
        scope=ToolScope(project_codes=result["project_codes"], system_code=result["system_code"]),
        data=to_jsonable_python(
            {
                "state": state,
                "options": result["options"],
                **({"evaluation_trace": result["trace"]} if "trace" in result else {}),
                "passages": [
                    {
                        "project_code": row["project_code"],
                        "system_code": row.get("system_code"),
                        "text": row["text"],
                        "citation": row["citation"],
                    }
                    for row in context
                ],
            }
        ),
        evidence_refs=[
            ClauseRef(version_id=version, region_id=region) for version, region in sorted(refs)
        ],
        limitations=limitations,
    )


def catalog(session, actor_id, request, manifest, call: CatalogCall):
    projects = request.card.project_codes
    requested_assets = assessed_assets(request.card)
    include_all = "catalog" in request.card.data_categories
    entries, refs = [], []
    for project in projects:
        items = list_asset_versions(
            session,
            actor_id,
            project,
            allow_quality_only=bool(manifest and manifest["kind"] == "anomaly"),
        )
        for item in items:
            asset = item["asset_code"]
            if not include_all and asset not in requested_assets:
                continue
            if manifest:
                bound = manifest["assets"].get(asset)
                if not bound or bound["version"] not in item["versions"]:
                    continue
                version = bound["version"]
            else:
                version = item["versions"][0]
            snapshot = Snapshot(version=version, project_codes=[project])
            fields = sorted(field_scopes(session, actor_id, asset, snapshot)[0].active)
            entries.append(
                {
                    "asset": asset,
                    "label": item["label"],
                    "project_code": project,
                    "version": version,
                    "fields": [{"code": code, "label": LABELS[code]} for code in fields],
                }
            )
            refs.append(AssetRef(project_code=project, asset=asset, asset_version=version))
    limitations = []
    if not entries:
        limitations.append("所查的授权范围内没有可用的资产目录条目")
    found = {(entry["project_code"], entry["asset"]) for entry in entries}
    missing = [
        (project, asset)
        for project in projects
        for asset in requested_assets
        if (project, asset) not in found
    ]
    if entries and missing:
        limitations.append("部分已确认项目与数据类别缺少可用的目录条目")
    if not manifest:
        limitations.append("目录展示各项目最近登记的可读版本，数据检查需要确认批次")
    return ToolResult(
        status="no_result" if not entries else "insufficient" if missing else "ok",
        scope=ToolScope(project_codes=projects, data_batch_id=request.card.batch_id),
        data={
            "assets": entries,
            "gaps": [{"project_code": code, "asset": asset} for code, asset in missing],
        },
        evidence_refs=refs,
        limitations=limitations,
    )


def preview(session, actor_id, request, manifest, call: PreviewCall):
    data = batch_tools.bound_preview(session, actor_id, manifest, call.asset, call.project_code)
    if not data["columns"]:
        return unavailable("insufficient", "当前项目的样例预览没有可读字段")
    version = data["version"]
    return ToolResult(
        status="ok" if data["rows"] else "no_result",
        scope=ToolScope(
            project_codes=[call.project_code],
            data_batch_id=request.card.batch_id,
            asset=call.asset,
            asset_version=version,
            fields=[column["code"] for column in data["columns"]],
        ),
        data=to_jsonable_python(data),
        evidence_refs=[
            AssetRef(
                project_code=call.project_code,
                asset=call.asset,
                asset_version=version,
                row_ref=row["row_ref"],
            )
            for row in data["rows"]
        ],
        limitations=["受控样例仅用于查看可读字段与记录，不能代表全量质量"],
    )


def quality(session, actor_id, request, manifest, call: QualityCall):
    data = batch_tools.bound_quality(
        session,
        actor_id,
        request.requirement_version_id,
        manifest,
        call.asset,
        batch_tools.BoundQualityRequest(rule_id=call.rule_id),
    )
    state = data["status"]
    status = {
        "completed": "ok",
        "limited": "insufficient",
        "incomplete": "insufficient",
        "failed": "failed",
    }[state]
    limitations = [data["reason"]] if data.get("reason") else []
    if state == "limited":
        limitations.append("存在无法核验的记录，请参阅检查范围和局限")
    if data["summary"] and data["summary"]["rate_status"] == "no_applicable":
        status = "no_result"
        limitations.append("当前范围没有适用记录")
    return ToolResult(
        status=status,
        scope=ToolScope(
            project_codes=data["project_codes"],
            data_batch_id=request.card.batch_id,
            asset=call.asset,
            asset_version=data["asset_version"],
        ),
        data=to_jsonable_python(data),
        evidence_refs=[QualityRef(check_id=data["check_id"])],
        limitations=limitations,
    )


def statistics(session, actor_id, request, manifest, call: StatisticsCall):
    period = request.card.period
    try:
        if period.kind == "custom":
            bound_period = CustomPeriod(kind="custom", start=period.start, end=period.end)
        elif period.kind == "month":
            year, month = period.value.split("-", 1)
            bound_period = Month(kind="month", year=int(year), month=int(month))
        else:
            year, quarter = period.value.split("-Q", 1)
            bound_period = Quarter(kind="quarter", year=int(year), quarter=int(quarter))
    except ValueError:
        return unavailable("insufficient", "确认卡缺少有效的准时交付统计期间")
    data = batch_tools.bound_statistics(
        session, actor_id, manifest, batch_tools.BoundStatRequest(period=bound_period)
    )
    projects = list(data["projects"])
    adequate = all(item["coverage_state"] == "verified" for item in data["projects"].values())
    version = data["milestone_version"]
    return ToolResult(
        status="ok" if adequate else "insufficient",
        scope=ToolScope(
            project_codes=projects,
            data_batch_id=request.card.batch_id,
            asset="milestone",
            asset_version=version,
        ),
        data=to_jsonable_python(data),
        evidence_refs=[
            AssetRef(project_code=code, asset="milestone", asset_version=version)
            for code in projects
        ]
        if data["coverage_batch_id"]
        else [],
        limitations=[] if adequate else ["部分项目或期间的统计覆盖待核实"],
    )


@dataclass(frozen=True)
class RegisteredTool:
    experts: frozenset[ExpertName]
    execute: Callable[..., ToolResult]


TOOLS: dict[ToolName, RegisteredTool] = {
    "knowledge": RegisteredTool(frozenset({"solutions", "compliance"}), knowledge),
    "catalog": RegisteredTool(frozenset({"assets"}), catalog),
    "preview": RegisteredTool(frozenset({"assets"}), preview),
    "quality": RegisteredTool(frozenset({"assets"}), quality),
    "statistics": RegisteredTool(frozenset({"assets"}), statistics),
}


def execute_domain_tool(session, actor_id, request, manifest, expert, call):
    """Only invoked from the pinned domain graph, outside the legacy plan schema."""
    card = request.card
    if (
        expert != "assets"
        or not isinstance(call, (MetadataCall, MappingCall, AggregateCall))
        or not card.project_codes
        or call.asset not in assessed_assets(card)
        or (isinstance(call, AggregateCall) and not card.needs_delivery_rate)
    ):
        return unavailable("forbidden", "未授权的专家、资产或指标")
    if not manifest or not card.batch_id:
        return unavailable("insufficient", "未确认数据批次，缺少生产依据")
    try:
        with session.begin_nested():
            current = batch_store.read_manifest(
                session, actor_id, card.project_codes, card.batch_id
            )
            if current != manifest:
                return unavailable("forbidden", "批次、范围或版本不匹配")
            if current["kind"] != "ordinary":
                return unavailable("insufficient", "异常检查批次不能作为生产依据")
            return inspect_asset(session, actor_id, current, call)
    except IdentityError:
        return unavailable("forbidden", "无权核验该项目、字段或版本")
    except SQLAlchemyError as error:
        return unavailable("failed", "工具执行失败", retryable=transient(error))


def execute_tool(
    session,
    actor_id: UUID,
    request: DiagnosisInput,
    manifest,
    expert,
    call: ToolCall,
    *,
    target=None,
    retrieved_only=False,
    corpus_id=None,
):
    registered = TOOLS[call.tool]
    card = request.card
    if target and (
        target.expert != expert
        or target.tool_call(request.latest_reply) != call
        or (
            isinstance(call, KnowledgeCall)
            and (not target.scope or target.scope.project_code not in card.project_codes)
        )
    ):
        return unavailable("forbidden", "补查调用超出确认的缺口范围")
    if expert not in registered.experts or (
        isinstance(call, PreviewCall) and call.project_code not in card.project_codes
    ):
        return unavailable("forbidden", "工具或项目超出该专家的授权范围")
    if isinstance(call, (PreviewCall, QualityCall)) and call.asset not in assessed_assets(card):
        return unavailable("forbidden", "资产超出已确认需求的数据类别")
    if isinstance(call, PreviewCall) and "preview" not in card.expected_outputs:
        return unavailable("insufficient", "需求未确认样例预览")
    if isinstance(call, QualityCall) and not card.needs_quality_check:
        return unavailable("insufficient", "需求未确认数据质量检查")
    if isinstance(call, StatisticsCall) and not (card.needs_delivery_rate and card.period):
        return unavailable("insufficient", "需求未确认准时交付统计及期间")
    if isinstance(call, (PreviewCall, QualityCall, StatisticsCall)):
        asset = "milestone" if isinstance(call, StatisticsCall) else call.asset
        if not manifest or manifest["batch_id"] != card.batch_id or asset not in manifest["assets"]:
            return unavailable("insufficient", "已确认的批次缺少该资产版本")
    if not card.project_codes:
        return unavailable("forbidden", "没有已确认的项目范围")
    try:
        with session.begin_nested():
            args = (session, actor_id, request, manifest, call)
            options = {"corpus_id": corpus_id} if corpus_id is not None else {}
            result = (
                knowledge(*args, target=target, **options)
                if isinstance(call, KnowledgeCall)
                else registered.execute(*args)
            )
            if (
                expert == "solutions"
                and isinstance(call, KnowledgeCall)
                and result.status != "forbidden"
            ):
                evaluation_inputs = []
                candidates = collect_candidates(
                    session,
                    actor_id,
                    card,
                    result.data.get("passages", []),
                    target=target,
                    retrieved_only=retrieved_only,
                    input_capture=evaluation_inputs,
                    **options,
                )
                result.data["evaluation_inputs"] = to_jsonable_python(evaluation_inputs)
                result.data["candidate_sources"] = [
                    source.model_dump(mode="json") for source in candidates
                ]
                result.scope = ToolScope(
                    project_codes=[target.scope.project_code] if target else card.project_codes,
                    system_code=target.candidate if target else None,
                )
                if candidates and result.status == "no_result":
                    result.status = "insufficient"
                    result.limitations = ["混合检索未命中相关段落，矩阵使用已登记的可读能力材料"]
                refs = {(ref.version_id, ref.region_id) for ref in result.evidence_refs}
                refs.update(
                    (proof.version_id, proof.region_id)
                    for source in candidates
                    for proof in source.citations
                )
                result.evidence_refs = [
                    ClauseRef(version_id=version, region_id=region)
                    for version, region in sorted(refs)
                ]
            if (
                expert == "compliance"
                and isinstance(call, KnowledgeCall)
                and result.status != "forbidden"
            ):
                hits = [ref for ref in result.evidence_refs if isinstance(ref, ClauseRef)]
                evaluation_inputs = []
                policies = collect_policies(
                    session,
                    actor_id,
                    card,
                    hits,
                    target=target,
                    input_capture=evaluation_inputs,
                    **options,
                )
                result.data["evaluation_inputs"] = to_jsonable_python(evaluation_inputs)
                result.data["policies"] = [policy.model_dump(mode="json") for policy in policies]
                refs = {(ref.version_id, ref.region_id) for ref in result.evidence_refs}
                refs.update(
                    (proof.ref.version_id, proof.ref.region_id)
                    for policy in policies
                    for proof in policy.proofs
                )
                result.evidence_refs = [
                    ClauseRef(version_id=version, region_id=region)
                    for version, region in sorted(refs)
                ]
            return result
    except IdentityError as error:
        if error.status in {403, 404}:
            return unavailable("forbidden", "工具所需权限或授权范围内的资源不可用")
        if error.status == 422:
            return unavailable("insufficient", "已确认范围内缺少工具所需的可用参数或依据")
        return unavailable("failed", "工具执行失败")
    except SQLAlchemyError as error:
        return unavailable("failed", "工具执行失败", retryable=transient(error))
    except ValidationError:
        return unavailable("failed", "工具执行失败")
