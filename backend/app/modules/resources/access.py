from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from app.modules.assets.batch_store import read_manifest
from app.modules.assets.batch_tools import require_batch_fields
from app.modules.identity import access as identity
from app.modules.identity.errors import invalid_input, not_found
from app.modules.identity.models import ProjectGrant
from app.modules.resources.models import (
    KNOWLEDGE_VISIBILITY,
    Document,
    DocumentVersion,
    Report,
    ReportEvidence,
    ReportVersion,
    Requirement,
    RequirementAttachment,
    RequirementVersion,
    ReviewItem,
    ReviewMaterial,
    ReviewTask,
    VersionShare,
)

Kind = Literal["requirements", "documents", "reports"]
Version = RequirementVersion | DocumentVersion | ReportVersion
VERSIONS = {
    "requirements": (
        RequirementVersion,
        RequirementVersion.requirement_id,
        VersionShare.requirement_version_id,
    ),
    "documents": (DocumentVersion, DocumentVersion.document_id, VersionShare.document_version_id),
    "reports": (ReportVersion, ReportVersion.report_id, VersionShare.report_version_id),
}


@dataclass(frozen=True)
class VersionScope:
    kind: Kind
    version: Version
    resource_id: UUID
    owner_id: UUID
    projects: frozenset[str]


def project_access(
    session: Session, account_id: UUID, projects: Collection[str], *, write: bool = False
) -> bool:
    required = set(projects)
    if not required:
        return False
    query = identity.project_scope(account_id).where(ProjectGrant.project_code.in_(required))
    if write:
        query = query.where(ProjectGrant.access == "contribute")
    return set(session.scalars(query)) == required


def scope_for(session: Session, version: Version) -> VersionScope:
    if isinstance(version, DocumentVersion):
        if version.visibility == KNOWLEDGE_VISIBILITY:
            raise not_found()
        document = session.get(Document, version.document_id)
        if document is None:
            raise not_found()
        return VersionScope(
            "documents", version, document.id, document.owner_id, frozenset({document.project_code})
        )
    if isinstance(version, RequirementVersion):
        requirement = session.get(Requirement, version.requirement_id)
        if requirement is None:
            raise not_found()
        return VersionScope(
            "requirements",
            version,
            requirement.id,
            requirement.owner_id,
            frozenset(version.project_codes),
        )
    requirement_version = session.get(RequirementVersion, version.requirement_version_id)
    report = session.get(Report, version.report_id)
    if requirement_version is None or report is None:
        raise not_found()
    requirement = scope_for(session, requirement_version)
    if requirement.resource_id != report.requirement_id:
        raise not_found()
    return VersionScope(
        "reports",
        version,
        report.id,
        requirement.owner_id,
        requirement.projects,
    )


def find_version(session: Session, kind: Kind, resource_id: UUID, version_no: int) -> VersionScope:
    model, key, _ = VERSIONS[kind]
    version = session.scalar(
        select(model).where(key == resource_id, model.version_no == version_no)
    )
    if version is None:
        raise not_found()
    return scope_for(session, version)


def _is_shared(session: Session, account_id: UUID, scope: VersionScope) -> bool:
    _, _, share_key = VERSIONS[scope.kind]
    return (
        session.scalar(
            select(VersionShare.id).where(
                VersionShare.recipient_id == account_id,
                VersionShare.revoked_at.is_(None),
                share_key == scope.version.id,
            )
        )
        is not None
    )


def _base_read_allowed(session: Session, account_id: UUID, scope: VersionScope) -> bool:
    return project_access(session, account_id, scope.projects) and (
        account_id == scope.owner_id
        or (isinstance(scope.version, DocumentVersion) and scope.version.visibility == "project")
        or _is_shared(session, account_id, scope)
    )


def _fields_readable(
    session: Session, account_id: UUID, source: VersionScope, extra: Collection[str]
) -> bool:
    fields = set(source.version.required_fields) | set(extra)
    return not fields or fields <= identity.readable_fields(
        session, account_id, next(iter(source.projects))
    )


