from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.governance.assignment import suggest_assignments
from app.modules.governance.calendar import (
    SECONDS_PER_WORKDAY,
    compute_due_at,
    load_calendar,
    work_seconds_between,
)
from app.modules.governance.schemas import (
    ROLE_LABELS,
    EvidenceRef,
    ReviewRole,
    ReviewTriggerAssessment,
    RuleVersionRef,
    StrictModel,
    TriggeredReviewRole,
)
from app.modules.identity import access as identity
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import Account
from app.modules.knowledge.service import published_scope
from app.modules.resources import access as resource_access
from app.modules.resources.models import (
    Report,
    ReportVersion,
    RequirementVersion,
    ReviewItem,
    ReviewItemEntry,
    ReviewMaterial,
    ReviewOpinion,
    ReviewTask,
)
from app.modules.resources.reviews import _pinned_materials

TERMINAL_TASK_STATES = frozenset({"approved", "rejected", "withdrawn", "closed"})
OPEN_ITEM_STATES = frozenset({"open", "unassigned"})
CLOSABLE_ITEM_STATES = frozenset({"open", "unassigned", "paused"})
NonEmpty = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000, pattern=r"^[^\x00]+$"),
]
ShortItem = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=300, pattern=r"^[^\x00]+$"),
]


class TriggerInput(StrictModel):
    role: ReviewRole
    asset_code: ShortItem | None = None
    project_codes: list[ShortItem] = Field(default_factory=list, max_length=50)
    reasons: list[NonEmpty] = Field(default_factory=list, max_length=20)
    gaps: list[NonEmpty] = Field(default_factory=list, max_length=20)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=30)
    rule_refs: list[RuleVersionRef] = Field(default_factory=list, max_length=20)


class StartReviewRequest(StrictModel):
    report_version_id: UUID
    triggers: list[TriggerInput] | None = None
    material_ids_by_role: dict[ReviewRole, list[UUID]] = Field(default_factory=dict)


class SubmitOpinionRequest(StrictModel):
    action: Literal["approve", "return_for_info", "reject"]
    comments: NonEmpty
    asset_code: ShortItem | None = None
    entry_id: UUID | None = None
    missing_materials: list[ShortItem] = Field(default_factory=list, max_length=30)
    required_conditions: list[ShortItem] = Field(default_factory=list, max_length=30)
    evidence_basis: list[ShortItem] = Field(default_factory=list, max_length=30)


class ReassignItemRequest(StrictModel):
    assignee_id: UUID
    reason: NonEmpty


class WithdrawReviewRequest(StrictModel):
    reason: NonEmpty


def _usernames(session: Session, account_ids) -> dict[UUID, str]:
    ids = {item for item in account_ids if item is not None}
    if not ids:
        return {}
    return {
        acc.id: acc.username for acc in session.scalars(select(Account).where(Account.id.in_(ids)))
    }


def _readable_clause_keys(session: Session, actor_id: UUID) -> set[tuple[str, str]]:
    scope = published_scope(actor_id).subquery()
    rows = session.execute(select(scope.c.version_id, scope.c.id)).all()
    return {(str(v), str(r)) for v, r in rows}


def _filter_evidence(
    evidence_refs: list[dict],
    readable_clauses: set[tuple[str, str]],
) -> list[dict]:
    visible = []
    for ref in evidence_refs or []:
        version_id = ref.get("version_id")
        region_id = ref.get("region_id")
        if version_id and region_id:
            if (str(version_id), str(region_id)) not in readable_clauses:
                continue
        visible.append(ref)
    return visible


def _build_triggers(
    report: ReportVersion,
    scope: resource_access.VersionScope,
    explicit: list[TriggerInput] | None,
) -> list[TriggeredReviewRole]:
    if explicit is not None:
        return [
            TriggeredReviewRole(
                role=item.role,
                role_label=ROLE_LABELS[item.role],
                asset_code=item.asset_code if item.role == "data_owner" else None,
                project_codes=sorted(set(item.project_codes or list(scope.projects))),
                reasons=list(item.reasons) or [f"触发{ROLE_LABELS[item.role]}必需审核"],
                evidence_refs=list(item.evidence_refs),
                gaps=list(item.gaps),
                rule_refs=list(item.rule_refs),
                assignment_status="unassigned",
            )
            for item in explicit
        ]
    gov = report.sections.get("governance") if isinstance(report.sections, dict) else None
    raw_roles = (gov or {}).get("review", {}).get("triggered_roles", [])
    return [TriggeredReviewRole.model_validate(item) for item in raw_roles]


