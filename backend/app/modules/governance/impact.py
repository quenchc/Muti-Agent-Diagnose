import re
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.diagnosis import progress
from app.modules.diagnosis.models import DiagnosisTask, Intake
from app.modules.governance.impact_models import (
    BasisImpactRecord,
    ClauseMappingRevision,
    ReviewPauseReason,
)
from app.modules.governance.models import GovernanceRule
from app.modules.governance.review_service import pause_review_item, resume_review_item
from app.modules.governance.schemas import StrictModel
from app.modules.identity import access as identity
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import Account
from app.modules.knowledge.models import KnowledgeRegion
from app.modules.resources import access as resource_access
from app.modules.resources.models import (
    DocumentVersion,
    ReportEvidence,
    ReportVersion,
    RequirementVersion,
    ReviewItem,
    ReviewTask,
)

CLAUSE_NO_RE = re.compile(r"第\s*([一二三四五六七八九十百0-9]+)\s*条")
AMBIGUOUS_SYNC_RE = re.compile(r"同步|接入|对接")
ACTIVE_DIAGNOSIS_STATES = frozenset({"queued", "running"})
PAUSABLE_REVIEW_STATES = frozenset({"pending_assignment", "in_review", "returned"})

ShortStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00]+$"),
]
ReasonStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000, pattern=r"^[^\x00]+$"),
]


class ClauseMappingEntry(StrictModel):
    old_region_id: ShortStr
    new_region_ids: list[ShortStr] = Field(default_factory=list, max_length=20)
    relation: Literal["unchanged", "substantive_change", "needs_review"]
    dependency_changed: bool = False
    change_summary: str = Field(default="", max_length=1_000)


class ProposeMappingRequest(StrictModel):
    old_version_id: UUID
    new_version_id: UUID


class ConfirmMappingRequest(StrictModel):
    entries: list[ClauseMappingEntry] = Field(min_length=1, max_length=500)
    reason: ReasonStr


class ReviseMappingRequest(StrictModel):
    old_version_id: UUID
    new_version_id: UUID
    entries: list[ClauseMappingEntry] = Field(min_length=1, max_length=500)
    reason: ReasonStr


class ClarifyRuleRequest(StrictModel):
    reply: ReasonStr


def _in_rule_scope(rule: GovernanceRule, version: RequirementVersion) -> bool:
    scope = rule.scope or {}
    projects = scope.get("project_codes") or []
    if projects and not set(projects).intersection(version.project_codes or []):
        return False
    customers = scope.get("customer_codes") or []
    if customers:
        card_customers = (
            version.fields.get("customer_codes", []) if isinstance(version.fields, dict) else []
        )
        if not set(customers).intersection(card_customers):
            return False
    return True


def _screen_card_against_rule(
    version: RequirementVersion, rule: GovernanceRule
) -> tuple[str, list[str], list[str], str | None, str]:
    """Return (verdict, matched_fields, missing_fields, question, summary) per 71A."""
    fields = version.fields if isinstance(version.fields, dict) else {}
    cfg = rule.config or {}
    kind = cfg.get("kind")

    goal = str(fields.get("goal") or "")
    scope_text = str(fields.get("scope_text") or "")
    items_text = " ".join(
        str(row.get("text") or "") for row in (fields.get("items") or []) if isinstance(row, dict)
    )
    quality = fields.get("quality") if isinstance(fields.get("quality"), dict) else {}
    q_ops = set(quality.get("operations") or [])
    q_other = str(quality.get("other") or "")
    q_unknowns = str(quality.get("unknowns") or "")
    categories = set(fields.get("data_categories") or [])
    combined_text = " ".join([goal, scope_text, items_text, q_other, q_unknowns])
    is_cross_customer = (
        bool(fields.get("multiple_customers"))
        or len(fields.get("customer_codes") or []) >= 2
        or "跨客户" in combined_text
    )

    if kind in {"asset_usage_condition", "quality_operation_risk"}:
        target_ops = set(cfg.get("usage_operations") or cfg.get("quality_operations") or [])
        requires_cc = bool(cfg.get("requires_cross_customer"))
        if requires_cc and not is_cross_customer:
            return ("excluded", [], [], None, "需求卡不涉及跨客户场景，规则不适用，原流程继续。")

        mentions_quality = "quality" in categories or "质量" in combined_text
        if target_ops and q_ops.intersection(target_ops):
            matched = (["multiple_customers"] if requires_cc else []) + ["quality.operations"]
            return (
                "hit",
                matched,
                [],
                None,
                f"命中新发布规则 {rule.rule_code} v{rule.version_no}（{rule.name}）："
                f"已确认质量数据操作包含 {', '.join(sorted(q_ops & target_ops))}。",
            )

        ambiguous_sync = mentions_quality and bool(AMBIGUOUS_SYNC_RE.search(combined_text))
        explicit_safe_only = bool(q_ops) and q_ops <= {"read_summary"} and "other" not in q_ops
        if explicit_safe_only and not AMBIGUOUS_SYNC_RE.search(f"{q_other} {q_unknowns}"):
            return (
                "excluded",
                [],
                [],
                None,
                "已确认需求明确仅读取质量汇总，可排除新规则触发条件，原流程继续。",
            )
        if ambiguous_sync or (mentions_quality and not q_ops):
            return (
                "needs_verification",
                [],
                ["quality.operations"],
                "请确认该需求对质量数据是只读汇总还是复制明细？",
                f"新发布规则 {rule.rule_code} v{rule.version_no} 适用性待核实："
                "需求卡仅记录质量数据同步/未明确操作方式，缺少是否复制明细的决定性事实。",
            )
        return ("excluded", [], [], None, "需求卡不涉及受控质量数据操作，原流程继续。")

    if kind == "security_scope_check":
        audiences = fields.get("audiences") or []
        has_detail = any(
            isinstance(row, dict) and row.get("grain") in {"project_detail", "record_detail"}
            for row in audiences
        )
        if has_detail and (is_cross_customer or bool(fields.get("across_projects"))):
            return (
                "hit",
                ["audiences", "across_projects"],
                [],
                None,
                f"命中新发布规则 {rule.rule_code} v{rule.version_no}：涉及跨项目/跨客户明细查看。",
            )
        return ("excluded", [], [], None, "未命中跨边界明细规则条件，原流程继续。")

    return ("excluded", [], [], None, "已核对需求卡结构化字段，未命中新规则条件。")