def source_readable(
    session: Session, account_id: UUID, document: DocumentVersion, fields: Collection[str] = ()
) -> bool:
    if document.visibility == KNOWLEDGE_VISIBILITY:
        return False
    source = scope_for(session, document)
    return _base_read_allowed(session, account_id, source) and _fields_readable(
        session, account_id, source, fields
    )


def report_sources(session: Session, report_version_id: UUID) -> list[ReportEvidence]:
    return list(
        session.scalars(
            select(ReportEvidence)
            .where(ReportEvidence.report_version_id == report_version_id)
            .order_by(ReportEvidence.id)
        )
    )


def attached_versions(session: Session, requirement_version_id: UUID) -> list[UUID]:
    return list(
        session.scalars(
            select(RequirementAttachment.document_version_id)
            .where(RequirementAttachment.requirement_version_id == requirement_version_id)
            .order_by(RequirementAttachment.document_version_id)
        )
    )


def _collect_section_clause_keys(node, keys: set[tuple[UUID, str]]) -> None:
    if isinstance(node, dict):
        vid = node.get("version_id")
        rid = node.get("region_id")
        if vid is not None and isinstance(rid, str) and rid:
            try:
                keys.add((UUID(str(vid)), rid))
            except ValueError:
                pass
        loc = node.get("location")
        if vid is not None and isinstance(loc, dict):
            loc_rid = loc.get("region_id")
            if isinstance(loc_rid, str) and loc_rid:
                try:
                    keys.add((UUID(str(vid)), loc_rid))
                except ValueError:
                    pass
        for value in node.values():
            _collect_section_clause_keys(value, keys)
    elif isinstance(node, list):
        for item in node:
            _collect_section_clause_keys(item, keys)


def _require_section_evidence_access(
    session: Session, account_id: UUID, sections: dict, projects: Collection[str]
) -> None:
    keys: set[tuple[UUID, str]] = set()
    for section_name in ("source_resolutions", "governance", "revision_comparison"):
        if section_name in sections:
            _collect_section_clause_keys(sections[section_name], keys)
    if not keys:
        return
    version_ids = {vid for vid, _ in keys}
    docs = {
        doc.id: doc
        for doc in session.scalars(
            select(DocumentVersion).where(DocumentVersion.id.in_(version_ids))
        )
    }
    knowledge_keys: set[tuple[UUID, str]] = set()
    for vid, rid in keys:
        doc = docs.get(vid)
        if doc is None:
            raise not_found()
        if doc.visibility == KNOWLEDGE_VISIBILITY:
            knowledge_keys.add((vid, rid))
        elif not source_readable(session, account_id, doc):
            raise not_found()
    if knowledge_keys:
        from app.modules.knowledge.service import published_scope

        clause_scope = published_scope(account_id, current=False).subquery()
        visible = set(
            session.execute(
                select(clause_scope.c.version_id, clause_scope.c.id).where(
                    clause_scope.c.project_code.in_(projects),
                    tuple_(clause_scope.c.version_id, clause_scope.c.id).in_(knowledge_keys),
                )
            ).all()
        )
        if visible != knowledge_keys:
            raise not_found()


def require_read(session: Session, account_id: UUID, scope: VersionScope) -> Version:
    if not _base_read_allowed(session, account_id, scope):
        raise not_found()
    version = scope.version
    if isinstance(version, DocumentVersion):
        if not _fields_readable(session, account_id, scope, ()):
            raise not_found()
    elif isinstance(version, ReportVersion):
        requirement = session.get(RequirementVersion, version.requirement_version_id)
        if requirement is None:
            raise not_found()
        if "solution_fit" in version.sections:
            from app.modules.diagnosis.fit_sources import check_report_fit

            check_report_fit(session, account_id, version.sections, requirement.id, scope.projects)
        if "targeted_lookup" in version.sections:
            from app.modules.diagnosis.fit_sources import check_report_lookup

            check_report_lookup(
                session,
                account_id,
                version.sections,
                requirement.id,
                scope.projects,
                batch_id=requirement.data_batch_id,
            )
        _require_section_evidence_access(session, account_id, version.sections, scope.projects)
        if requirement.data_batch_id:
            batch = read_manifest(session, account_id, scope.projects, requirement.data_batch_id)
            require_batch_fields(session, account_id, batch, version.data_batch_fields)
        for evidence in report_sources(session, version.id):
            source = session.get(DocumentVersion, evidence.document_version_id)
            fields = (evidence.field_code,) if evidence.field_code else ()
            if source is None or not source_readable(session, account_id, source, fields):
                raise not_found()
    else:
        if version.data_batch_id:
            read_manifest(session, account_id, scope.projects, version.data_batch_id)
        for document_id in attached_versions(session, version.id):
            source = session.get(DocumentVersion, document_id)
            if source is None or not source_readable(session, account_id, source):
                raise not_found()
    return version