def start_review_for_report(
    session: Session,
    actor_id: UUID,
    report_version_id: UUID,
    *,
    triggers: list[TriggerInput] | None = None,
    material_ids_by_role: dict[ReviewRole, list[UUID]] | None = None,
    system_initiated: bool = False,
    now: datetime | None = None,
) -> ReviewTask:
    """Create a parallel review task with merged data-owner todos and T-15 dynamic assignment."""
    report = session.get(ReportVersion, report_version_id, with_for_update=True)
    if report is None:
        raise not_found()
    scope = resource_access.scope_for(session, report)
    if not system_initiated:
        if scope.owner_id != actor_id or not resource_access.project_access(
            session, actor_id, scope.projects, write=True
        ):
            raise not_found()
        resource_access.require_read(session, actor_id, scope)

    existing = session.scalar(select(ReviewTask).where(ReviewTask.report_version_id == report.id))
    if existing is not None:
        raise IdentityError("review_exists", "该报告版本已建立审核任务", 409)

    raw_triggers = _build_triggers(report, scope, triggers)
    if not raw_triggers:
        raise invalid_input("当前报告版本未触发必需人工审核项")

    # Resolve fresh T-15 assignments with role eligibility, project scope & independence
    assigned = suggest_assignments(
        session,
        ReviewTriggerAssessment(
            review_required=True,
            review_status="pending_assignment",
            triggered_roles=raw_triggers,
        ),
        submitter_id=scope.owner_id,
    )

    moment = now or datetime.now(UTC)
    sla_days, exceptions = load_calendar(session)
    task = ReviewTask(
        report_version_id=report.id,
        status="in_review",
        updated_at=moment,
    )
    session.add(task)
    session.flush()

    # Merge data_owner triggers iff (project_codes, assignee_id) match (AC-P7-08)
    data_owner_groups: dict[tuple, list[TriggeredReviewRole]] = {}
    other_roles: list[TriggeredReviewRole] = []
    for idx, trig in enumerate(assigned.triggered_roles):
        if trig.role == "data_owner":
            assignee_id = trig.suggested_assignee.account_id if trig.suggested_assignee else None
            projects_key = tuple(sorted(set(trig.project_codes or list(scope.projects))))
            merge_key = (
                ("assigned", projects_key, assignee_id)
                if assignee_id is not None
                else ("unassigned", projects_key, trig.asset_code or str(idx))
            )
            data_owner_groups.setdefault(merge_key, []).append(trig)
        else:
            other_roles.append(trig)

    created_items: list[ReviewItem] = []

    for trig in other_roles:
        assignee_id = trig.suggested_assignee.account_id if trig.suggested_assignee else None
        projects = sorted(set(trig.project_codes or list(scope.projects)))
        active_start = moment if assignee_id else None
        item = ReviewItem(
            task_id=task.id,
            role=trig.role,
            assignee_id=assignee_id,
            project_codes=projects,
            status="open" if assignee_id else "unassigned",
            unassigned_reason=None if assignee_id else trig.unassigned_reason,
            reasons=list(trig.reasons),
            gaps=list(trig.gaps),
            evidence_refs=[ref.model_dump(mode="json") for ref in trig.evidence_refs],
            rule_refs=[ref.model_dump(mode="json") for ref in trig.rule_refs],
            assigned_at=active_start,
            sla_business_days=sla_days,
            active_since=active_start,
            elapsed_work_seconds=0,
            due_at=compute_due_at(active_start, 0, sla_days, exceptions),
            updated_at=moment,
        )
        session.add(item)
        created_items.append(item)

    for group in data_owner_groups.values():
        first = group[0]
        assignee_id = first.suggested_assignee.account_id if first.suggested_assignee else None
        projects = sorted(set(first.project_codes or list(scope.projects)))
        merged_reasons = list(dict.fromkeys(r for t in group for r in t.reasons))
        merged_gaps = list(dict.fromkeys(g for t in group for g in t.gaps))
        merged_ev = [ref.model_dump(mode="json") for t in group for ref in t.evidence_refs]
        merged_rules = [ref.model_dump(mode="json") for t in group for ref in t.rule_refs]
        active_start = moment if assignee_id else None
        item = ReviewItem(
            task_id=task.id,
            role="data_owner",
            assignee_id=assignee_id,
            project_codes=projects,
            status="open" if assignee_id else "unassigned",
            unassigned_reason=None if assignee_id else first.unassigned_reason,
            reasons=merged_reasons,
            gaps=merged_gaps,
            evidence_refs=merged_ev,
            rule_refs=merged_rules,
            assigned_at=active_start,
            sla_business_days=sla_days,
            active_since=active_start,
            elapsed_work_seconds=0,
            due_at=compute_due_at(active_start, 0, sla_days, exceptions),
            updated_at=moment,
        )
        session.add(item)
        session.flush()
        seen_assets: set[str] = set()
        for idx, trig in enumerate(group):
            asset_code = trig.asset_code or f"asset_{idx + 1}"
            if asset_code in seen_assets:
                continue
            seen_assets.add(asset_code)
            session.add(
                ReviewItemEntry(
                    review_item_id=item.id,
                    asset_code=asset_code,
                    project_codes=sorted(set(trig.project_codes or projects)),
                    reasons=list(trig.reasons),
                    evidence_refs=[ref.model_dump(mode="json") for ref in trig.evidence_refs],
                    gaps=list(trig.gaps),
                    status="open",
                )
            )
        created_items.append(item)

    session.flush()

    if material_ids_by_role:
        attachments, evidence = _pinned_materials(session, report)
        allowed_docs = attachments | set(evidence)
        for item in created_items:
            for doc_id in set(material_ids_by_role.get(item.role, [])):
                if doc_id not in allowed_docs:
                    raise not_found()
                session.add(ReviewMaterial(review_item_id=item.id, document_version_id=doc_id))

    if any(item.status == "unassigned" for item in created_items):
        task.status = "pending_assignment"
    else:
        task.status = "in_review"
    session.flush()

    record(
        session,
        actor_id,
        "review.task.create",
        "review_task",
        task.id,
        "发起报告版本并行人工审核",
        after={
            "report_version_id": str(report.id),
            "status": task.status,
            "item_count": len(created_items),
        },
    )
    return task