def _pause_review_for_basis_change(
    session: Session,
    review_task: ReviewTask,
    *,
    source_kind: str,
    source_ref_id: UUID | None,
    mapping_revision_id: UUID | None,
    reason: str,
    moment: datetime,
) -> None:
    if review_task.status in PAUSABLE_REVIEW_STATES:
        review_task.status = "paused"
        review_task.updated_at = moment
        items = list(
            session.scalars(select(ReviewItem).where(ReviewItem.task_id == review_task.id))
        )
        for item in items:
            pause_review_item(session, item, at=moment)
    if review_task.status in PAUSABLE_REVIEW_STATES | {"paused"}:
        already = session.scalar(
            select(ReviewPauseReason.id).where(
                ReviewPauseReason.review_task_id == review_task.id,
                ReviewPauseReason.source_kind == source_kind,
                ReviewPauseReason.source_ref_id == source_ref_id,
                ReviewPauseReason.active.is_(True),
            )
        )
        if already is None:
            session.add(
                ReviewPauseReason(
                    review_task_id=review_task.id,
                    source_kind=source_kind,
                    source_ref_id=source_ref_id,
                    mapping_revision_id=mapping_revision_id,
                    reason=reason,
                    active=True,
                    paused_at=moment,
                )
            )


def screen_published_rule(
    session: Session, rule: GovernanceRule, *, now: datetime | None = None
) -> list[BasisImpactRecord]:
    """Screen confirmed cards, running diagnoses & open reviews on rule publish (71A-74A)."""
    moment = now or datetime.now(UTC)
    versions = list(
        session.scalars(
            select(RequirementVersion).order_by(
                RequirementVersion.confirmed_at.desc(), RequirementVersion.id
            )
        )
    )
    created: list[BasisImpactRecord] = []
    for version in versions:
        if not _in_rule_scope(rule, version):
            continue
        verdict, matched_fields, missing_fields, question, summary = _screen_card_against_rule(
            version, rule
        )

        # Running or queued diagnosis tasks bound to this confirmed version
        diag_tasks = list(
            session.scalars(
                select(DiagnosisTask)
                .where(DiagnosisTask.requirement_version_id == version.id)
                .with_for_update()
            )
        )
        reports = list(
            session.scalars(
                select(ReportVersion).where(ReportVersion.requirement_version_id == version.id)
            )
        )

        for dtask in diag_tasks:
            if verdict == "hit" and dtask.state in ACTIVE_DIAGNOSIS_STATES:
                dtask.state = "rule_paused"
                dtask.basis_pause = {
                    "kind": "rule_hit",
                    "title": "已暂停：命中新审核规则",
                    "rule_id": str(rule.id),
                    "rule_code": rule.rule_code,
                    "rule_version": rule.version_no,
                    "matched_fields": matched_fields,
                    "summary": summary,
                    "paused_at": moment.isoformat(),
                    "in_flight_results": [],
                }
                progress.append(
                    session, dtask, progress.Status(state="rule_paused", reason="rule_changed")
                )
            elif verdict == "needs_verification" and dtask.state in ACTIVE_DIAGNOSIS_STATES:
                dtask.state = "awaiting_clarification"
                dtask.basis_pause = {
                    "kind": "applicability_pending",
                    "title": "已暂停：新规则是否适用待核实",
                    "rule_id": str(rule.id),
                    "rule_code": rule.rule_code,
                    "rule_version": rule.version_no,
                    "missing_fields": missing_fields,
                    "question": question,
                    "summary": summary,
                    "paused_at": moment.isoformat(),
                    "replies": [],
                    "in_flight_results": [],
                }
                progress.append(
                    session,
                    dtask,
                    progress.Status(
                        state="awaiting_clarification", reason="rule_applicability_pending"
                    ),
                )

            rec = BasisImpactRecord(
                source_kind="governance_rule",
                rule_id=rule.id,
                requirement_version_id=version.id,
                diagnosis_task_id=dtask.id,
                verdict=verdict,
                matched_fields=matched_fields,
                missing_fields=missing_fields,
                clarification_question=question,
                summary=summary,
                created_at=moment,
            )
            session.add(rec)
            created.append(rec)

        for rep in reports:
            rtask = session.scalar(
                select(ReviewTask).where(ReviewTask.report_version_id == rep.id).with_for_update()
            )
            if verdict == "hit" and rtask is not None:
                _pause_review_for_basis_change(
                    session,
                    rtask,
                    source_kind="governance_rule",
                    source_ref_id=rule.id,
                    mapping_revision_id=None,
                    reason=summary,
                    moment=moment,
                )
            rec = BasisImpactRecord(
                source_kind="governance_rule",
                rule_id=rule.id,
                requirement_version_id=version.id,
                report_version_id=rep.id,
                review_task_id=rtask.id if rtask else None,
                verdict=verdict,
                matched_fields=matched_fields,
                missing_fields=missing_fields,
                clarification_question=question,
                summary=summary,
                created_at=moment,
            )
            session.add(rec)
            created.append(rec)

        if not diag_tasks and not reports:
            rec = BasisImpactRecord(
                source_kind="governance_rule",
                rule_id=rule.id,
                requirement_version_id=version.id,
                verdict=verdict,
                matched_fields=matched_fields,
                missing_fields=missing_fields,
                clarification_question=question,
                summary=summary,
                created_at=moment,
            )
            session.add(rec)
            created.append(rec)

    session.flush()
    return created


