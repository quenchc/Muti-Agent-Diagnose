from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import select

from app.modules.diagnosis.models import DiagnosisEvent, DiagnosisTask
from app.modules.diagnosis.schemas import Strict
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.knowledge.api import RegionId
from app.modules.knowledge.citations import link
from app.modules.knowledge.service import published_scope
from app.modules.resources import access
from app.modules.resources.models import DocumentVersion, ReportVersion, RequirementVersion

ExpertName = Literal["solutions", "assets", "compliance"]
ToolStatus = Literal["ok", "no_result", "forbidden", "failed", "insufficient"]
Reason = Literal[
    "waiting_for_input",
    "budget",
    "monthly_budget",
    "task_budget",
    "call_limit",
    "price_unavailable",
    "permissions",
    "temporary_failure",
    "execution_error",
    "incomplete_evidence",
    "in_flight",
    "unknown_receipt",
    "version_changed",
    "rule_changed",
    "rule_applicability_pending",
    "restored_snapshot",
]
EXECUTION_ROUNDS_KEY = "_execution_rounds_started"
LOOKUP_TARGETS_KEY = "_lookup_targets"


class ClauseRef(Strict):
    kind: Literal["clause"] = "clause"
    version_id: UUID
    region_id: RegionId


class DocumentRef(Strict):
    kind: Literal["document"] = "document"
    version_id: UUID
    field_code: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")] | None = None


EvidenceRef = Annotated[ClauseRef | DocumentRef, Field(discriminator="kind")]


class Submitted(Strict):
    kind: Literal["submitted"] = "submitted"


class Status(Strict):
    kind: Literal["status"] = "status"
    state: Literal[
        "queued",
        "running",
        "awaiting_clarification",
        "paused",
        "completed",
        "failed",
        "cancelled",
        "incomplete",
        "rule_paused",
        "manual_confirmation",
    ]
    reason: Reason | None = None


class Expert(Strict):
    kind: Literal["expert"] = "expert"
    expert: ExpertName
    status: Literal["assigned", "running", "completed", "waiting", "failed"]


class Tool(Strict):
    kind: Literal["tool"] = "tool"
    expert: ExpertName
    tool: Literal["knowledge", "assets", "quality", "statistics"]
    status: ToolStatus
    count: Annotated[int | None, Field(ge=0, le=1_000_000)] = None
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=12)


class Lookup(Strict):
    kind: Literal["lookup"] = "lookup"
    round: Annotated[int, Field(ge=1, le=4)]
    status: Literal["running", "completed", "no_progress"]


class Retry(Strict):
    kind: Literal["retry"] = "retry"
    attempt: Annotated[int, Field(ge=1, le=3)]
    reason: Literal["temporary_failure", "budget", "permissions"]


class Clarification(Strict):
    kind: Literal["clarification"] = "clarification"
    clarification_id: UUID
    status: Literal["requested", "replied"]


class ReportReady(Strict):
    kind: Literal["report"] = "report"
    report_version_id: UUID


class RevisionReady(Strict):
    kind: Literal["revision"] = "revision"
    report_version_id: UUID


Update = (
    RevisionReady
    | Submitted
    | Status
    | Expert
    | Tool
    | Lookup
    | Retry
    | Clarification
    | ReportReady
)
TRANSITIONS = {
    "queued": {"running", "awaiting_clarification", "paused", "failed", "cancelled", "rule_paused"},
    "running": {
        "queued",
        "awaiting_clarification",
        "paused",
        "completed",
        "failed",
        "cancelled",
        "incomplete",
        "rule_paused",
        "manual_confirmation",
    },
    "paused": {"queued", "failed", "cancelled"},
    "awaiting_clarification": {"queued", "rule_paused", "cancelled"},
    "incomplete": {"queued", "cancelled"},
    "manual_confirmation": {"queued", "cancelled"},
    "cancelled": {"queued"},
}


def append(session, task, update: Update):
    """Append under the submitting transaction or a held task row lock."""
    payload = update.model_dump(mode="json", exclude_none=True)
    projection = dict(task.progress)
    task.event_sequence += 1
    if isinstance(update, Expert):
        projection["experts"] = projection.get("experts", {}) | {update.expert: update.status}
    elif isinstance(update, Status):
        task.state = update.state
        projection["reason"] = update.reason
    elif isinstance(update, Clarification):
        task.state = "awaiting_clarification" if update.status == "requested" else "queued"
        projection["reason"] = "waiting_for_input" if update.status == "requested" else None
    elif isinstance(update, (Tool, Lookup, Retry, ReportReady)):
        projection[update.kind] = payload
        if isinstance(update, Tool):
            projection["tool_sequence"] = task.event_sequence
    task.progress = projection
    session.add(DiagnosisEvent(task_id=task.id, sequence=task.event_sequence, payload=payload))


def record(session, task_id, update: Status | Expert | Tool | Lookup | Retry):
    """Trusted worker entry point. The update accepts only display fields."""
    if not isinstance(update, (Status, Expert, Tool, Lookup, Retry)):
        raise invalid_input("不支持的诊断进度更新")
    task = session.get(
        DiagnosisTask, UUID(str(task_id)), with_for_update=True, populate_existing=True
    )
    if task is None:
        raise not_found()
    if isinstance(update, Status):
        if task.state == update.state and task.progress.get("reason") == update.reason:
            return
        if task.state != update.state and update.state not in TRANSITIONS.get(task.state, set()):
            raise IdentityError("task_state_changed", "任务状态已变化，无法应用该进度", 409)
    append(session, task, update)