def _task_context(session: Session, task: ReviewTask):
    report = session.get(ReportVersion, task.report_version_id)
    if report is None:
        raise not_found()
    req_version = session.get(RequirementVersion, report.requirement_version_id)
    if req_version is None:
        raise not_found()
    scope = resource_access.scope_for(session, report)
    return report, req_version, scope


def _can_view_task(
    session: Session,
    actor_id: UUID,
    scope: resource_access.VersionScope,
    items: list[ReviewItem],
) -> tuple[bool, bool, bool]:
    """Return (can_view, is_applicant, is_admin)."""
    roles = set(identity.account_roles(session, actor_id))
    has_scope_projects = resource_access.project_access(session, actor_id, scope.projects)
    is_admin = "admin" in roles and has_scope_projects
    is_applicant = actor_id == scope.owner_id and has_scope_projects
    is_assigned_reviewer = any(
        item.assignee_id == actor_id
        and actor_id != scope.owner_id
        and item.role in roles
        and resource_access.project_access(
            session, actor_id, item.project_codes or list(scope.projects)
        )
        for item in items
    )
    is_shared_reader = resource_access._base_read_allowed(session, actor_id, scope)
    can_view = is_applicant or is_assigned_reviewer or is_shared_reader or is_admin
    return can_view, is_applicant, is_admin


