from io import BytesIO
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.modules.identity.api import PREFIX, Payload, _operation, require_same_origin
from app.modules.identity.errors import not_found
from app.modules.identity.security import COOKIE, SLUG_PATTERN, required_authentication
from app.modules.resources import access, reviews, service, sharing
from app.modules.resources.models import DocumentVersion, FileBlob, VersionShare
from app.modules.resources.storage import BlobTooLarge, BlobUnavailable, configured_store

router = APIRouter(prefix=PREFIX, dependencies=[Depends(require_same_origin)])

Revision = Annotated[int, Field(ge=1)]
ProjectCode = Annotated[str, Field(pattern="^" + SLUG_PATTERN.pattern.replace(r"\Z", "$"))]
Filename = Annotated[str, Query(min_length=1, max_length=240)]


class DraftPayload(Payload):
    project_codes: Annotated[list[ProjectCode], Field(min_length=1)]
    fields: dict
    attachment_version_ids: Annotated[list[UUID], Field(max_length=service.MAX_ATTACHMENTS)] = (
        Field(default_factory=list)
    )


class DraftUpdate(DraftPayload):
    revision: Revision


class ConfirmPayload(Payload):
    revision: Revision


class SharePayload(Payload):
    version_no: Revision
    recipient_id: UUID


def _draft_view(draft) -> dict:
    return {
        "requirement_id": draft.requirement_id,
        "revision": draft.revision,
        "base_version_id": draft.base_version_id,
        "project_codes": draft.project_codes,
        "fields": draft.fields,
        "attachment_version_ids": draft.attachment_version_ids,
    }


def _requirement_view(session: Session, version) -> dict:
    return {
        "id": version.id,
        "requirement_id": version.requirement_id,
        "version_no": version.version_no,
        "project_codes": version.project_codes,
        "fields": version.fields,
        "confirmed_by": version.confirmed_by,
        "confirmed_at": version.confirmed_at,
        "attachment_version_ids": access.attached_versions(session, version.id),
    }


def _document_view(session: Session, version: DocumentVersion) -> dict:
    blob = session.get(FileBlob, version.blob_digest)
    if blob is None:
        raise BlobUnavailable("Missing blob metadata")
    return {
        "id": version.id,
        "document_id": version.document_id,
        "version_no": version.version_no,
        "filename": version.filename,
        "media_type": version.media_type,
        "byte_size": blob.byte_size,
        "sha256": blob.digest,
        "created_at": version.created_at,
    }


def _share_view(kind: access.Kind, grant: VersionShare) -> dict:
    _, _, version_key = access.VERSIONS[kind]
    return {
        "id": grant.id,
        "version_id": getattr(grant, version_key.key),
        "recipient_id": grant.recipient_id,
        "shared_by": grant.shared_by,
        "shared_at": grant.shared_at,
        "revoked_at": grant.revoked_at,
        "revoked_by": grant.revoked_by,
        "revoke_reason": grant.revoke_reason,
    }


def _download(session: Session, digest: str, filename: str, media_type: str) -> Response:
    data = service.read_blob(session, configured_store(), digest)
    return Response(
        data,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _document_download(session: Session, version: DocumentVersion) -> Response:
    return _download(session, version.blob_digest, version.filename, version.media_type)


async def _read_upload(request: Request) -> BytesIO:
    if not request.cookies.get(COOKIE):
        raise required_authentication()
    content = BytesIO()
    async for chunk in request.stream():
        if content.tell() + len(chunk) > service.MAX_FILE_BYTES:
            raise BlobTooLarge("Attachment exceeds byte limit")
        content.write(chunk)
    content.seek(0)
    return content


@router.post("/requirements", status_code=201)
def add_requirement(request: Request, data: DraftPayload):
    with _operation(request, admin_write=True) as (session, actor):
        return _draft_view(
            service.create_requirement(
                session, actor.id, data.project_codes, data.fields, data.attachment_version_ids
            )
        )


@router.get("/requirements/{requirement_id}/draft")
def get_draft(request: Request, requirement_id: UUID):
    with _operation(request) as (session, actor):
        return _draft_view(service.owned_draft(session, actor.id, requirement_id))


@router.patch("/requirements/{requirement_id}/draft")
def edit_draft(request: Request, requirement_id: UUID, data: DraftUpdate):
    with _operation(request, admin_write=True) as (session, actor):
        updated = service.update_requirement(
            session,
            actor.id,
            requirement_id,
            data.revision,
            data.project_codes,
            data.fields,
            data.attachment_version_ids,
        )
        return _draft_view(updated)


@router.post("/requirements/{requirement_id}/confirm", status_code=201)
def confirm_draft(request: Request, requirement_id: UUID, data: ConfirmPayload):
    with _operation(request, admin_write=True) as (session, actor):
        return _requirement_view(
            session, service.confirm_requirement(session, actor.id, requirement_id, data.revision)
        )


@router.get("/requirements/{requirement_id}/versions/{version_no}")
def get_requirement_version(request: Request, requirement_id: UUID, version_no: int):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "requirements", requirement_id, version_no)
        return _requirement_view(session, access.require_read(session, actor.id, scope))