def report_published(session, report):
    task = session.scalar(
        select(DiagnosisTask)
        .where(DiagnosisTask.requirement_version_id == report.requirement_version_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task:
        if "revision_comparison" in report.sections:
            append(session, task, RevisionReady(report_version_id=report.id))
        append(session, task, ReportReady(report_version_id=report.id))


def _report(session, actor_id, task, report_id):
    version = session.get(ReportVersion, UUID(report_id))
    if not version or version.requirement_version_id != task.requirement_version_id:
        return None
    # Report authorization can change independently of the diagnosis.
    try:
        access.require_read(session, actor_id, access.scope_for(session, version))
    except IdentityError as error:
        if error.status != 404:
            raise
        return None
    return {"report_id": version.report_id, "version_no": version.version_no}


def _timeline(session, report_id):
    report = session.get(ReportVersion, UUID(report_id))
    return report.sections.get("revision_comparison", {}).get("timeline", [])


def _evidence(session, actor_id, projects, refs):
    existing = []
    for item in refs:
        version_id = UUID(item["version_id"])
        if item["kind"] == "clause":
            scope = published_scope(actor_id, current=False)
            found = (
                session.execute(
                    scope.where(
                        scope.selected_columns.version_id == version_id,
                        scope.selected_columns.id == item["region_id"],
                        scope.selected_columns.project_code.in_(projects),
                    )
                )
                .mappings()
                .first()
            )
            if found:
                existing.append(
                    {
                        "key": f"{found['version_id']}:{found['id']}",
                        "title": f"{found['filename']} · V{found['version_no']}",
                        "read_url": link(found),
                    }
                )
        elif item["kind"] == "document":
            version = session.get(DocumentVersion, version_id)
            fields = [item["field_code"]] if item.get("field_code") else []
            if (
                version
                and access.source_readable(session, actor_id, version, fields)
                and access.scope_for(session, version).projects <= projects
            ):
                base = f"/api/v1/documents/{version.document_id}/versions/{version.version_no}"
                existing.append(
                    {
                        "key": str(version.id),
                        "title": f"{version.filename} · V{version.version_no}",
                        "read_url": base + "/download",
                    }
                )
    return existing


def project_payload(session, actor_id, task, payload, *, sequence=None):
    """Project a stored update for the current reader, excluding revoked references."""
    if payload["kind"] == "revision":
        if _report(session, actor_id, task, payload["report_version_id"]):
            return {
                "kind": "revision",
                "timeline": _timeline(session, payload["report_version_id"]),
            }
        return None
    if payload["kind"] == "report":
        report = _report(session, actor_id, task, payload["report_version_id"])
        return {"kind": "report", "report": report} if report else None
    if payload["kind"] != "tool":
        return payload
    version = session.get(RequirementVersion, task.requirement_version_id)
    visible = []
    for index, ref in enumerate(payload["evidence"]):
        if hit := _evidence(session, actor_id, set(version.project_codes), [ref]):
            url = f"/api/v1/diagnoses/{task.id}/events/{sequence}/evidence/{index}"
            visible.append(
                {"key": f"{sequence}:{index}", "title": hit[0]["title"], "read_url": url}
            )
    return payload | {"evidence": visible}


def visible_progress(session, actor_id, task):
    projection = {
        key: value
        for key, value in task.progress.items()
        if key not in {"tool", "tool_sequence", "report"} and not key.startswith("_")
    }
    for key in ("tool", "report"):
        if payload := task.progress.get(key):
            visible = project_payload(
                session, actor_id, task, payload, sequence=task.progress.get("tool_sequence")
            )
            if visible:
                projection[key] = visible
                if key == "report" and task.progress.get("_revision_reports"):
                    projection["timeline"] = _timeline(session, payload["report_version_id"])
    return projection


def evidence_target(session, actor_id, task, sequence, index):
    row = session.get(DiagnosisEvent, (task.id, sequence))
    payload = row.payload if row else None
    if payload is None and sequence == task.progress.get("tool_sequence"):
        payload = task.progress.get("tool")
    if not payload or payload["kind"] != "tool" or not 0 <= index < len(payload["evidence"]):
        raise not_found()
    version = session.get(RequirementVersion, task.requirement_version_id)
    visible = _evidence(session, actor_id, set(version.project_codes), [payload["evidence"][index]])
    if not visible:
        raise not_found()
    return visible[0]["read_url"]


def visible_history_keys(session, actor_id, task, after):
    rows = session.execute(
        select(DiagnosisEvent.sequence, DiagnosisEvent.payload)
        .where(
            DiagnosisEvent.task_id == task.id,
            DiagnosisEvent.sequence <= after,
            DiagnosisEvent.payload["kind"].astext == "tool",
        )
        .order_by(DiagnosisEvent.sequence)
    )
    version = session.get(RequirementVersion, task.requirement_version_id)
    projects = set(version.project_codes)
    resolved = {}
    keys = []
    for sequence, payload in rows:
        for index, ref in enumerate(payload["evidence"]):
            identity = tuple(sorted(ref.items()))
            if identity not in resolved:
                resolved[identity] = bool(_evidence(session, actor_id, projects, [ref]))
            if resolved[identity]:
                keys.append(f"{sequence}:{index}")
    return keys
