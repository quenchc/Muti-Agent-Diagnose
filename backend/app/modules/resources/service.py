from collections.abc import Callable, Collection, Sequence
from io import BytesIO
from pathlib import PurePosixPath
from typing import BinaryIO
from uuid import UUID, uuid4

from sqlalchemy import column, func, or_, select, table
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.modules.assets import batch_store, batch_tools
from app.modules.diagnosis.models import DiagnosisTask, Intake
from app.modules.identity import access as identity
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.knowledge.formats import ATTACHMENT_BYTES, ParseRejected, inspect_file
from app.modules.knowledge.models import KnowledgeDocument
from app.modules.resources import access
from app.modules.resources.models import (
    Document,
    DocumentVersion,
    FileBlob,
    Report,
    ReportEvidence,
    ReportVersion,
    Requirement,
    RequirementAttachment,
    RequirementDraft,
    RequirementVersion,
)
from app.modules.resources.storage import BlobUnavailable, LocalBlobStore

MAX_ATTACHMENTS = 10
MAX_FILE_BYTES = ATTACHMENT_BYTES
MAX_ATTACHMENT_BYTES = 100 * 1024**2
MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def attachment_size_error() -> IdentityError:
    return IdentityError(
        "attachment_too_large", "需求附件单件不得超过 20 MiB，请压缩或拆分后重试", 413
    )


def media_type_for_filename(filename: str) -> str:
    if (
        not filename.strip()
        or len(filename) > 240
        or "/" in filename
        or "\\" in filename
        or any(ord(character) < 32 or ord(character) == 127 for character in filename)
    ):
        raise invalid_input("请提供不含路径的文件名")
    media_type = MEDIA_TYPES.get(PurePosixPath(filename).suffix.lower())
    if media_type is None:
        raise invalid_input("文件格式不在需求附件支持范围内")
    return media_type


def save_blob(
    session: Session, store: LocalBlobStore, stream: BinaryIO, *, max_bytes: int
) -> FileBlob:
    from app.modules.operations.retention_cache import BLOB_LOCK

    session.execute(select(func.pg_advisory_xact_lock_shared(731148, BLOB_LOCK)))
    stored = store.put(stream, max_bytes=max_bytes)
    session.execute(
        insert(FileBlob)
        .values(digest=stored.digest, byte_size=stored.byte_size)
        .on_conflict_do_nothing(index_elements=[FileBlob.digest])
    )
    blob = session.get(FileBlob, stored.digest)
    if blob is None or blob.byte_size != stored.byte_size:
        raise BlobUnavailable("Blob metadata conflict")
    return blob


def read_blob(session: Session, store: LocalBlobStore, digest: str) -> bytes:
    blob = session.get(FileBlob, digest)
    if blob is None:
        raise BlobUnavailable("Missing blob metadata")
    return store.read(blob.digest, blob.byte_size)


def _next_version(session: Session, model, key, resource_id: UUID) -> int:
    from sqlalchemy import text

    latest = session.scalar(
        select(func.max(model.version_no))
        .where(key == resource_id)
        .execution_options(include_cleanup_marked=True)
    )
    watermark = session.execute(
        text("""
            SELECT version_no FROM retention_version_watermark
            WHERE kind = :kind AND resource_id = :resource_id
        """),
        {"kind": model.__tablename__, "resource_id": resource_id},
    ).scalar()
    return max(latest or 0, watermark or 0) + 1


def _write_document_version(
    session: Session,
    actor_id: UUID,
    document: Document,
    filename: str,
    stream: BinaryIO,
    store: LocalBlobStore,
    *,
    visibility: str,
    required_fields: Collection[str],
) -> DocumentVersion:
    media_type = media_type_for_filename(filename)
    if visibility not in {"private", "project"} or (
        required_fields
        and not set(required_fields)
        <= identity.readable_fields(session, actor_id, document.project_code)
    ):
        raise not_found()
    stream.seek(0, 2)
    if stream.tell() > MAX_FILE_BYTES:
        raise attachment_size_error()
    try:
        inspect_file(filename, stream, knowledge=False)
    except ParseRejected as error:
        raise invalid_input(str(error)) from None
    blob = save_blob(session, store, stream, max_bytes=MAX_FILE_BYTES)
    version = DocumentVersion(
        document_id=document.id,
        version_no=_next_version(
            session, DocumentVersion, DocumentVersion.document_id, document.id
        ),
        filename=filename,
        media_type=media_type,
        blob_digest=blob.digest,
        visibility=visibility,
        required_fields=sorted(set(required_fields)),
    )
    session.add(version)
    session.flush()
    return version