def record_in_flight_receipt(
    session: Session,
    task_id: UUID,
    *,
    step_name: str,
    payload: dict,
    is_summary: bool = False,
) -> dict:
    """Capture late in-flight results on a basis-paused diagnosis without creating a report."""
    task = session.get(DiagnosisTask, task_id, with_for_update=True)
    if task is None:
        raise not_found()
    if task.basis_pause is None or task.state not in {"rule_paused", "awaiting_clarification"}:
        raise IdentityError("task_not_basis_paused", "当前诊断任务未处于依据变化暂停状态", 409)
    updated = dict(task.basis_pause)
    in_flight = list(updated.get("in_flight_results") or [])
    in_flight.append(
        {
            "step": step_name,
            "is_summary": is_summary,
            "payload": payload,
            "received_at": datetime.now(UTC).isoformat(),
            "report_blocked": is_summary,
        }
    )
    updated["in_flight_results"] = in_flight
    task.basis_pause = updated
    session.flush()
    return {
        "task_id": task.id,
        "state": task.state,
        "execution_report_version_id": task.execution_report_version_id,
        "basis_pause": task.basis_pause,
    }


def clarify_rule_applicability(
    session: Session, actor_id: UUID, task_id: UUID, reply_text: str
) -> dict:
    """Resolve 73A applicability_pending clarification without premature dispatch or report."""
    task = session.get(DiagnosisTask, task_id, with_for_update=True)
    if task is None:
        raise not_found()
    intake = session.get(Intake, task.intake_id)
    version = session.get(RequirementVersion, task.requirement_version_id)
    if intake is None or version is None or intake.owner_id != actor_id:
        raise not_found()
    if not resource_access.project_access(session, actor_id, version.project_codes, write=True):
        raise not_found()
    if (
        task.state != "awaiting_clarification"
        or not isinstance(task.basis_pause, dict)
        or task.basis_pause.get("kind") != "applicability_pending"
    ):
        raise IdentityError(
            "not_awaiting_rule_clarification", "当前任务不在新规则适用性澄清状态", 409
        )

    text = reply_text.strip()
    updated = dict(task.basis_pause)
    replies = list(updated.get("replies") or [])
    replies.append({"text": text, "at": datetime.now(UTC).isoformat()})
    updated["replies"] = replies

    confirms_hit = any(kw in text for kw in ("复制明细", "写回原记录", "替代原记录"))
    confirms_exclude = (
        any(kw in text for kw in ("只读汇总", "仅读取汇总", "只看汇总")) and not confirms_hit
    )

    if confirms_hit:
        rule_id = UUID(updated["rule_id"]) if updated.get("rule_id") else None
        task.state = "rule_paused"
        updated["kind"] = "rule_hit"
        updated["title"] = "已暂停：命中新审核规则"
        updated["matched_fields"] = ["quality.operations"]
        updated["summary"] = (
            f"用户澄清确认“{text}”，已命中新规则 {updated.get('rule_code')} "
            f"v{updated.get('rule_version')}，停止后续调用。"
        )
        task.basis_pause = updated
        progress.append(session, task, progress.Status(state="rule_paused", reason="rule_changed"))
        session.add(
            BasisImpactRecord(
                source_kind="governance_rule",
                rule_id=rule_id,
                requirement_version_id=version.id,
                diagnosis_task_id=task.id,
                verdict="hit",
                matched_fields=["quality.operations"],
                summary=updated["summary"],
            )
        )
    elif confirms_exclude:
        task.state = "queued"
        task.basis_pause = None
        task.queued_at = func.clock_timestamp()
        task.execution_generation += 1
        progress.append(session, task, progress.Status(state="queued"))
    else:
        # Still ambiguous (e.g. "就是同步") -> keep paused, zero new dispatches, no report!
        updated["last_unresolved_reply"] = text
        task.basis_pause = updated

    session.flush()
    from app.modules.diagnosis.service import task_view

    return task_view(session, actor_id, task) | {
        "task_id": task.id,
        "execution_report_version_id": task.execution_report_version_id,
    }