def serialize_task(
    session: Session, actor_id: UUID, task: ReviewTask, *, now: datetime | None = None
) -> dict:
    report, req_version, scope = _task_context(session, task)
    items = list(
        session.scalars(
            select(ReviewItem)
            .where(ReviewItem.task_id == task.id)
            .order_by(ReviewItem.role, ReviewItem.id)
        )
    )
    can_view, is_applicant, is_admin = _can_view_task(session, actor_id, scope, items)
    if not can_view:
        raise not_found()
    _, exceptions = load_calendar(session)
    moment = now or datetime.now(UTC)

    item_ids = [item.id for item in items]
    entries_by_item: dict[UUID, list[ReviewItemEntry]] = {item_id: [] for item_id in item_ids}
    if item_ids:
        for entry in session.scalars(
            select(ReviewItemEntry)
            .where(ReviewItemEntry.review_item_id.in_(item_ids))
            .order_by(ReviewItemEntry.asset_code, ReviewItemEntry.id)
        ):
            entries_by_item[entry.review_item_id].append(entry)

    opinions_by_item: dict[UUID, list[ReviewOpinion]] = {item_id: [] for item_id in item_ids}
    all_opinions: list[ReviewOpinion] = []
    if item_ids:
        all_opinions = list(
            session.scalars(
                select(ReviewOpinion)
                .where(ReviewOpinion.review_item_id.in_(item_ids))
                .order_by(ReviewOpinion.created_at, ReviewOpinion.id)
            )
        )
        for op in all_opinions:
            opinions_by_item[op.review_item_id].append(op)

    names = _usernames(
        session,
        [
            scope.owner_id,
            task.withdrawn_by,
            *(item.assignee_id for item in items),
            *(op.author_id for op in all_opinions),
        ],
    )
    actor_roles = set(identity.account_roles(session, actor_id))
    readable_clauses = _readable_clause_keys(session, actor_id)

    item_views = []
    return_notices = []
    for item in items:
        item_projects = item.project_codes or list(scope.projects)
        has_proj_access = resource_access.project_access(session, actor_id, item_projects)
        entries = entries_by_item[item.id]
        item_opinions = opinions_by_item[item.id]

        for op in item_opinions:
            if op.action == "return_for_info":
                return_notices.append(
                    {
                        "opinion_id": op.id,
                        "review_item_id": item.id,
                        "role": item.role,
                        "role_label": ROLE_LABELS.get(item.role, item.role),
                        "asset_code": op.asset_code,
                        "author_id": op.author_id,
                        "author_username": names.get(op.author_id),
                        "comments": op.comments,
                        "missing_materials": op.missing_materials,
                        "created_at": op.created_at,
                    }
                )

        can_act = (
            task.status not in TERMINAL_TASK_STATES
            and item.status == "open"
            and item.assignee_id == actor_id
            and actor_id != scope.owner_id
            and item.role in actor_roles
            and has_proj_access
        )
        processed_count = (
            sum(1 for e in entries if e.status in {"approved", "returned", "rejected"})
            if entries
            else int(item.status in {"approved", "returned", "rejected"})
        )
        total_count = len(entries) if entries else 1

        entry_views = [
            {
                "id": entry.id,
                "asset_code": entry.asset_code,
                "project_codes": entry.project_codes,
                "status": entry.status,
                "reasons": entry.reasons if has_proj_access else [],
                "gaps": entry.gaps if has_proj_access else [],
                "evidence_refs": (
                    _filter_evidence(entry.evidence_refs, readable_clauses)
                    if has_proj_access
                    else []
                ),
                "opinions": [
                    {
                        "id": op.id,
                        "author_id": op.author_id,
                        "author_username": names.get(op.author_id),
                        "action": op.action,
                        "comments": op.comments,
                        "missing_materials": op.missing_materials,
                        "required_conditions": op.required_conditions,
                        "evidence_basis": op.evidence_basis,
                        "created_at": op.created_at,
                    }
                    for op in item_opinions
                    if op.entry_id == entry.id or op.asset_code == entry.asset_code
                ],
            }
            for entry in entries
        ]

        total_allowed = item.sla_business_days * SECONDS_PER_WORKDAY
        if item.status == "open" and item.active_since is not None:
            live_due_at = compute_due_at(
                item.active_since, item.elapsed_work_seconds, item.sla_business_days, exceptions
            )
            live_elapsed = item.elapsed_work_seconds + work_seconds_between(
                item.active_since, moment, exceptions
            )
            remaining = max(0, total_allowed - live_elapsed)
            overdue = live_due_at is not None and moment >= live_due_at
        else:
            live_due_at = item.due_at
            live_elapsed = item.elapsed_work_seconds
            remaining = (
                max(0, total_allowed - live_elapsed)
                if item.status in {"unassigned", "paused"}
                else 0
            )
            overdue = False

        item_views.append(
            {
                "id": item.id,
                "role": item.role,
                "role_label": ROLE_LABELS.get(item.role, item.role),
                "assignee_id": item.assignee_id,
                "assignee_username": names.get(item.assignee_id) if item.assignee_id else None,
                "project_codes": item_projects,
                "status": item.status,
                "unassigned_reason": item.unassigned_reason,
                "reasons": item.reasons if has_proj_access else [],
                "gaps": item.gaps if has_proj_access else [],
                "evidence_refs": (
                    _filter_evidence(item.evidence_refs, readable_clauses)
                    if has_proj_access
                    else []
                ),
                "rule_refs": item.rule_refs,
                "merged": len(entries) > 1,
                "processed_count": processed_count,
                "total_count": total_count,
                "entries": entry_views,
                "opinions": [
                    {
                        "id": op.id,
                        "entry_id": op.entry_id,
                        "asset_code": op.asset_code,
                        "author_id": op.author_id,
                        "author_username": names.get(op.author_id),
                        "action": op.action,
                        "comments": op.comments,
                        "missing_materials": op.missing_materials,
                        "required_conditions": op.required_conditions,
                        "evidence_basis": op.evidence_basis,
                        "created_at": op.created_at,
                    }
                    for op in item_opinions
                ],
                "assigned_at": item.assigned_at,
                "sla_business_days": item.sla_business_days,
                "due_at": live_due_at,
                "elapsed_work_seconds": live_elapsed,
                "remaining_work_seconds": remaining,
                "overdue": overdue,
                "closed_at": item.closed_at,
                "close_reason": item.close_reason,
                "can_act": can_act,
                "can_reassign": is_admin and task.status not in TERMINAL_TASK_STATES,
            }
        )

    from app.modules.governance.impact import review_pause_reasons

    return {
        "id": task.id,
        "report_id": report.report_id,
        "report_version_id": report.id,
        "report_version_no": report.version_no,
        "requirement_id": req_version.requirement_id,
        "requirement_version_id": req_version.id,
        "requirement_version_no": req_version.version_no,
        "diagnosis_status": report.diagnosis_status,
        "goal": req_version.fields.get("goal", "") if isinstance(req_version.fields, dict) else "",
        "project_codes": sorted(scope.projects),
        "applicant_id": scope.owner_id,
        "applicant_username": names.get(scope.owner_id),
        "status": task.status,
        "withdraw_reason": task.withdraw_reason,
        "withdrawn_by": task.withdrawn_by,
        "closed_at": task.closed_at,
        "close_reason": task.close_reason,
        "superseded_by_version_id": task.superseded_by_version_id,
        "created_at": task.created_at,
        "can_withdraw": is_applicant and task.status not in TERMINAL_TASK_STATES,
        "return_notices": return_notices,
        "pause_reasons": review_pause_reasons(session, task.id),
        "items": item_views,
    }


