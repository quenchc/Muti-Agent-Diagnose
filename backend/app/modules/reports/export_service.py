import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.modules.assets import batch_store, batch_tools
from app.modules.diagnosis.models import DiagnosisTask, Intake
from app.modules.identity.errors import IdentityError, not_found
from app.modules.knowledge.models import KnowledgeRegion
from app.modules.knowledge.service import published_scope
from app.modules.reports.models import ReportPdfCache
from app.modules.reports.renderer import render_report_pdf
from app.modules.resources import access
from app.modules.resources.models import (
    KNOWLEDGE_VISIBILITY,
    DocumentVersion,
    ReportVersion,
    RequirementVersion,
)
from app.modules.resources.service import save_blob
from app.modules.resources.storage import BlobUnavailable, configured_store

MAX_CACHED_PDF_BYTES = 50 * 1024 * 1024
DEFAULT_CACHE_TTL_DAYS = 7


@dataclass(frozen=True)
class EvidenceAccessAudit:
    all_readable: bool
    blocked_count: int
    permission_fingerprint: str
    readable_clause_keys: frozenset[tuple[UUID, str]]
    readable_document_keys: frozenset[tuple[UUID, str]] = frozenset()
    data_batch_readable: bool = True


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _collect_clause_keys_from_sections(sections: dict[str, Any]) -> set[tuple[UUID, str]]:
    keys: set[tuple[UUID, str]] = set()
    # 1) source_resolutions & governance
    for section_name in ("source_resolutions", "governance", "revision_comparison"):
        if section_name in sections:
            access._collect_section_clause_keys(sections[section_name], keys)
    # 2) solution_fit evidence
    fit = sections.get("solution_fit")
    if isinstance(fit, dict) and isinstance(fit.get("evidence"), dict):
        for ev in fit["evidence"].values():
            if isinstance(ev, dict) and ev.get("version_id") and ev.get("region_id"):
                try:
                    keys.add((UUID(str(ev["version_id"])), str(ev["region_id"])))
                except ValueError:
                    pass
    # 3) targeted_lookup clause refs
    lookup = sections.get("targeted_lookup")
    if isinstance(lookup, dict):
        access._collect_section_clause_keys(lookup, keys)
    # 4) persisted structured_report evidence (only published entries captured at snapshot time)
    structured = sections.get("structured_report")
    if isinstance(structured, dict):
        for ev in structured.get("evidence") or []:
            if (
                isinstance(ev, dict)
                and ev.get("kind") == "knowledge_clause"
                and ev.get("version_id")
                and ev.get("region_id")
            ):
                try:
                    keys.add((UUID(str(ev["version_id"])), str(ev["region_id"])))
                except ValueError:
                    pass
    return keys