def _require_knowledge_publisher(
    session: Session, actor_id: UUID, old_version_id: UUID, new_version_id: UUID
) -> tuple[DocumentVersion, DocumentVersion]:
    if not identity.has_permission(session, actor_id, "publish_knowledge"):
        raise not_found()
    old_ver = session.get(DocumentVersion, old_version_id)
    new_ver = session.get(DocumentVersion, new_version_id)
    if old_ver is None or new_ver is None or old_ver.id == new_ver.id:
        raise not_found()
    if old_ver.document_id != new_ver.document_id:
        raise invalid_input("条款对照须绑定同一知识文档的新旧两个版本")
    from app.modules.knowledge.service import require_source_fields
    from app.modules.resources.models import Document

    doc = session.get(Document, old_ver.document_id)
    if doc is None or not identity.can_access_project(session, actor_id, doc.project_code):
        raise not_found()
    require_source_fields(session, actor_id, doc, old_ver)
    require_source_fields(session, actor_id, doc, new_ver)
    return old_ver, new_ver


def _region_text(region: KnowledgeRegion) -> str:
    verification = region.verification if isinstance(region.verification, dict) else {}
    source = region.source if isinstance(region.source, dict) else {}
    return str(verification.get("text") or source.get("text") or "")


def _region_deps(region: KnowledgeRegion) -> list[str]:
    verification = region.verification if isinstance(region.verification, dict) else {}
    source = region.source if isinstance(region.source, dict) else {}
    raw = (
        verification.get("dependencies")
        or source.get("dependencies")
        or source.get("parser_dependencies")
        or []
    )
    return [str(item) for item in raw if isinstance(item, str) and item]


def _clause_number(text: str) -> str | None:
    match = CLAUSE_NO_RE.search(text)
    return match.group(1) if match else None


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a.strip(), b.strip()).ratio()


def propose_clause_mapping(
    session: Session, actor_id: UUID, old_version_id: UUID, new_version_id: UUID
) -> dict:
    """Suggest old->new clause & appendix candidates without auto-confirming (76A / AC-P7-21)."""
    _require_knowledge_publisher(session, actor_id, old_version_id, new_version_id)
    old_regions = list(
        session.scalars(
            select(KnowledgeRegion)
            .where(KnowledgeRegion.version_id == old_version_id)
            .order_by(KnowledgeRegion.position, KnowledgeRegion.id)
        )
    )
    new_regions = list(
        session.scalars(
            select(KnowledgeRegion)
            .where(KnowledgeRegion.version_id == new_version_id)
            .order_by(KnowledgeRegion.position, KnowledgeRegion.id)
        )
    )
    new_by_id = {reg.id: reg for reg in new_regions}

    # First pass: match each old region to best new region(s) by text + clause number
    raw_matches: dict[str, tuple[list[str], str, str]] = {}
    for old in old_regions:
        old_text = _region_text(old)
        old_no = _clause_number(old_text)
        scored = []
        for new in new_regions:
            new_text = _region_text(new)
            sim = _similarity(old_text, new_text)
            same_no = old_no is not None and _clause_number(new_text) == old_no
            scored.append((sim, same_no, new))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if not scored:
            raw_matches[old.id] = ([], "needs_review", "新版未找到可匹配条款")
            continue
        best_sim, best_same_no, best_new = scored[0]
        # Detect potential split (multiple new clauses share >=0.45 similarity)
        multi = [item[2].id for item in scored if item[0] >= 0.45][:3]
        if best_sim >= 0.92:
            raw_matches[old.id] = (
                [best_new.id],
                "unchanged",
                "正文高度一致（待发布人核实适用范围与附表）",
            )
        elif best_same_no and best_sim < 0.75:
            raw_matches[old.id] = (
                [best_new.id],
                "substantive_change",
                "复用旧编号但正文差异明显，疑似变更适用对象或限制条件",
            )
        elif len(multi) > 1:
            raw_matches[old.id] = (multi, "needs_review", "旧条款疑似拆分为多条新版条款，待核查")
        elif best_sim >= 0.55:
            raw_matches[old.id] = ([best_new.id], "substantive_change", "正文存在修订，请对照核实")
        else:
            raw_matches[old.id] = ([], "needs_review", "无法可靠对应新版条款，待核查")

    entries = []
    for old in old_regions:
        matched_ids, relation, note = raw_matches[old.id]
        deps = _region_deps(old)
        dep_changed = any(
            raw_matches.get(dep, ([], "needs_review", ""))[1] != "unchanged" for dep in deps
        )
        entries.append(
            {
                "old_region_id": old.id,
                "new_region_ids": matched_ids,
                "relation": relation,
                "dependency_changed": dep_changed,
                "change_summary": note,
                "old_excerpt": _region_text(old)[:300],
                "old_dependencies": deps,
                "new_excerpts": [
                    {"region_id": nid, "excerpt": _region_text(new_by_id[nid])[:300]}
                    for nid in matched_ids
                    if nid in new_by_id
                ],
            }
        )

    latest_no = session.scalar(
        select(func.max(ClauseMappingRevision.revision_no)).where(
            ClauseMappingRevision.old_version_id == old_version_id,
            ClauseMappingRevision.new_version_id == new_version_id,
        )
    )
    draft = ClauseMappingRevision(
        old_version_id=old_version_id,
        new_version_id=new_version_id,
        revision_no=(latest_no or 0) + 1,
        status="draft",
        entries=entries,
        reason="系统生成换版候选对照（确认前不用于认定旧报告依据未变）",
        created_by=actor_id,
    )
    session.add(draft)
    session.flush()
    return _mapping_view(draft)