def list_reviews(session: Session, actor_id: UUID) -> list[dict]:
    tasks = list(
        session.scalars(
            select(ReviewTask).order_by(ReviewTask.created_at.desc(), ReviewTask.id).limit(100)
        )
    )
    visible = []
    for task in tasks:
        try:
            visible.append(serialize_task(session, actor_id, task))
        except IdentityError as err:
            if err.status == 404:
                continue
            raise
    return visible


def get_review(session: Session, actor_id: UUID, task_id: UUID) -> dict:
    task = session.get(ReviewTask, task_id)
    if task is None:
        raise not_found()
    return serialize_task(session, actor_id, task)


def _check_independent_role(
    session: Session,
    task_id: UUID,
    role: str,
    account_id: UUID,
    *,
    exclude_item_id: UUID | None = None,
) -> None:
    """Enforce FR-07 & AC-P7-07: one person cannot hold/opine two distinct roles per version."""
    other_items = list(
        session.scalars(
            select(ReviewItem).where(
                ReviewItem.task_id == task_id,
                ReviewItem.role != role,
            )
        )
    )
    for other in other_items:
        if other.id == exclude_item_id:
            continue
        if other.assignee_id == account_id:
            raise IdentityError(
                "independent_role_required",
                "同一报告版本触发多个必需审核角色时，各角色须由不同人员承担",
                409,
            )
    other_item_ids = [other.id for other in other_items]
    if other_item_ids:
        already_opined = session.scalar(
            select(ReviewOpinion.id).where(
                ReviewOpinion.review_item_id.in_(other_item_ids),
                ReviewOpinion.author_id == account_id,
            )
        )
        if already_opined is not None:
            raise IdentityError(
                "independent_role_required",
                "同一人无法经两个不同审核角色对同一报告版本提交审核意见",
                409,
            )