def create_document(
    session: Session,
    actor_id: UUID,
    project_code: str,
    filename: str,
    stream: BinaryIO,
    store: LocalBlobStore,
    *,
    visibility: str = "private",
    required_fields: Collection[str] = (),
) -> DocumentVersion:
    if not identity.can_access_project(session, actor_id, project_code, write=True):
        raise not_found()
    document = Document(owner_id=actor_id, project_code=project_code)
    session.add(document)
    session.flush()
    return _write_document_version(
        session,
        actor_id,
        document,
        filename,
        stream,
        store,
        visibility=visibility,
        required_fields=required_fields,
    )


def append_document(
    session: Session,
    actor_id: UUID,
    document_id: UUID,
    filename: str,
    stream: BinaryIO,
    store: LocalBlobStore,
    *,
    visibility: str = "private",
    required_fields: Collection[str] = (),
) -> DocumentVersion:
    document = session.get(Document, document_id, with_for_update=True)
    if (
        document is None
        or document.owner_id != actor_id
        or session.get(KnowledgeDocument, document_id) is not None
        or not identity.can_access_project(session, actor_id, document.project_code, write=True)
    ):
        raise not_found()
    return _write_document_version(
        session,
        actor_id,
        document,
        filename,
        stream,
        store,
        visibility=visibility,
        required_fields=required_fields,
    )


def owned_draft(
    session: Session, actor_id: UUID, requirement_id: UUID, *, write: bool = False
) -> RequirementDraft:
    requirement = session.get(Requirement, requirement_id, with_for_update=write)
    if requirement is None or requirement.owner_id != actor_id:
        raise not_found()
    if session.scalar(
        diagnosis_requirements().where(RequirementVersion.requirement_id == requirement_id)
    ):
        raise not_found()
    draft = session.get(RequirementDraft, requirement_id, with_for_update=write)
    if draft is None or not access.project_access(
        session, actor_id, draft.project_codes, write=write
    ):
        raise not_found()
    return draft


def diagnosis_requirements():
    tasks = DiagnosisTask.__table__
    gaps = table("retention_diagnosis_gap", column("requirement_version_id"))
    task = select(tasks.c.id).where(tasks.c.requirement_version_id == RequirementVersion.id)
    removed = select(gaps.c.requirement_version_id).where(
        gaps.c.requirement_version_id == RequirementVersion.id
    )
    follow_up = select(Intake.id).where(Intake.base_version_id == RequirementVersion.id)
    return select(RequirementVersion.requirement_id).where(
        or_(task.exists(), removed.exists(), follow_up.exists())
    )


def _check_draft(
    session: Session, actor_id: UUID, projects: Collection[str], attachments: Sequence[UUID]
) -> None:
    if not access.project_access(session, actor_id, projects, write=True):
        raise not_found()
    if len(attachments) > MAX_ATTACHMENTS:
        raise invalid_input("每份需求最多绑定 10 个附件，请移除多余附件后提交")
    if len(set(attachments)) != len(attachments):
        raise invalid_input("同一附件版本只能绑定一次，请移除重复项")
    byte_size = 0
    for item in attachments:
        document = session.get(DocumentVersion, item)
        if (
            document is None
            or not access.scope_for(session, document).projects <= set(projects)
            or not access.source_readable(session, actor_id, document)
        ):
            raise not_found()
        blob = session.get(FileBlob, document.blob_digest)
        if blob is None:
            raise BlobUnavailable("Missing attachment metadata")
        byte_size += blob.byte_size
    if byte_size > MAX_ATTACHMENT_BYTES:
        raise IdentityError(
            "attachment_too_large", "每份需求附件合计不得超过 100 MiB，请移除或压缩附件", 413
        )


def create_requirement(
    session: Session,
    actor_id: UUID,
    projects: Collection[str],
    fields: dict,
    attachments: Sequence[UUID],
    *,
    requires_data_batch: bool = False,
) -> RequirementDraft:
    _check_draft(session, actor_id, projects, attachments)
    chosen = None
    if requires_data_batch:
        chosen = batch_store.batch_selection(session, actor_id, projects)["current"]
    requirement = Requirement(owner_id=actor_id)
    session.add(requirement)
    session.flush()
    draft = RequirementDraft(
        requirement_id=requirement.id,
        revision=1,
        project_codes=sorted(set(projects)),
        fields=fields,
        attachment_version_ids=list(attachments),
        requires_data_batch=requires_data_batch,
        data_batch_id=chosen["batch_id"] if chosen else None,
    )
    session.add(draft)
    return draft