def _extract_report_cited_regions(
    session: Session, report: ReportVersion, old_version_id: UUID
) -> set[str]:
    """Collect all regions of old_version_id cited by a report (plus transitive dependencies)."""
    target_str = str(old_version_id)
    cited: set[str] = set()

    def walk(obj):
        if isinstance(obj, dict):
            vid = obj.get("version_id")
            rid = obj.get("region_id")
            if vid is not None and str(vid) == target_str and isinstance(rid, str) and rid:
                cited.add(rid)
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(report.sections)

    # Also check ReportEvidence rows pointing directly to old_version_id
    has_ev = session.scalar(
        select(ReportEvidence.id).where(
            ReportEvidence.report_version_id == report.id,
            ReportEvidence.document_version_id == old_version_id,
        )
    )
    all_old_regions = {
        reg.id: _region_deps(reg)
        for reg in session.scalars(
            select(KnowledgeRegion).where(KnowledgeRegion.version_id == old_version_id)
        )
    }
    if has_ev is not None and not cited:
        cited.update(all_old_regions.keys())

    # Expand transitive required dependencies (e.g. main clause depends on permission appendix!)
    expanded = set(cited)
    queue = list(cited)
    while queue:
        current = queue.pop()
        for dep in all_old_regions.get(current, []):
            if dep not in expanded:
                expanded.add(dep)
                queue.append(dep)
    return expanded


def _try_auto_resume_review(
    session: Session,
    review_task: ReviewTask,
    report: ReportVersion,
    mapping: ClauseMappingRevision,
    moment: datetime,
) -> bool:
    """Conditionally auto-resume a review paused by a corrected clause mislink (78A/AC-P7-19)."""
    # Resolve pause reasons tied to this (old_version_id) clause mapping
    matched_reasons = list(
        session.scalars(
            select(ReviewPauseReason).where(
                ReviewPauseReason.review_task_id == review_task.id,
                ReviewPauseReason.source_kind == "clause_mapping",
                ReviewPauseReason.source_ref_id == mapping.old_version_id,
                ReviewPauseReason.active.is_(True),
            )
        )
    )
    for reason_row in matched_reasons:
        reason_row.active = False
        reason_row.resolved_at = moment
        reason_row.resolved_by_mapping_revision_id = mapping.id
        reason_row.resolution_note = mapping.reason

    # Precondition 1: task must still be paused (not withdrawn, closed, rejected, approved, open)
    if review_task.status != "paused":
        return False

    # Precondition 2: report's requirement version must STILL be the latest version (not superseded)
    req_ver = session.get(RequirementVersion, report.requirement_version_id)
    if req_ver is None:
        return False
    latest_vno = session.scalar(
        select(func.max(RequirementVersion.version_no)).where(
            RequirementVersion.requirement_id == req_ver.requirement_id
        )
    )
    if latest_vno != req_ver.version_no:
        return False

    # Precondition 3: ZERO other active pause reasons may remain!
    remaining_pauses = session.scalar(
        select(func.count(ReviewPauseReason.id)).where(
            ReviewPauseReason.review_task_id == review_task.id,
            ReviewPauseReason.active.is_(True),
        )
    )
    if remaining_pauses:
        return False

    # Precondition 4: every paused item's reviewer must still be active with role + project access
    items = list(
        session.scalars(
            select(ReviewItem).where(ReviewItem.task_id == review_task.id).with_for_update()
        )
    )
    paused_items = [item for item in items if item.status == "paused"]
    if not paused_items:
        return False
    scope = resource_access.scope_for(session, report)
    for item in paused_items:
        if item.assignee_id is None:
            return False
        account = session.get(Account, item.assignee_id)
        if account is None or not account.active:
            return False
        if item.role not in identity.account_roles(session, account.id):
            return False
        item_projects = item.project_codes or list(scope.projects)
        if not resource_access.project_access(session, account.id, item_projects):
            return False

    # All preconditions met -> resume each paused item preserving exact remaining business days!
    for item in paused_items:
        resume_review_item(session, item, at=moment)
    if any(it.status == "returned" for it in items):
        review_task.status = "returned"
    elif any(it.status == "unassigned" for it in items):
        review_task.status = "pending_assignment"
    else:
        review_task.status = "in_review"
    review_task.updated_at = moment
    record(
        session,
        mapping.confirmed_by,
        "review.task.auto_resume",
        "review_task",
        review_task.id,
        f"条款对照修订 v{mapping.revision_no} 证实原依据未实质变化：{mapping.reason}",
        after={
            "mapping_revision_id": str(mapping.id),
            "status": review_task.status,
            "resumed_items": [str(it.id) for it in paused_items],
        },
    )
    return True