def _close_remaining_items(
    session: Session,
    task_id: UUID,
    reason: str,
    now: datetime,
    *,
    skip_item_id: UUID | None = None,
) -> None:
    items = list(session.scalars(select(ReviewItem).where(ReviewItem.task_id == task_id)))
    for item in items:
        if item.id == skip_item_id:
            continue
        if item.status in CLOSABLE_ITEM_STATES:
            item.status = "closed"
            item.closed_at = now
            item.close_reason = reason
            item.updated_at = now
        for entry in session.scalars(
            select(ReviewItemEntry).where(
                ReviewItemEntry.review_item_id == item.id,
                ReviewItemEntry.status == "open",
            )
        ):
            entry.status = "closed"


def submit_opinion(
    session: Session,
    actor_id: UUID,
    task_id: UUID,
    item_id: UUID,
    payload: SubmitOpinionRequest,
) -> dict:
    """Submit an immutable review opinion under a task-level row lock."""
    task = session.get(ReviewTask, task_id, with_for_update=True)
    if task is None:
        raise not_found()
    item = session.get(ReviewItem, item_id, with_for_update=True)
    if item is None or item.task_id != task.id:
        raise not_found()
    report, _, scope = _task_context(session, task)

    item_projects = item.project_codes or list(scope.projects)
    actor_roles = set(identity.account_roles(session, actor_id))
    if (
        item.assignee_id != actor_id
        or actor_id == scope.owner_id
        or item.role not in actor_roles
        or not resource_access.project_access(session, actor_id, item_projects)
    ):
        raise not_found()

    if task.status in TERMINAL_TASK_STATES:
        msg = (
            "该报告版本审核已被驳回并结束，无法继续提交意见或改为通过"
            if task.status == "rejected"
            else "该报告版本已结束审核，该意见未写入旧版或新版"
        )
        raise IdentityError("review_closed", msg, 409)

    if item.status != "open":
        raise IdentityError("review_item_closed", "当前待办不可提交审核意见", 409)

    _check_independent_role(session, task.id, item.role, actor_id, exclude_item_id=item.id)

    # Validate action-specific required fields (FR-07)
    if payload.action == "approve" and report.diagnosis_status != "complete":
        raise IdentityError("incomplete_diagnosis", "不完整诊断不能通过审核，请先补齐诊断结果", 409)
    if payload.action == "return_for_info" and not payload.missing_materials:
        raise invalid_input("退回补充须列明缺失材料或需要澄清的问题清单")
    if payload.action == "reject" and (
        not payload.required_conditions or not payload.evidence_basis
    ):
        raise invalid_input("驳回须写明无法满足的必需条件、对应依据和理由")

    entries = list(
        session.scalars(
            select(ReviewItemEntry)
            .where(ReviewItemEntry.review_item_id == item.id)
            .order_by(ReviewItemEntry.asset_code, ReviewItemEntry.id)
        )
    )
    target_entry: ReviewItemEntry | None = None
    if entries:
        if payload.entry_id is not None:
            target_entry = next((e for e in entries if e.id == payload.entry_id), None)
        elif payload.asset_code is not None:
            target_entry = next((e for e in entries if e.asset_code == payload.asset_code), None)
        elif len(entries) == 1:
            target_entry = entries[0]
        else:
            raise invalid_input("合并待办包含多项资产，请指定要给出结论的资产代码")
        if target_entry is None:
            raise not_found()
        if target_entry.status != "open":
            raise IdentityError("entry_already_decided", "该资产项已完成审核结论", 409)

    now = datetime.now(UTC)
    opinion = ReviewOpinion(
        review_item_id=item.id,
        entry_id=target_entry.id if target_entry else None,
        asset_code=target_entry.asset_code if target_entry else payload.asset_code,
        author_id=actor_id,
        action=payload.action,
        comments=payload.comments,
        missing_materials=list(payload.missing_materials),
        required_conditions=list(payload.required_conditions),
        evidence_basis=list(payload.evidence_basis),
    )
    session.add(opinion)

    action_status = {
        "approve": "approved",
        "return_for_info": "returned",
        "reject": "rejected",
    }[payload.action]

    if target_entry is not None:
        target_entry.status = action_status
        if action_status == "rejected":
            for sibling in entries:
                if sibling.id != target_entry.id and sibling.status == "open":
                    sibling.status = "closed"
            item.status = "rejected"
            item.closed_at = now
            item.close_reason = "rejected"
        elif all(e.status == "approved" for e in entries):
            item.status = "approved"
            item.closed_at = now
        elif all(e.status != "open" for e in entries):
            item.status = "returned"
        else:
            item.status = "open"
    else:
        item.status = action_status
        if action_status in {"approved", "rejected"}:
            item.closed_at = now
    item.updated_at = now

    if payload.action == "reject":
        task.status = "rejected"
        task.closed_at = now
        task.close_reason = "rejected"
        _close_remaining_items(session, task.id, "rejected_by_peer", now, skip_item_id=item.id)
    elif payload.action == "return_for_info":
        if task.status not in TERMINAL_TASK_STATES:
            task.status = "returned"
    elif payload.action == "approve":
        all_items = list(session.scalars(select(ReviewItem).where(ReviewItem.task_id == task.id)))
        if (
            report.diagnosis_status == "complete"
            and all_items
            and all(it.status == "approved" for it in all_items)
        ):
            task.status = "approved"
            task.closed_at = now
            task.close_reason = "all_approved"
    task.updated_at = now
    session.flush()

    record(
        session,
        actor_id,
        f"review.opinion.{payload.action}",
        "review_item",
        item.id,
        payload.comments,
        after={
            "task_id": str(task.id),
            "task_status": task.status,
            "item_status": item.status,
            "asset_code": opinion.asset_code,
        },
    )
    return serialize_task(session, actor_id, task)