def inspect_report_evidence_access(
    session: Session,
    actor_id: UUID,
    report: ReportVersion,
    requirement_version: RequirementVersion,
    scope: access.VersionScope,
) -> EvidenceAccessAudit:
    """Audit live permissions on all evidence used by this report version (AC-P8-07 / T-37)."""
    sections = report.sections if isinstance(report.sections, dict) else {}
    clause_keys = _collect_clause_keys_from_sections(sections)

    blocked = 0
    perm_descriptors: list[dict[str, Any]] = []
    readable_clause_keys: set[tuple[UUID, str]] = set()
    readable_document_keys: set[tuple[UUID, str]] = set()
    data_batch_readable = True

    # 1) Knowledge clauses & dependent appendices recorded at snapshot time
    if clause_keys:
        version_ids = {vid for vid, _ in clause_keys}
        docs = {
            doc.id: doc
            for doc in session.scalars(
                select(DocumentVersion).where(DocumentVersion.id.in_(version_ids))
            )
        }
        knowledge_keys: set[tuple[UUID, str]] = set()
        for vid, rid in sorted(clause_keys, key=lambda pair: (str(pair[0]), pair[1])):
            doc = docs.get(vid)
            if doc is None:
                blocked += 1
            elif doc.visibility == KNOWLEDGE_VISIBILITY:
                knowledge_keys.add((vid, rid))
            elif access.source_readable(session, actor_id, doc):
                perm_descriptors.append({"kind": "doc", "version_id": str(vid), "region_id": rid})
            else:
                blocked += 1

        if knowledge_keys:
            rows = (
                session.execute(
                    published_scope(actor_id, current=False).where(
                        tuple_(DocumentVersion.id, KnowledgeRegion.id).in_(knowledge_keys)
                    )
                )
                .mappings()
                .all()
            )
            visible_map = {(row["version_id"], row["id"]): row for row in rows}
            for vid, rid in sorted(knowledge_keys, key=lambda pair: (str(pair[0]), pair[1])):
                row = visible_map.get((vid, rid))
                if row is None or row["project_code"] not in scope.projects:
                    blocked += 1
                    continue
                readable_clause_keys.add((vid, rid))
                text_hash = hashlib.sha256((row["text"] or "").encode("utf-8")).hexdigest()[:16]
                perm_descriptors.append(
                    {
                        "kind": "knowledge_clause",
                        "version_id": str(vid),
                        "region_id": rid,
                        "text_hash": text_hash,
                    }
                )

    # 2) Bound ReportEvidence document versions & fields
    for entry in access.report_sources(session, report.id):
        source = session.get(DocumentVersion, entry.document_version_id)
        fields = (entry.field_code,) if entry.field_code else ()
        if source is None or not access.source_readable(session, actor_id, source, fields):
            blocked += 1
        else:
            readable_document_keys.add((source.id, entry.field_code or ""))
            perm_descriptors.append(
                {
                    "kind": "report_evidence",
                    "version_id": str(source.id),
                    "field_code": entry.field_code or "",
                    "blob_digest": source.blob_digest,
                }
            )

    # 3) Bound data batch & fields
    if requirement_version.data_batch_id:
        try:
            manifest = batch_store.read_manifest(
                session, actor_id, scope.projects, requirement_version.data_batch_id
            )
            batch_tools.require_batch_fields(
                session, actor_id, manifest, report.data_batch_fields or {}
            )
            perm_descriptors.append(
                {
                    "kind": "data_batch",
                    "batch_id": requirement_version.data_batch_id,
                    "fields": report.data_batch_fields or {},
                }
            )
        except IdentityError:
            blocked += 1
            data_batch_readable = False

    # Include actor's project scope so permission changes invalidate cache
    perm_fingerprint = _canonical_sha256(
        {
            "projects": sorted(scope.projects),
            "descriptors": perm_descriptors,
        }
    )
    return EvidenceAccessAudit(
        all_readable=(blocked == 0),
        blocked_count=blocked,
        permission_fingerprint=perm_fingerprint,
        readable_clause_keys=frozenset(readable_clause_keys),
        readable_document_keys=frozenset(readable_document_keys),
        data_batch_readable=data_batch_readable,
    )


def find_follow_up_intake_id(
    session: Session, actor_id: UUID, requirement_version: RequirementVersion
) -> UUID | None:
    task = session.scalar(
        select(DiagnosisTask)
        .where(DiagnosisTask.requirement_version_id == requirement_version.id)
        .order_by(DiagnosisTask.queued_at.desc())
        .limit(1)
    )
    if task is not None:
        intake = session.get(Intake, task.intake_id)
        if intake is not None and intake.owner_id == actor_id:
            return intake.id
    intake = session.scalar(
        select(Intake)
        .where(Intake.owner_id == actor_id, Intake.base_version_id == requirement_version.id)
        .order_by(Intake.created_at.desc())
        .limit(1)
    )
    return intake.id if intake is not None else None


