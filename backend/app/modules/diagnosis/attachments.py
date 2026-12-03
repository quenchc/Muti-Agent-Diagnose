from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.modules.diagnosis.extraction import attachment_text
from app.modules.diagnosis.models import QaAttachment
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.knowledge.formats import ParseRejected
from app.modules.qa.service import owned_session
from app.modules.resources import access, service
from app.modules.resources.models import Document, DocumentVersion, FileBlob
from app.modules.resources.storage import configured_store


def readable(session, actor_id, ids):
    result = []
    for version_id in ids:
        version = session.get(DocumentVersion, version_id)
        if version is not None and access.source_readable(session, actor_id, version):
            result.append(version)
    return result


def _size(session, documents):
    return sum(session.get(FileBlob, entry.blob_digest).byte_size for entry in documents)


def checked(session, actor_id, ids):
    if len(ids) > service.MAX_ATTACHMENTS or len(set(ids)) != len(ids):
        raise invalid_input("每份需求最多绑定 10 个不同的附件版本")
    documents = readable(session, actor_id, ids)
    if len(documents) != len(ids):
        raise not_found()
    if _size(session, documents) > service.MAX_ATTACHMENT_BYTES:
        raise IdentityError("attachment_too_large", "需求附件合计不得超过 100 MiB", 413)
    return documents


def view(session, version):
    document = session.get(Document, version.document_id)
    return {
        "id": version.id,
        "filename": version.filename,
        "version_no": version.version_no,
        "project_code": document.project_code,
        "download_url": (
            f"/api/v1/documents/{version.document_id}/versions/{version.version_no}/download"
        ),
    }


def outside_scope(session, documents, project_codes):
    return bool(project_codes) and any(
        session.get(Document, entry.document_id).project_code not in project_codes
        for entry in documents
    )


def available(session, actor_id):
    return [view(session, entry) for entry in access.search_documents(session, actor_id, "")]


def session_versions(session, actor_id, session_id):
    owned_session(session, actor_id, session_id)
    ids = session.scalars(
        select(QaAttachment.version_id)
        .where(QaAttachment.session_id == session_id)
        .order_by(QaAttachment.version_id)
    )
    return readable(session, actor_id, ids)


def attach_to_session(session, actor_id, session_id, version_id):
    current = session_versions(session, actor_id, session_id)
    ids = list(dict.fromkeys([*(entry.id for entry in current), version_id]))
    documents = checked(session, actor_id, ids)
    session.execute(
        insert(QaAttachment)
        .values(session_id=session_id, version_id=version_id)
        .on_conflict_do_nothing()
    )
    return [view(session, entry) for entry in documents]


def unlink_from_session(session, actor_id, session_id, version_id):
    owned_session(session, actor_id, session_id)
    link = session.get(QaAttachment, (session_id, version_id))
    if link:
        session.delete(link)


def extract(session, version):
    payload = service.read_blob(session, configured_store(), version.blob_digest)
    try:
        return attachment_text(version.filename, payload)
    except (ParseRejected, ValueError):
        return ""


def without_revoked(card, provenance, conflicts, documents):
    visible = {entry.id for entry in documents}
    hidden = {
        key for key, source in provenance.items() if not attachment_dependencies(source) <= visible
    }
    return (
        {key: value for key, value in card.items() if key not in hidden},
        {key: value for key, value in provenance.items() if key not in hidden},
        {key: value for key, value in conflicts.items() if key not in hidden},
    )


def attachment_dependencies(source):
    values = set(source.get("attachment_dependencies", []))
    if source.get("attachment_id"):
        values.add(source["attachment_id"])
    return {UUID(value) for value in values}


def preserving_dependencies(source, previous):
    dependencies = attachment_dependencies(previous) | attachment_dependencies(source)
    if not dependencies:
        return source
    return source | {"attachment_dependencies": sorted(map(str, dependencies))}