def reassign_item(
    session: Session,
    actor_id: UUID,
    task_id: UUID,
    item_id: UUID,
    payload: ReassignItemRequest,
    *,
    now: datetime | None = None,
) -> dict:
    """Admin reassignment enforcing eligibility, project access, non-self & independence."""
    if "admin" not in identity.account_roles(session, actor_id):
        raise not_found()
    task = session.get(ReviewTask, task_id, with_for_update=True)
    if task is None:
        raise not_found()
    item = session.get(ReviewItem, item_id, with_for_update=True)
    if item is None or item.task_id != task.id:
        raise not_found()
    _, _, scope = _task_context(session, task)
    if not resource_access.project_access(session, actor_id, scope.projects):
        raise not_found()
    if task.status in TERMINAL_TASK_STATES or item.status in {"approved", "rejected", "closed"}:
        raise IdentityError("review_closed", "该审核项已结束，不可改派", 409)

    target = session.get(Account, payload.assignee_id)
    if target is None or not target.active:
        raise invalid_input("目标审核人账号不存在或已停用")
    if target.id == scope.owner_id:
        raise IdentityError(
            "self_review_forbidden", "不能将需求提交人指派为审核人（禁止自审）", 409
        )
    if item.role not in identity.account_roles(session, target.id):
        raise IdentityError(
            "missing_review_role", f"目标账号不具备{ROLE_LABELS[item.role]}资格", 409
        )
    item_projects = item.project_codes or list(scope.projects)
    if not resource_access.project_access(session, target.id, item_projects):
        raise IdentityError("missing_project_access", "目标账号缺少该审核项全部项目的访问授权", 409)

    _check_independent_role(session, task.id, item.role, target.id, exclude_item_id=item.id)

    moment = now or datetime.now(UTC)
    sla_days, exceptions = load_calendar(session)
    before = {
        "assignee_id": str(item.assignee_id) if item.assignee_id else None,
        "status": item.status,
    }
    was_unassigned = item.status == "unassigned"
    item.assignee_id = target.id
    if was_unassigned:
        item.status = "open"
        item.sla_business_days = sla_days
        item.active_since = moment
        item.elapsed_work_seconds = 0
        item.due_at = compute_due_at(moment, 0, sla_days, exceptions)
    elif item.status == "open" and item.active_since is None:
        item.active_since = moment
        item.due_at = compute_due_at(
            moment, item.elapsed_work_seconds, item.sla_business_days, exceptions
        )
    item.unassigned_reason = None
    item.assigned_at = moment
    item.updated_at = moment

    all_items = list(session.scalars(select(ReviewItem).where(ReviewItem.task_id == task.id)))
    if task.status == "pending_assignment" and all(it.status != "unassigned" for it in all_items):
        task.status = "in_review"
    task.updated_at = moment
    session.flush()

    record(
        session,
        actor_id,
        "review.item.reassign",
        "review_item",
        item.id,
        payload.reason,
        before=before,
        after={"assignee_id": str(target.id), "status": item.status},
    )
    return serialize_task(session, actor_id, task, now=moment)