def build_export_eligibility(
    session: Session,
    actor_id: UUID,
    scope: access.VersionScope,
    requirement_version: RequirementVersion,
    audit: EvidenceAccessAudit,
) -> dict[str, Any]:
    can_start = scope.owner_id == actor_id and access.project_access(
        session, actor_id, scope.projects, write=True
    )
    intake_id = (
        find_follow_up_intake_id(session, actor_id, requirement_version) if can_start else None
    )
    if audit.all_readable:
        return {
            "allowed": True,
            "code": None,
            "message": None,
            "blocked_evidence_count": 0,
            "can_start_new_diagnosis": can_start,
            "follow_up_intake_id": str(intake_id) if intake_id else None,
        }
    return {
        "allowed": False,
        "code": "export_permission_changed",
        "message": (
            "该报告版本所引用的部分证据已超出您当前的读取权限，已阻止整份 PDF 导出"
            "（含服务端已有缓存文件的重新下载），不会生成或交付删减版。"
            "您可按当前权限发起新诊断以生成新版本。"
        ),
        "blocked_evidence_count": audit.blocked_count,
        "can_start_new_diagnosis": can_start,
        "follow_up_intake_id": str(intake_id) if intake_id else None,
    }


def compute_status_fingerprint(report_view: dict[str, Any]) -> str:
    basis = report_view.get("basis_impacts") or {}
    current_impacts = [
        {
            "id": str(item.get("id", "")),
            "source_kind": item.get("source_kind"),
            "rule_code": item.get("rule_code"),
            "rule_version": item.get("rule_version"),
            "mapping_revision_no": item.get("mapping_revision_no"),
            "verdict": item.get("verdict"),
        }
        for item in (basis.get("current") or [])
        if isinstance(item, dict)
    ]
    human_review = report_view.get("human_review") or {}
    return _canonical_sha256(
        {
            "report_id": str(report_view["report_id"]),
            "version_no": report_view["version_no"],
            "requirement_version_no": report_view["requirement_version_no"],
            "diagnosis_status": report_view["diagnosis_status"],
            "review_status": report_view["review_status"],
            "review_closed_at": human_review.get("closed_at"),
            "opinion_ids": [str(op.get("id", "")) for op in (human_review.get("opinions") or [])],
            "is_latest_version": bool(report_view.get("is_latest_version", True)),
            "latest_version_no": report_view.get("latest_version_no"),
            "needs_rediagnosis": bool(basis.get("needs_rediagnosis")),
            "needs_check": bool(basis.get("needs_check")),
            "original_review_status": basis.get("original_review_status"),
            "original_review_closed_at": basis.get("original_review_closed_at"),
            "current_impacts": current_impacts,
            "content_fingerprint": report_view.get("content_fingerprint"),
        }
    )