def _require_revision(draft: RequirementDraft, revision: int) -> None:
    if draft.revision != revision:
        raise IdentityError("revision_conflict", "草稿已更新，请刷新后再提交", 409)


def select_data_batch(session, actor_id, requirement_id, revision, batch_id) -> RequirementDraft:
    draft = owned_draft(session, actor_id, requirement_id, write=True)
    _require_revision(draft, revision)
    if not draft.requires_data_batch:
        raise invalid_input("当前需求卡未启用数据批次")
    batch_store.require_selection(session, actor_id, draft.project_codes, batch_id)
    draft.data_batch_id = batch_id
    draft.revision += 1
    return draft


def update_requirement(
    session: Session,
    actor_id: UUID,
    requirement_id: UUID,
    revision: int,
    projects: Collection[str],
    fields: dict,
    attachments: Sequence[UUID],
    *,
    requires_data_batch: bool | None = None,
) -> RequirementDraft:
    draft = owned_draft(session, actor_id, requirement_id, write=True)
    _require_revision(draft, revision)
    _check_draft(session, actor_id, projects, attachments)
    draft.project_codes = sorted(set(projects))
    draft.fields = fields
    draft.attachment_version_ids = list(attachments)
    if requires_data_batch is not None and draft.requires_data_batch != requires_data_batch:
        draft.requires_data_batch = requires_data_batch
        chosen = (
            batch_store.batch_selection(session, actor_id, projects)["current"]
            if requires_data_batch
            else None
        )
        draft.data_batch_id = chosen["batch_id"] if chosen else None
    draft.revision += 1
    return draft


def confirm_requirement(
    session: Session, actor_id: UUID, requirement_id: UUID, revision: int
) -> RequirementVersion:
    draft = owned_draft(session, actor_id, requirement_id, write=True)
    _require_revision(draft, revision)
    if draft.requires_data_batch and not draft.data_batch_id:
        batch_store.require_selection(session, actor_id, draft.project_codes, draft.data_batch_id)
    version = append_requirement_version(
        session,
        actor_id,
        requirement_id,
        draft.project_codes,
        draft.fields,
        draft.attachment_version_ids,
        draft.data_batch_id,
    )
    draft.base_version_id = version.id
    draft.revision += 1
    return version


def append_requirement_version(
    session, actor_id, requirement_id, projects, fields, attachment_ids, batch_id
) -> RequirementVersion:
    """Write an immutable version under the owning requirement lock."""
    requirement = session.get(Requirement, requirement_id, with_for_update=True)
    if requirement is None or requirement.owner_id != actor_id:
        raise not_found()
    _check_draft(session, actor_id, projects, attachment_ids)
    if batch_id:
        batch_store.require_selection(session, actor_id, projects, batch_id)
    version = RequirementVersion(
        requirement_id=requirement_id,
        version_no=_next_version(
            session, RequirementVersion, RequirementVersion.requirement_id, requirement_id
        ),
        project_codes=list(projects),
        fields=fields,
        data_batch_id=batch_id,
        confirmed_by=actor_id,
    )
    session.add(version)
    session.flush()
    session.add_all(
        RequirementAttachment(requirement_version_id=version.id, document_version_id=attachment)
        for attachment in attachment_ids
    )
    if version.version_no > 1:
        from app.modules.governance.review_service import close_reviews_for_requirement

        close_reviews_for_requirement(session, requirement_id, version.id)
    return version


