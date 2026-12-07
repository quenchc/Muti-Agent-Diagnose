from io import BytesIO
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import Field
from sqlalchemy import Text, cast, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.modules.assets import batch_store, batch_tools
from app.modules.assets.delivery_models import Code
from app.modules.assets.template_schema import AssetCode
from app.modules.identity.access import project_scope
from app.modules.identity.api import PREFIX, Payload, _operation, require_same_origin
from app.modules.identity.errors import not_found
from app.modules.identity.security import COOKIE, SLUG_PATTERN, required_authentication
from app.modules.resources import access, reviews, service, sharing
from app.modules.resources.models import (
    DocumentVersion,
    FileBlob,
    Requirement,
    RequirementDraft,
    RequirementVersion,
    VersionShare,
)
from app.modules.resources.storage import BlobUnavailable, configured_store

router = APIRouter(prefix=PREFIX, dependencies=[Depends(require_same_origin)])

Revision = Annotated[int, Field(ge=1)]
ProjectCode = Annotated[str, Field(pattern="^" + SLUG_PATTERN.pattern.replace(r"\Z", "$"))]
Filename = Annotated[str, Query(min_length=1, max_length=240)]


class DraftPayload(Payload):
    project_codes: Annotated[list[ProjectCode], Field(min_length=1)]
    fields: dict
    attachment_version_ids: list[UUID] = Field(default_factory=list)
    requires_data_batch: bool = False


class DraftUpdate(DraftPayload):
    revision: Revision


class ConfirmPayload(Payload):
    revision: Revision


class DataBatchSelection(Payload):
    revision: Revision
    batch_id: Code


class SharePayload(Payload):
    version_no: Revision
    recipient_id: UUID


def _draft_view(session, actor_id, draft, *, include_anomalies=False) -> dict:
    confirmed = (
        session.get(RequirementVersion, draft.base_version_id) if draft.base_version_id else None
    )
    return {
        "requirement_id": draft.requirement_id,
        "revision": draft.revision,
        "base_version_id": draft.base_version_id,
        "base_version_no": confirmed.version_no if confirmed else None,
        "project_codes": draft.project_codes,
        "fields": draft.fields,
        "attachment_version_ids": draft.attachment_version_ids,
        "requires_data_batch": draft.requires_data_batch,
        "data_batch": batch_store.batch_selection(
            session,
            actor_id,
            draft.project_codes,
            draft.data_batch_id,
            include_anomalies=include_anomalies,
        )
        if draft.requires_data_batch
        else None,
    }


def _requirement_batch(session, actor_id, version):
    return (
        batch_store.read_manifest(session, actor_id, version.project_codes, version.data_batch_id)
        if version.data_batch_id
        else None
    )


def _requirement_view(session: Session, actor_id: UUID, version) -> dict:
    return {
        "id": version.id,
        "requirement_id": version.requirement_id,
        "version_no": version.version_no,
        "project_codes": version.project_codes,
        "fields": version.fields,
        "confirmed_by": version.confirmed_by,
        "confirmed_at": version.confirmed_at,
        "attachment_version_ids": access.attached_versions(session, version.id),
        "data_batch": _requirement_batch(session, actor_id, version),
        "available_batch_update": batch_store.newer_batch(
            session,
            actor_id,
            version.project_codes,
            version.data_batch_id,
        )
        if version.data_batch_id
        else None,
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
            raise service.attachment_size_error()
        content.write(chunk)
    content.seek(0)
    return content


@router.post("/requirements", status_code=201)
def add_requirement(request: Request, data: DraftPayload):
    with _operation(request, admin_write=True) as (session, actor):
        return _draft_view(
            session,
            actor.id,
            service.create_requirement(
                session,
                actor.id,
                data.project_codes,
                data.fields,
                data.attachment_version_ids,
                requires_data_batch=data.requires_data_batch,
            ),
        )


@router.get("/requirements")
def list_batch_drafts(request: Request):
    with _operation(request) as (session, actor):
        projects = list(session.execute(project_scope(actor.id)).scalars())
        rows = session.scalars(
            select(RequirementDraft)
            .join(Requirement, RequirementDraft.requirement_id == Requirement.id)
            .where(
                Requirement.owner_id == actor.id,
                RequirementDraft.requires_data_batch.is_(True),
                cast(RequirementDraft.project_codes, ARRAY(Text)).contained_by(projects),
                RequirementDraft.requirement_id.not_in(service.diagnosis_requirements()),
            )
            .order_by(RequirementDraft.revision.desc(), RequirementDraft.requirement_id)
            .limit(100)
        )
        return [
            {
                "requirement_id": draft.requirement_id,
                "project_codes": draft.project_codes,
                "goal": draft.fields.get("goal"),
                "confirmed": draft.base_version_id is not None,
            }
            for draft in rows
        ]


@router.get("/requirements/{requirement_id}/draft")
def get_draft(request: Request, requirement_id: UUID, include_anomalies: bool = False):
    with _operation(request) as (session, actor):
        draft = service.owned_draft(session, actor.id, requirement_id)
        return _draft_view(session, actor.id, draft, include_anomalies=include_anomalies)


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
            requires_data_batch=data.requires_data_batch
            if "requires_data_batch" in data.model_fields_set
            else None,
        )
        return _draft_view(session, actor.id, updated)