def export_or_fetch_cached_pdf(
    session: Session,
    actor_id: UUID,
    report_id: UUID,
    version_no: int,
    *,
    cache_id: UUID | None = None,
    now: datetime | None = None,
) -> tuple[bytes, ReportPdfCache, dict[str, Any], bool]:
    """Export or serve cached PDF strictly gated by live permissions and T-37 fingerprints."""
    scope = access.find_version(session, "reports", report_id, version_no)
    if not access._base_read_allowed(session, actor_id, scope):
        raise not_found()
    report = scope.version
    assert isinstance(report, ReportVersion)
    requirement_version = session.get(RequirementVersion, report.requirement_version_id)
    if requirement_version is None:
        raise not_found()

    # Live evidence permission gate BEFORE touching any cache (AC-P8-05 / AC-P8-07)
    audit = inspect_report_evidence_access(session, actor_id, report, requirement_version, scope)
    if not audit.all_readable:
        eligibility = build_export_eligibility(session, actor_id, scope, requirement_version, audit)
        raise IdentityError(
            "export_permission_changed",
            eligibility["message"],
            403,
            details={
                "report_id": str(report.report_id),
                "version_no": report.version_no,
                "requirement_id": str(requirement_version.requirement_id),
                "requirement_version_no": requirement_version.version_no,
                "blocked_evidence_count": eligibility["blocked_evidence_count"],
                "can_start_new_diagnosis": eligibility["can_start_new_diagnosis"],
                "follow_up_intake_id": eligibility["follow_up_intake_id"],
            },
        )

    from app.modules.reports.builder import assemble_web_report

    report_view = assemble_web_report(session, actor_id, report_id, version_no)
    status_fp = compute_status_fingerprint(report_view)
    perm_fp = audit.permission_fingerprint
    moment = now or datetime.now(UTC)
    store = configured_store()

    if cache_id is not None:
        cached = session.scalar(
            select(ReportPdfCache).where(
                ReportPdfCache.id == cache_id,
                ReportPdfCache.report_version_id == report.id,
            )
        )
        if cached is None:
            raise not_found()
        if cached.status_fingerprint != status_fp or cached.permission_fingerprint != perm_fp:
            raise IdentityError(
                "pdf_cache_invalidated",
                "报告状态或权限已发生变化，原缓存 PDF 已失效，请重新导出当前状态快照。",
                409,
                details={
                    "report_id": str(report.report_id),
                    "version_no": report.version_no,
                    "export_url": report_view["pdf_url"],
                },
            )
        try:
            pdf_bytes = _read_cached_blob(session, store, cached.blob_digest)
        except BlobUnavailable:
            raise not_found() from None
        cached.last_accessed_at = moment
        session.flush()
        return pdf_bytes, cached, report_view, True

    cached = session.scalar(
        select(ReportPdfCache).where(
            ReportPdfCache.report_version_id == report.id,
            ReportPdfCache.status_fingerprint == status_fp,
            ReportPdfCache.permission_fingerprint == perm_fp,
        )
    )
    if cached is not None:
        try:
            pdf_bytes = _read_cached_blob(session, store, cached.blob_digest)
            cached.last_accessed_at = moment
            session.flush()
            return pdf_bytes, cached, report_view, True
        except BlobUnavailable:
            # Blob missing on disk; delete stale cache row and regenerate cleanly
            session.delete(cached)
            session.flush()

    pdf_bytes, exported_at = render_report_pdf(report_view, exported_at=moment)
    blob = save_blob(session, store, BytesIO(pdf_bytes), max_bytes=MAX_CACHED_PDF_BYTES)
    session.execute(
        insert(ReportPdfCache)
        .values(
            id=uuid4(),
            report_version_id=report.id,
            status_fingerprint=status_fp,
            permission_fingerprint=perm_fp,
            blob_digest=blob.digest,
            exported_at=exported_at,
            created_at=moment,
            last_accessed_at=moment,
        )
        .on_conflict_do_nothing(
            index_elements=[
                ReportPdfCache.report_version_id,
                ReportPdfCache.status_fingerprint,
                ReportPdfCache.permission_fingerprint,
            ]
        )
    )
    entry = session.scalar(
        select(ReportPdfCache).where(
            ReportPdfCache.report_version_id == report.id,
            ReportPdfCache.status_fingerprint == status_fp,
            ReportPdfCache.permission_fingerprint == perm_fp,
        )
    )
    assert entry is not None
    return pdf_bytes, entry, report_view, False


def _blob_size(session: Session, digest: str) -> int:
    from app.modules.resources.models import FileBlob

    blob = session.get(FileBlob, digest)
    if blob is None:
        raise BlobUnavailable("Missing PDF cache blob metadata")
    return blob.byte_size


def _read_cached_blob(session: Session, store, digest: str) -> bytes:
    return store.read(digest, _blob_size(session, digest))


def cleanup_stale_pdf_cache(
    session: Session,
    *,
    max_age_days: int = DEFAULT_CACHE_TTL_DAYS,
    now: datetime | None = None,
) -> int:
    """Remove report PDF cache entries not accessed within max_age_days (T-37)."""
    from app.modules.operations.retention_cache import queue_blobs

    cutoff = (now or datetime.now(UTC)) - timedelta(days=max_age_days)
    digests = session.scalars(
        delete(ReportPdfCache)
        .where(ReportPdfCache.last_accessed_at < cutoff)
        .returning(ReportPdfCache.blob_digest)
    ).all()
    queue_blobs(session, digests)
    return len(digests)
