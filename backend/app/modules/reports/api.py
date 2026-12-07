from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from app.modules.identity.api import PREFIX, _operation, require_same_origin
from app.modules.reports.builder import assemble_web_report
from app.modules.reports.export_service import export_or_fetch_cached_pdf
from app.modules.resources.api import Revision

router = APIRouter(prefix=f"{PREFIX}/reports", dependencies=[Depends(require_same_origin)])


@router.get("/{report_id}/versions/{version_no}/web")
def get_web_report(request: Request, report_id: UUID, version_no: Revision):
    with _operation(request) as (session, actor):
        return assemble_web_report(session, actor.id, report_id, version_no)


@router.get("/{report_id}/versions/{version_no}/pdf/cache/{cache_id}")
def download_cached_pdf(request: Request, report_id: UUID, version_no: Revision, cache_id: UUID):
    with _operation(request) as (session, actor):
        return build_pdf_response(session, actor.id, report_id, version_no, cache_id=cache_id)


def build_pdf_response(
    session,
    actor_id: UUID,
    report_id: UUID,
    version_no: int,
    *,
    cache_id: UUID | None = None,
) -> Response:
    pdf_bytes, cache_entry, report_view, hit = export_or_fetch_cached_pdf(
        session, actor_id, report_id, version_no, cache_id=cache_id
    )
    filename = f"{report_view['report_code']}.pdf"
    cache_url = (
        f"{PREFIX}/reports/{report_view['report_id']}"
        f"/versions/{report_view['version_no']}/pdf/cache/{cache_entry.id}"
    )
    return Response(
        pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "X-Report-Id": str(report_view["report_id"]),
            "X-Report-Version": str(report_view["version_no"]),
            "X-Requirement-Version": str(report_view["requirement_version_no"]),
            "X-Report-Fingerprint": str(report_view["content_fingerprint"]),
            "X-Status-Fingerprint": str(cache_entry.status_fingerprint),
            "X-Permission-Fingerprint": str(cache_entry.permission_fingerprint),
            "X-PDF-Cache": "hit" if hit else "miss",
            "X-PDF-Cache-Id": str(cache_entry.id),
            "X-PDF-Cache-Url": cache_url,
            "X-Exported-At": cache_entry.exported_at.isoformat(),
            "X-Snapshot-Notice": "static-export-snapshot",
        },
    )