def publish_report(
    session: Session,
    actor_id: UUID,
    requirement_version_id: UUID,
    sections: dict,
    sources: Sequence[tuple[UUID, str | None]],
    *,
    report_id: UUID | None = None,
    diagnosis_status: str,
    data_check_ids: Sequence[UUID] | None = None,
    data_batch_fields: dict[str, list[str]] | None = None,
    pdf: bytes | None = None,
    store: LocalBlobStore | None = None,
    original_fit: dict | None = None,
    evaluation_capture: Callable[[ReportVersion, dict[str, dict | None]], dict] | None = None,
) -> ReportVersion:
    """Persist a report produced by the diagnosis service against fixed source versions."""
    requirement_version = session.get(RequirementVersion, requirement_version_id)
    if requirement_version is None:
        raise not_found()
    requirement = access.scope_for(session, requirement_version)
    if requirement.owner_id != actor_id or not access.project_access(
        session, actor_id, requirement.projects, write=True
    ):
        raise not_found()
    access.require_read(session, actor_id, requirement)
    if "solution_fit" in sections:
        from app.modules.diagnosis.fit_sources import check_report_fit
        from app.modules.diagnosis.versioning import card_for

        card = card_for(requirement_version)
        if original_fit is not None:
            from app.modules.diagnosis.revisions import _detail, project_card

            if "revision_comparison" not in sections or any(
                i.priority != "negotiable" for i in _detail(card)
            ):
                raise invalid_input("不能移除非协商条件")
            check_report_fit(
                session,
                actor_id,
                {"solution_fit": original_fit},
                requirement_version.id,
                requirement.projects,
                card=card,
            )
            access._require_section_evidence_access(
                session, actor_id, sections, requirement.projects
            )
            card = project_card(card)
        check_report_fit(
            session,
            actor_id,
            sections,
            requirement_version.id,
            requirement.projects,
            card=card,
        )
        if any(
            isinstance(item, dict) and item.get("technical_only")
            for item in (sections["solution_fit"] or {}).get("recommendations", [])
        ):
            from app.modules.diagnosis.revisions import constraint_checks, technical_scope

            if (
                diagnosis_status != "incomplete"
                or original_fit is not None
                or requirement_version.data_batch_id
                or not technical_scope(card)
                or constraint_checks(card)
            ):
                raise invalid_input("技术匹配建议不能作为已完成的数据落地方案")
    if "targeted_lookup" in sections:
        from app.modules.diagnosis.fit_sources import check_report_lookup

        check_report_lookup(
            session,
            actor_id,
            sections,
            requirement_version.id,
            requirement.projects,
            batch_id=requirement_version.data_batch_id,
        )
    if requirement_version.data_batch_id:
        if (sections or pdf) and data_batch_fields is None:
            raise invalid_input("批次报告须登记其正文和 PDF 使用的资产字段")
        manifest = batch_store.read_manifest(
            session, actor_id, requirement.projects, requirement_version.data_batch_id
        )
        batch_tools.require_batch_fields(session, actor_id, manifest, data_batch_fields or {})
    elif data_batch_fields:
        raise invalid_input("报告的需求版本未绑定数据批次")
    for document_id, field in sources:
        document = session.get(DocumentVersion, document_id)
        fields = (field,) if field else ()
        if document is None or not access.source_readable(session, actor_id, document, fields):
            raise not_found()
    if not diagnosis_status.strip():
        raise invalid_input("报告版本须记录诊断状态")
    if report_id is None:
        report = Report(requirement_id=requirement.resource_id)
        session.add(report)
        session.flush()
    else:
        report = session.get(Report, report_id, with_for_update=True)
        if report is None or report.requirement_id != requirement.resource_id:
            raise not_found()
    pdf_digest = None
    if pdf is not None:
        if not pdf.startswith(b"%PDF-") or store is None:
            raise invalid_input("报告 PDF 文件不符合存储格式")
        pdf_digest = save_blob(session, store, BytesIO(pdf), max_bytes=len(pdf)).digest
    persisted_sections = dict(sections)
    exact_citations = {} if evaluation_capture is not None else None
    if "structured_report" not in persisted_sections:
        from app.modules.reports.builder import build_structured_snapshot

        snapshot = build_structured_snapshot(
            session,
            actor_id,
            requirement_version,
            persisted_sections,
            diagnosis_status=diagnosis_status,
            sources=list(sources),
            data_batch_fields=data_batch_fields,
            data_check_ids=list(data_check_ids or ()),
            citation_capture=exact_citations,
        )
        persisted_sections["structured_report"] = snapshot.model_dump(mode="json")
    version = ReportVersion(
        report_id=report.id,
        version_no=_next_version(session, ReportVersion, ReportVersion.report_id, report.id),
        requirement_version_id=requirement_version.id,
        sections=persisted_sections,
        data_batch_fields=data_batch_fields or {},
        diagnosis_status=diagnosis_status,
        pdf_digest=pdf_digest,
    )
    if evaluation_capture is not None and exact_citations is not None:
        version.id = uuid4()
        version.created_at = session.scalar(select(func.now()))
        version.evaluation_capture = evaluation_capture(version, exact_citations)
    session.add(version)
    session.flush()
    if requirement_version.data_batch_id or data_check_ids:
        batch_tools.bind_report_checks(session, version.id, requirement_version.id, data_check_ids)
    session.add_all(
        ReportEvidence(
            report_version_id=version.id, document_version_id=document_id, field_code=field
        )
        for document_id, field in sources
    )
    from app.modules.diagnosis.progress import report_published

    report_published(session, version)
    return version