def _screen_reports_for_mapping(
    session: Session, mapping: ClauseMappingRevision, *, now: datetime
) -> list[dict]:
    """Screen all reports citing old_version_id against confirmed mapping revision (75A/77A/78A)."""
    entries_by_old = {entry["old_region_id"]: entry for entry in mapping.entries}
    reports = list(
        session.scalars(select(ReportVersion).order_by(ReportVersion.created_at, ReportVersion.id))
    )
    impacts = []
    for report in reports:
        dependent = _extract_report_cited_regions(session, report, mapping.old_version_id)
        if not dependent:
            continue
        changed_regions = []
        uncertain_regions = []
        for rid in sorted(dependent):
            entry = entries_by_old.get(rid)
            if entry is None or entry.get("relation") == "needs_review":
                uncertain_regions.append(rid)
            elif entry.get("relation") == "substantive_change" or entry.get("dependency_changed"):
                changed_regions.append(rid)

        if changed_regions:
            verdict = "needs_rediagnosis"
            summary = (
                f"所依赖条款或必要附表发生实质变化（{', '.join(changed_regions)}），需重新诊断。"
            )
        elif uncertain_regions:
            verdict = "needs_check"
            summary = (
                f"所依赖条款换版后无法可靠对应（{', '.join(uncertain_regions)}），标为待核查。"
            )
        else:
            verdict = "preserved"
            summary = "已确认所依赖条款与必要附表无实质变化，保留原报告结论。"

        rtask = session.scalar(
            select(ReviewTask).where(ReviewTask.report_version_id == report.id).with_for_update()
        )
        auto_resumed = False
        if rtask is not None:
            if verdict in {"needs_rediagnosis", "needs_check"}:
                _pause_review_for_basis_change(
                    session,
                    rtask,
                    source_kind="clause_mapping",
                    source_ref_id=mapping.old_version_id,
                    mapping_revision_id=mapping.id,
                    reason=summary,
                    moment=now,
                )
            elif verdict == "preserved":
                auto_resumed = _try_auto_resume_review(session, rtask, report, mapping, now)

        rec = BasisImpactRecord(
            source_kind="clause_mapping",
            mapping_revision_id=mapping.id,
            requirement_version_id=report.requirement_version_id,
            report_version_id=report.id,
            review_task_id=rtask.id if rtask else None,
            verdict=verdict,
            matched_fields=changed_regions,
            missing_fields=uncertain_regions,
            summary=summary,
            created_at=now,
        )
        session.add(rec)
        session.flush()
        impacts.append(
            {
                "impact_id": rec.id,
                "report_version_id": report.id,
                "review_task_id": rtask.id if rtask else None,
                "mapping_revision_id": mapping.id,
                "mapping_revision_no": mapping.revision_no,
                "verdict": verdict,
                "changed_regions": changed_regions,
                "uncertain_regions": uncertain_regions,
                "summary": summary,
                "auto_resumed": auto_resumed,
            }
        )
    return impacts


def _validate_mapping_entries(
    session: Session,
    old_version_id: UUID,
    new_version_id: UUID,
    entries: list[ClauseMappingEntry],
) -> None:
    old_ids = set(
        session.scalars(
            select(KnowledgeRegion.id).where(KnowledgeRegion.version_id == old_version_id)
        )
    )
    new_ids = set(
        session.scalars(
            select(KnowledgeRegion.id).where(KnowledgeRegion.version_id == new_version_id)
        )
    )
    for entry in entries:
        if entry.old_region_id not in old_ids:
            raise invalid_input(f"旧版本条款 {entry.old_region_id} 不存在")
        for nid in entry.new_region_ids:
            if nid not in new_ids:
                raise invalid_input(f"新版本条款 {nid} 不存在")