def pause_review_item(session: Session, item: ReviewItem, *, at: datetime | None = None) -> None:
    """Freeze SLA accumulation when a review item is paused due to basis/rule updates."""
    if item.status != "open":
        return
    moment = at or datetime.now(UTC)
    _, exceptions = load_calendar(session)
    if item.active_since is not None:
        item.elapsed_work_seconds += work_seconds_between(item.active_since, moment, exceptions)
    item.active_since = None
    item.paused_at = moment
    item.due_at = None
    item.status = "paused"
    item.updated_at = moment


def resume_review_item(session: Session, item: ReviewItem, *, at: datetime | None = None) -> None:
    """Resume a paused review item keeping exact remaining business-day time (FR-07 / AC-P7-19)."""
    if item.status != "paused":
        return
    moment = at or datetime.now(UTC)
    _, exceptions = load_calendar(session)
    item.status = "open"
    item.active_since = moment
    item.paused_at = None
    item.due_at = compute_due_at(
        moment, item.elapsed_work_seconds, item.sla_business_days, exceptions
    )
    item.updated_at = moment


def withdraw_review(
    session: Session,
    actor_id: UUID,
    task_id: UUID,
    payload: WithdrawReviewRequest,
) -> dict:
    """Applicant withdrawal serialized via FOR UPDATE against terminal opinions (AC-P7-31)."""
    task = session.get(ReviewTask, task_id, with_for_update=True)
    if task is None:
        raise not_found()
    _, _, scope = _task_context(session, task)
    if actor_id != scope.owner_id or not resource_access.project_access(
        session, actor_id, scope.projects
    ):
        raise not_found()

    if task.status in TERMINAL_TASK_STATES:
        raise IdentityError("review_closed", "审核已结束，保留原结论，无法撤回", 409)

    now = datetime.now(UTC)
    task.status = "withdrawn"
    task.withdraw_reason = payload.reason
    task.withdrawn_by = actor_id
    task.closed_at = now
    task.close_reason = "withdrawn"
    task.updated_at = now
    _close_remaining_items(session, task.id, "withdrawn", now)
    session.flush()

    record(
        session,
        actor_id,
        "review.task.withdraw",
        "review_task",
        task.id,
        payload.reason,
        after={"status": "withdrawn"},
    )
    return serialize_task(session, actor_id, task)


def close_reviews_for_requirement(
    session: Session, requirement_id: UUID, new_version_id: UUID
) -> int:
    """Close remaining open review tasks for prior versions of a requirement inside the same tx."""
    tasks = list(
        session.scalars(
            select(ReviewTask)
            .join(ReportVersion, ReportVersion.id == ReviewTask.report_version_id)
            .join(Report, Report.id == ReportVersion.report_id)
            .where(
                Report.requirement_id == requirement_id,
                ReportVersion.requirement_version_id != new_version_id,
                ReviewTask.status.notin_(list(TERMINAL_TASK_STATES)),
            )
            .with_for_update()
        )
    )
    if not tasks:
        return 0
    now = datetime.now(UTC)
    for task in tasks:
        task.status = "closed"
        task.closed_at = now
        task.close_reason = "superseded_by_new_version"
        task.superseded_by_version_id = new_version_id
        task.updated_at = now
        _close_remaining_items(session, task.id, "superseded_by_new_version", now)
    session.flush()
    return len(tasks)
