from collections.abc import Collection, Mapping
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.identity import access as identity
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.resources import access
from app.modules.resources.models import (
    DocumentVersion,
    ReportVersion,
    ReviewItem,
    ReviewMaterial,
    ReviewTask,
)


def _pinned_materials(
    session: Session, report: ReportVersion
) -> tuple[set[UUID], dict[UUID, set[str]]]:
    attachments = set(access.attached_versions(session, report.requirement_version_id))
    evidence_fields: dict[UUID, set[str]] = {}
    for entry in access.report_sources(session, report.id):
        fields = evidence_fields.setdefault(entry.document_version_id, set())
        if entry.field_code:
            fields.add(entry.field_code)
    return attachments, evidence_fields


def create_review(
    session: Session,
    actor_id: UUID,
    report_version_id: UUID,
    material_by_role: Mapping[str, Collection[UUID]],
) -> dict[str, UUID]:
    """Bind one review to a report version with an explicit material allowlist per role."""
    report = session.get(ReportVersion, report_version_id, with_for_update=True)
    if report is None:
        raise not_found()
    scope = access.scope_for(session, report)
    if scope.owner_id != actor_id or not access.project_access(
        session, actor_id, scope.projects, write=True
    ):
        raise not_found()
    access.require_read(session, actor_id, scope)
    if not material_by_role or not set(material_by_role) <= identity.REVIEW_ROLES:
        raise invalid_input("审核须包含受支持的审核角色")
    if session.scalar(select(ReviewTask.id).where(ReviewTask.report_version_id == report.id)):
        raise IdentityError("review_exists", "该报告版本已建立审核", 409)
    attachments, evidence = _pinned_materials(session, report)
    documents = {}
    for document_id in set().union(*material_by_role.values()):
        if document_id not in attachments and document_id not in evidence:
            raise not_found()
        document = session.get(DocumentVersion, document_id)
        if document is None or not access.source_readable(
            session, actor_id, document, evidence.get(document_id, ())
        ):
            raise not_found()
        documents[document_id] = document

    def eligible(role: str, account_id: UUID) -> bool:
        return all(
            access.review_source_readable(
                session, account_id, report, documents[item], attachments, evidence.get(item, ())
            )
            for item in material_by_role[role]
        )

    assignees = identity.select_reviewers(
        session, actor_id, scope.projects, material_by_role.keys(), eligible=eligible
    )
    task = ReviewTask(report_version_id=report.id)
    session.add(task)
    session.flush()
    items = {
        role: ReviewItem(task_id=task.id, role=role, assignee_id=assignee)
        for role, assignee in assignees.items()
    }
    session.add_all(items.values())
    session.flush()
    session.add_all(
        ReviewMaterial(review_item_id=item.id, document_version_id=document_id)
        for role, item in items.items()
        for document_id in set(material_by_role[role])
    )
    return {role: item.id for role, item in items.items()}


def materials_for(
    session: Session, account_id: UUID, item_id: UUID
) -> tuple[ReportVersion, list[DocumentVersion]]:
    _, report = access.review_context(session, account_id, item_id)
    attachments, evidence = _pinned_materials(session, report)
    return report, [
        source
        for source in access.selected_materials(session, item_id)
        if (source.id in attachments or source.id in evidence)
        and access.review_source_readable(
            session, account_id, report, source, attachments, evidence.get(source.id, ())
        )
    ]