def confirm_clause_mapping(
    session: Session,
    actor_id: UUID,
    mapping_id: UUID,
    payload: ConfirmMappingRequest,
    *,
    now: datetime | None = None,
) -> dict:
    mapping = session.get(ClauseMappingRevision, mapping_id, with_for_update=True)
    if mapping is None:
        raise not_found()
    _require_knowledge_publisher(session, actor_id, mapping.old_version_id, mapping.new_version_id)
    if mapping.status == "confirmed":
        raise IdentityError(
            "mapping_already_confirmed", "该对照修订已确认，如需更正请新建修订", 409
        )
    _validate_mapping_entries(
        session, mapping.old_version_id, mapping.new_version_id, payload.entries
    )

    moment = now or datetime.now(UTC)
    mapping.entries = [entry.model_dump(mode="json") for entry in payload.entries]
    mapping.reason = payload.reason
    mapping.status = "confirmed"
    mapping.confirmed_by = actor_id
    mapping.confirmed_at = moment
    session.flush()

    impacts = _screen_reports_for_mapping(session, mapping, now=moment)
    record(
        session,
        actor_id,
        "knowledge.clause_mapping.confirm",
        "clause_mapping_revision",
        mapping.id,
        payload.reason,
        after={
            "old_version_id": str(mapping.old_version_id),
            "new_version_id": str(mapping.new_version_id),
            "revision_no": mapping.revision_no,
            "impact_count": len(impacts),
        },
    )
    return _mapping_view(mapping, impacts=impacts)


def revise_clause_mapping(
    session: Session,
    actor_id: UUID,
    payload: ReviseMappingRequest,
    *,
    now: datetime | None = None,
) -> dict:
    """Create & confirm a new mapping revision for the SAME (old, new) doc pair (77A / AC-P7-20)."""
    _require_knowledge_publisher(session, actor_id, payload.old_version_id, payload.new_version_id)
    _validate_mapping_entries(
        session, payload.old_version_id, payload.new_version_id, payload.entries
    )
    latest = session.scalar(
        select(ClauseMappingRevision)
        .where(
            ClauseMappingRevision.old_version_id == payload.old_version_id,
            ClauseMappingRevision.new_version_id == payload.new_version_id,
        )
        .order_by(ClauseMappingRevision.revision_no.desc())
        .limit(1)
        .with_for_update()
    )
    moment = now or datetime.now(UTC)
    revision = ClauseMappingRevision(
        old_version_id=payload.old_version_id,
        new_version_id=payload.new_version_id,
        revision_no=(latest.revision_no if latest else 0) + 1,
        status="confirmed",
        entries=[entry.model_dump(mode="json") for entry in payload.entries],
        reason=payload.reason,
        previous_revision_id=latest.id if latest else None,
        created_by=actor_id,
        confirmed_by=actor_id,
        confirmed_at=moment,
    )
    session.add(revision)
    session.flush()

    impacts = _screen_reports_for_mapping(session, revision, now=moment)
    record(
        session,
        actor_id,
        "knowledge.clause_mapping.revise",
        "clause_mapping_revision",
        revision.id,
        payload.reason,
        after={
            "old_version_id": str(revision.old_version_id),
            "new_version_id": str(revision.new_version_id),
            "revision_no": revision.revision_no,
            "previous_revision_id": str(revision.previous_revision_id)
            if revision.previous_revision_id
            else None,
            "impact_count": len(impacts),
        },
    )
    return _mapping_view(revision, impacts=impacts)


def report_basis_impacts(session: Session, report_version_id: UUID) -> dict:
    """Summarize historical & current basis-change impacts + original review status for a report."""
    records = list(
        session.scalars(
            select(BasisImpactRecord)
            .where(BasisImpactRecord.report_version_id == report_version_id)
            .order_by(BasisImpactRecord.created_at.desc(), BasisImpactRecord.id)
        )
    )
    # Keep latest verdict per (source_kind, rule_id or old_version_id) while returning full history
    mapping_ids = [r.mapping_revision_id for r in records if r.mapping_revision_id]
    mappings = (
        {
            m.id: m
            for m in session.scalars(
                select(ClauseMappingRevision).where(ClauseMappingRevision.id.in_(mapping_ids))
            )
        }
        if mapping_ids
        else {}
    )
    rule_ids = [r.rule_id for r in records if r.rule_id]
    rules = (
        {
            r.id: r
            for r in session.scalars(select(GovernanceRule).where(GovernanceRule.id.in_(rule_ids)))
        }
        if rule_ids
        else {}
    )

    history = []
    latest_by_source: dict[tuple, dict] = {}
    for rec in records:
        mapping = mappings.get(rec.mapping_revision_id) if rec.mapping_revision_id else None
        rule = rules.get(rec.rule_id) if rec.rule_id else None
        entry = {
            "id": rec.id,
            "source_kind": rec.source_kind,
            "rule_id": rec.rule_id,
            "rule_code": rule.rule_code if rule else None,
            "rule_version": rule.version_no if rule else None,
            "mapping_revision_id": rec.mapping_revision_id,
            "mapping_revision_no": mapping.revision_no if mapping else None,
            "verdict": rec.verdict,
            "matched_fields": rec.matched_fields,
            "missing_fields": rec.missing_fields,
            "clarification_question": rec.clarification_question,
            "summary": rec.summary,
            "created_at": rec.created_at,
        }
        history.append(entry)
        source_key = (
            ("rule", rec.rule_id)
            if rec.source_kind == "governance_rule"
            else ("doc", mapping.old_version_id if mapping else rec.mapping_revision_id)
        )
        if source_key not in latest_by_source:
            latest_by_source[source_key] = entry

    current = list(latest_by_source.values())
    needs_rediagnosis = any(item["verdict"] in {"hit", "needs_rediagnosis"} for item in current)
    needs_check = any(item["verdict"] in {"needs_verification", "needs_check"} for item in current)
    rtask = session.scalar(
        select(ReviewTask).where(ReviewTask.report_version_id == report_version_id)
    )
    return {
        "needs_rediagnosis": needs_rediagnosis,
        "needs_check": needs_check,
        "original_review_status": rtask.status if rtask else None,
        "original_review_closed_at": rtask.closed_at if rtask else None,
        "current": current,
        "history": history,
    }