@router.post("/documents", status_code=201)
async def add_document(request: Request, project_code: ProjectCode, filename: Filename):
    content = await _read_upload(request)

    def save():
        with _operation(request, admin_write=True) as (session, actor):
            version = service.create_document(
                session, actor.id, project_code, filename, content, configured_store()
            )
            return _document_view(session, version)

    with content:
        return await run_in_threadpool(save)


@router.post("/documents/{document_id}/versions", status_code=201)
async def add_document_version(request: Request, document_id: UUID, filename: Filename):
    content = await _read_upload(request)

    def save():
        with _operation(request, admin_write=True) as (session, actor):
            version = service.append_document(
                session, actor.id, document_id, filename, content, configured_store()
            )
            return _document_view(session, version)

    with content:
        return await run_in_threadpool(save)


@router.get("/documents")
def search_documents(request: Request, q: Annotated[str, Query(max_length=200)] = ""):
    with _operation(request) as (session, actor):
        return [
            _document_view(session, document)
            for document in access.search_documents(session, actor.id, q)
        ]


@router.get("/documents/{document_id}/versions/{version_no}")
def preview_document(request: Request, document_id: UUID, version_no: int):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "documents", document_id, version_no)
        return _document_view(session, access.require_read(session, actor.id, scope))


@router.get("/documents/{document_id}/versions/{version_no}/download")
def download_document(request: Request, document_id: UUID, version_no: int):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "documents", document_id, version_no)
        return _document_download(session, access.require_read(session, actor.id, scope))


@router.get("/reports/{report_id}/versions/{version_no}")
def get_report_version(request: Request, report_id: UUID, version_no: int):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "reports", report_id, version_no)
        version = access.require_read(session, actor.id, scope)
        return {
            "id": version.id,
            "report_id": version.report_id,
            "version_no": version.version_no,
            "requirement_version_id": version.requirement_version_id,
            "sections": version.sections,
            "diagnosis_status": version.diagnosis_status,
            "citations": [entry.id for entry in access.report_sources(session, version.id)],
            "pdf_available": version.pdf_digest is not None,
        }


@router.get("/reports/{report_id}/versions/{version_no}/pdf")
def download_report(request: Request, report_id: UUID, version_no: int):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "reports", report_id, version_no)
        version = access.require_read(session, actor.id, scope)
        if version.pdf_digest is None:
            raise not_found()
        return _download(session, version.pdf_digest, f"report-{version_no}.pdf", "application/pdf")


@router.get("/citations/{citation_id}")
def citation(request: Request, citation_id: UUID):
    with _operation(request) as (session, actor):
        return _document_view(session, access.citation_source(session, actor.id, citation_id))


@router.get("/citations/{citation_id}/original")
def citation_download(request: Request, citation_id: UUID):
    with _operation(request) as (session, actor):
        return _document_download(session, access.citation_source(session, actor.id, citation_id))


@router.post("/{kind}/{resource_id}/shares", status_code=201)
def add_share(request: Request, kind: access.Kind, resource_id: UUID, data: SharePayload):
    with _operation(request, admin_write=True) as (session, actor):
        grant = sharing.create_share(
            session, actor.id, kind, resource_id, data.version_no, data.recipient_id
        )
        return _share_view(kind, grant)


@router.get("/{kind}/{resource_id}/shares")
def get_shares(request: Request, kind: access.Kind, resource_id: UUID):
    with _operation(request) as (session, actor):
        return [
            _share_view(kind, grant)
            for grant in sharing.list_shares(session, actor.id, kind, resource_id)
        ]


@router.delete("/{kind}/{resource_id}/shares/{share_id}", status_code=204)
def delete_share(
    request: Request,
    kind: access.Kind,
    resource_id: UUID,
    share_id: UUID,
    reason: Annotated[str | None, Query(max_length=500)] = None,
):
    with _operation(request, admin_write=True) as (session, actor):
        sharing.revoke_share(session, actor.id, kind, resource_id, share_id, reason)
    return Response(status_code=204)


@router.get("/reviews/{item_id}/materials")
def get_review_materials(request: Request, item_id: UUID):
    with _operation(request) as (session, actor):
        report, materials = reviews.materials_for(session, actor.id, item_id)
        return {
            "report_version_id": report.id,
            "requirement_version_id": report.requirement_version_id,
            "materials": [_document_view(session, version) for version in materials],
        }


@router.get("/reviews/{item_id}/materials/{document_version_id}/download")
def download_review_material(request: Request, item_id: UUID, document_version_id: UUID):
    with _operation(request) as (session, actor):
        _, materials = reviews.materials_for(session, actor.id, item_id)
        for version in materials:
            if version.id == document_version_id:
                return _document_download(session, version)
        raise not_found()