@router.put("/requirements/{requirement_id}/draft/data-batch")
def choose_batch(request: Request, requirement_id: UUID, data: DataBatchSelection):
    with _operation(request, admin_write=True) as (session, actor):
        draft = service.select_data_batch(
            session, actor.id, requirement_id, data.revision, data.batch_id
        )
        return _draft_view(session, actor.id, draft)


@router.post("/requirements/{requirement_id}/confirm", status_code=201)
def confirm_draft(request: Request, requirement_id: UUID, data: ConfirmPayload):
    with _operation(request, admin_write=True) as (session, actor):
        return _requirement_view(
            session,
            actor.id,
            service.confirm_requirement(session, actor.id, requirement_id, data.revision),
        )


@router.get("/requirements/{requirement_id}/versions/{version_no}")
def get_requirement_version(request: Request, requirement_id: UUID, version_no: int):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "requirements", requirement_id, version_no)
        return _requirement_view(session, actor.id, access.require_read(session, actor.id, scope))


@router.get("/requirements/{requirement_id}/versions/{version_no}/data-batch/{asset}/preview")
def requirement_batch_preview(
    request: Request,
    requirement_id: UUID,
    version_no: int,
    asset: AssetCode,
    project_code: Code,
):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "requirements", requirement_id, version_no)
        version = access.require_read(session, actor.id, scope)
        manifest = _requirement_batch(session, actor.id, version)
        return batch_tools.bound_preview(session, actor.id, manifest, asset, project_code)


@router.post("/requirements/{requirement_id}/versions/{version_no}/data-batch/{asset}/dq-results")
def requirement_batch_quality(
    request: Request,
    requirement_id: UUID,
    version_no: int,
    asset: AssetCode,
    data: batch_tools.BoundQualityRequest,
):
    with _operation(request, admin_write=True) as (session, actor):
        scope = access.find_version(session, "requirements", requirement_id, version_no)
        if scope.owner_id != actor.id:
            raise not_found()
        version = access.require_read(session, actor.id, scope)
        return batch_tools.bound_quality(
            session,
            actor.id,
            version.id,
            _requirement_batch(session, actor.id, version),
            asset,
            data,
        )


@router.post(
    "/requirements/{requirement_id}/versions/{version_no}/data-batch/milestone/stats/on_time_delivery"
)
def requirement_batch_statistics(
    request: Request, requirement_id: UUID, version_no: int, data: batch_tools.BoundStatRequest
):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "requirements", requirement_id, version_no)
        version = access.require_read(session, actor.id, scope)
        return batch_tools.bound_statistics(
            session, actor.id, _requirement_batch(session, actor.id, version), data
        )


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
        requirement = session.get(RequirementVersion, version.requirement_version_id)
        return {
            "id": version.id,
            "report_id": version.report_id,
            "version_no": version.version_no,
            "requirement_version_id": version.requirement_version_id,
            "sections": version.sections,
            "diagnosis_status": version.diagnosis_status,
            "citations": [entry.id for entry in access.report_sources(session, version.id)],
            "pdf_available": version.pdf_digest is not None,
            "data_batch": _requirement_batch(session, actor.id, requirement),
            "data_batch_checks": batch_tools.check_history(session, version.id)
            if requirement.data_batch_id
            else [],
        }


@router.get("/reports/{report_id}/versions/{version_no}/data-batch/{asset}/preview")
def report_batch_preview(
    request: Request, report_id: UUID, version_no: int, asset: AssetCode, project_code: Code
):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "reports", report_id, version_no)
        version = access.require_read(session, actor.id, scope)
        requirement = session.get(RequirementVersion, version.requirement_version_id)
        return batch_tools.bound_preview(
            session,
            actor.id,
            _requirement_batch(session, actor.id, requirement),
            asset,
            project_code,
        )


@router.get("/reports/{report_id}/versions/{version_no}/pdf")
def download_report(request: Request, report_id: UUID, version_no: int):
    with _operation(request) as (session, actor):
        scope = access.find_version(session, "reports", report_id, version_no)
        if scope.version.pdf_digest is not None:
            version = access.require_read(session, actor.id, scope)
            return _download(
                session, version.pdf_digest, f"report-{version_no}.pdf", "application/pdf"
            )
        from app.modules.reports.api import build_pdf_response

        return build_pdf_response(session, actor.id, report_id, version_no)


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