def search_documents(
    session: Session, account_id: UUID, text: str, *, limit: int = 50
) -> list[DocumentVersion]:
    if "\x00" in text:
        raise invalid_input("搜索关键字包含无效字符")
    projects = identity.project_scope(account_id).with_only_columns(ProjectGrant.project_code)
    shared = select(VersionShare.document_version_id).where(
        VersionShare.recipient_id == account_id,
        VersionShare.revoked_at.is_(None),
    )
    candidates = session.scalars(
        select(DocumentVersion)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(
            Document.project_code.in_(projects),
            DocumentVersion.visibility != KNOWLEDGE_VISIBILITY,
            or_(
                Document.owner_id == account_id,
                DocumentVersion.visibility == "project",
                DocumentVersion.id.in_(shared),
            ),
            func.lower(DocumentVersion.filename).contains(text.lower(), autoescape=True),
        )
        .order_by(DocumentVersion.created_at.desc(), DocumentVersion.id)
    )
    result = []
    for candidate in candidates:
        if source_readable(session, account_id, candidate):
            result.append(candidate)
            if len(result) == limit:
                break
    return result


def citation_source(session: Session, account_id: UUID, citation_id: UUID) -> DocumentVersion:
    citation = session.get(ReportEvidence, citation_id)
    if citation is None:
        raise not_found()
    parent = session.get(ReportVersion, citation.report_version_id)
    if parent is None:
        raise not_found()
    require_read(session, account_id, scope_for(session, parent))
    document = session.get(DocumentVersion, citation.document_version_id)
    if document is None:
        raise not_found()
    return document


def review_source_readable(
    session: Session,
    account_id: UUID,
    report: ReportVersion,
    document: DocumentVersion,
    permitted_attachment_ids: Collection[UUID],
    evidence_fields: Collection[str],
) -> bool:
    if document.visibility == KNOWLEDGE_VISIBILITY:
        return False
    source = scope_for(session, document)
    report_scope = scope_for(session, report)
    if not project_access(session, account_id, source.projects):
        return False
    private_attachment = (
        document.id in permitted_attachment_ids and source.owner_id == report_scope.owner_id
    )
    return (
        private_attachment or _base_read_allowed(session, account_id, source)
    ) and _fields_readable(session, account_id, source, evidence_fields)


def review_context(
    session: Session, account_id: UUID, item_id: UUID
) -> tuple[ReviewItem, ReportVersion]:
    item = session.get(ReviewItem, item_id)
    if item is None or item.assignee_id != account_id:
        raise not_found()
    task = session.get(ReviewTask, item.task_id)
    report = session.get(ReportVersion, task.report_version_id) if task else None
    if report is None:
        raise not_found()
    scope = scope_for(session, report)
    if (
        account_id == scope.owner_id
        or item.role not in identity.account_roles(session, account_id)
        or not project_access(session, account_id, scope.projects)
    ):
        raise not_found()
    return item, report


def selected_materials(session: Session, item_id: UUID) -> list[DocumentVersion]:
    return list(
        session.scalars(
            select(DocumentVersion)
            .join(ReviewMaterial, ReviewMaterial.document_version_id == DocumentVersion.id)
            .where(ReviewMaterial.review_item_id == item_id)
            .order_by(DocumentVersion.id)
        )
    )