def review_pause_reasons(session: Session, review_task_id: UUID) -> list[dict]:
    """Return active and resolved pause reasons for a review task (78A traceability)."""
    rows = list(
        session.scalars(
            select(ReviewPauseReason)
            .where(ReviewPauseReason.review_task_id == review_task_id)
            .order_by(ReviewPauseReason.paused_at.desc(), ReviewPauseReason.id)
        )
    )
    rev_ids = {
        rid
        for row in rows
        for rid in (row.mapping_revision_id, row.resolved_by_mapping_revision_id)
        if rid is not None
    }
    revs = (
        {
            rev.id: rev.revision_no
            for rev in session.scalars(
                select(ClauseMappingRevision).where(ClauseMappingRevision.id.in_(rev_ids))
            )
        }
        if rev_ids
        else {}
    )
    return [
        {
            "id": row.id,
            "source_kind": row.source_kind,
            "source_ref_id": row.source_ref_id,
            "mapping_revision_id": row.mapping_revision_id,
            "mapping_revision_no": revs.get(row.mapping_revision_id)
            if row.mapping_revision_id
            else None,
            "reason": row.reason,
            "active": row.active,
            "paused_at": row.paused_at,
            "resolved_at": row.resolved_at,
            "resolved_by_mapping_revision_id": row.resolved_by_mapping_revision_id,
            "resolved_by_mapping_revision_no": revs.get(row.resolved_by_mapping_revision_id)
            if row.resolved_by_mapping_revision_id
            else None,
            "resolution_note": row.resolution_note,
        }
        for row in rows
    ]


def list_clause_mappings(
    session: Session, actor_id: UUID, old_version_id: UUID, new_version_id: UUID
) -> list[dict]:
    """List all clause mapping revisions (draft & confirmed) for a document version pair."""
    _require_knowledge_publisher(session, actor_id, old_version_id, new_version_id)
    rows = list(
        session.scalars(
            select(ClauseMappingRevision)
            .where(
                ClauseMappingRevision.old_version_id == old_version_id,
                ClauseMappingRevision.new_version_id == new_version_id,
            )
            .order_by(ClauseMappingRevision.revision_no.desc(), ClauseMappingRevision.id)
        )
    )
    if not rows:
        return []
    rev_ids = [row.id for row in rows]
    impacts_by_rev: dict[UUID, list[dict]] = {rev_id: [] for rev_id in rev_ids}
    for rec in session.scalars(
        select(BasisImpactRecord)
        .where(BasisImpactRecord.mapping_revision_id.in_(rev_ids))
        .order_by(BasisImpactRecord.created_at.desc(), BasisImpactRecord.id)
    ):
        if rec.mapping_revision_id in impacts_by_rev:
            impacts_by_rev[rec.mapping_revision_id].append(
                {
                    "impact_id": rec.id,
                    "report_version_id": rec.report_version_id,
                    "review_task_id": rec.review_task_id,
                    "verdict": rec.verdict,
                    "changed_regions": rec.matched_fields,
                    "uncertain_regions": rec.missing_fields,
                    "summary": rec.summary,
                    "created_at": rec.created_at,
                }
            )
    return [_mapping_view(row, impacts=impacts_by_rev[row.id]) for row in rows]


def _mapping_view(mapping: ClauseMappingRevision, *, impacts: list[dict] | None = None) -> dict:
    data = {
        "id": mapping.id,
        "old_version_id": mapping.old_version_id,
        "new_version_id": mapping.new_version_id,
        "revision_no": mapping.revision_no,
        "status": mapping.status,
        "entries": mapping.entries,
        "reason": mapping.reason,
        "previous_revision_id": mapping.previous_revision_id,
        "created_by": mapping.created_by,
        "confirmed_by": mapping.confirmed_by,
        "confirmed_at": mapping.confirmed_at,
        "created_at": mapping.created_at,
    }
    if impacts is not None:
        data["impacts"] = impacts
    return data
