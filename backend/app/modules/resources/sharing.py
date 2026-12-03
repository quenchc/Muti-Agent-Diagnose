from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.modules.identity import audit, security
from app.modules.identity.admin import lock_admin_changes
from app.modules.identity.errors import invalid_input, not_found
from app.modules.knowledge.models import KnowledgeDocument
from app.modules.resources import access
from app.modules.resources.models import (
    Document,
    DocumentVersion,
    Report,
    ReportVersion,
    Requirement,
    RequirementVersion,
    VersionShare,
)


def create_share(
    session: Session,
    actor_id: UUID,
    kind: access.Kind,
    resource_id: UUID,
    version_no: int,
    recipient_id: UUID,
) -> VersionShare:
    lock_admin_changes(session)
    scope = access.find_version(session, kind, resource_id, version_no)
    if (
        actor_id != scope.owner_id
        or actor_id == recipient_id
        or not access.project_access(session, recipient_id, scope.projects)
    ):
        raise not_found()
    access.require_read(session, actor_id, scope)
    _, _, share_key = access.VERSIONS[kind]
    existing = session.scalar(
        select(VersionShare).where(
            share_key == scope.version.id,
            VersionShare.recipient_id == recipient_id,
            VersionShare.revoked_at.is_(None),
        )
    )
    if existing is not None:
        return existing
    grant = VersionShare(
        recipient_id=recipient_id, shared_by=actor_id, **{share_key.key: scope.version.id}
    )
    session.add(grant)
    session.flush()
    audit.record(
        session,
        actor_id,
        "resource.share",
        kind,
        resource_id,
        "创建版本只读共享",
        after={
            "share_id": str(grant.id),
            "version_id": str(scope.version.id),
            "recipient_id": str(recipient_id),
        },
    )
    return grant


def _scope_shares(session: Session, actor_id: UUID, kind: access.Kind, resource_id: UUID):
    if kind == "reports":
        report = session.get(Report, resource_id)
        container = session.get(Requirement, report.requirement_id) if report else None
    else:
        root = Document if kind == "documents" else Requirement
        container = session.get(root, resource_id)
        if kind == "documents" and session.get(KnowledgeDocument, resource_id) is not None:
            raise not_found()
    if container is None or container.owner_id != actor_id:
        raise not_found()
    model, key, share_key = access.VERSIONS[kind]
    versions = select(model.id).where(key == resource_id)
    return select(VersionShare).where(VersionShare.shared_by == actor_id, share_key.in_(versions))


def list_shares(
    session: Session, actor_id: UUID, kind: access.Kind, resource_id: UUID
) -> list[VersionShare]:
    query = _scope_shares(session, actor_id, kind, resource_id)
    return list(session.scalars(query.order_by(VersionShare.shared_at, VersionShare.id)))


def _expire(share: VersionShare, actor_id: UUID | None, reason: str | None) -> None:
    share.revoked_at = security.now()
    share.revoked_by = actor_id
    share.revoke_reason = reason


def revoke_share(
    session: Session,
    actor_id: UUID,
    kind: access.Kind,
    resource_id: UUID,
    share_id: UUID,
    reason: str | None,
) -> None:
    lock_admin_changes(session)
    reason = (reason or "").strip() or None
    if reason and (len(reason) > 500 or "\x00" in reason):
        raise invalid_input("撤销原因格式无效")
    grant = session.scalar(
        _scope_shares(session, actor_id, kind, resource_id).where(VersionShare.id == share_id)
    )
    if grant is None:
        raise not_found()
    if grant.revoked_at is None:
        _expire(grant, actor_id, reason)
        audit.record(
            session,
            actor_id,
            "resource.unshare",
            "version_share",
            grant.id,
            reason or "撤销版本共享",
            after={"revoked_at": grant.revoked_at.isoformat()},
        )


def invalidate_project_shares(
    session: Session, actor_id: UUID | None, recipient_id: UUID, project_code: str
) -> None:
    """Called in the same transaction as the recipient's actual project revocation."""
    requirements = select(RequirementVersion.id).where(
        RequirementVersion.project_codes.any(project_code)
    )
    documents = (
        select(DocumentVersion.id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(Document.project_code == project_code)
    )
    reports = select(ReportVersion.id).where(ReportVersion.requirement_version_id.in_(requirements))
    shares = session.scalars(
        select(VersionShare).where(
            VersionShare.recipient_id == recipient_id,
            VersionShare.revoked_at.is_(None),
            or_(
                VersionShare.requirement_version_id.in_(requirements),
                VersionShare.document_version_id.in_(documents),
                VersionShare.report_version_id.in_(reports),
            ),
        )
    )
    for grant in shares:
        _expire(grant, actor_id, "接收人的项目授权已撤销")
        audit.record(
            session,
            actor_id,
            "resource.share_expired",
            "version_share",
            grant.id,
            "接收人的项目授权已撤销",
            after={"project_code": project_code, "revoked_at": grant.revoked_at.isoformat()},
        )
