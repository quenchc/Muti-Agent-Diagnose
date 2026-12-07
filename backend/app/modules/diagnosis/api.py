from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.responses import RedirectResponse

from app.modules.diagnosis import attachments, extraction, progress, redrafting, service, streaming
from app.modules.diagnosis.schemas import (
    ApplyReportDraft,
    Attachment,
    Change,
    Confirm,
    Recommendation,
    Reply,
    Resolve,
    SendMessage,
    Start,
    SubmitIntake,
)
from app.modules.identity.api import PREFIX, _operation, require_same_origin
from app.modules.resources.api import Revision

router = APIRouter(prefix=f"{PREFIX}/diagnosis", dependencies=[Depends(require_same_origin)])
task_router = APIRouter(prefix=f"{PREFIX}/diagnoses", dependencies=[Depends(require_same_origin)])
report_router = APIRouter(prefix=f"{PREFIX}/reports", dependencies=[Depends(require_same_origin)])


@router.post("/recommend")
def recommend(request: Request, data: Recommendation):
    with _operation(request):
        return {"mode": extraction.recommend(data.text)}


@router.get("/options")
def options(request: Request):
    with _operation(request) as (session, actor):
        return {
            "projects": extraction.available_projects(session, actor.id),
            "attachments": attachments.available(session, actor.id),
        }


@router.get("/qa-sessions/{session_id}/attachments")
def session_attachments(request: Request, session_id: UUID):
    with _operation(request) as (session, actor):
        return [
            attachments.view(session, row)
            for row in attachments.session_versions(session, actor.id, session_id)
        ]


@router.post("/qa-sessions/{session_id}/attachments", status_code=201)
def attach_in_session(request: Request, session_id: UUID, data: Attachment):
    with _operation(request, admin_write=True) as (session, actor):
        return attachments.attach_to_session(session, actor.id, session_id, data.version_id)


@router.delete("/qa-sessions/{session_id}/attachments/{version_id}", status_code=204)
def unlink_in_session(request: Request, session_id: UUID, version_id: UUID):
    with _operation(request, admin_write=True) as (session, actor):
        attachments.unlink_from_session(session, actor.id, session_id, version_id)
    return Response(status_code=204)


@router.get("/intakes")
def list_intakes(request: Request):
    with _operation(request) as (session, actor):
        return service.list_intakes(session, actor.id)


@router.get("/report-versions")
def list_report_versions(request: Request):
    with _operation(request) as (session, actor):
        return redrafting.report_versions(session, actor.id)


@router.post("/intakes", status_code=201)
def create_intake(request: Request, data: Start):
    with _operation(request, admin_write=True) as (session, actor):
        intake = service.start(session, actor.id, data.qa_session_id, data.text)
        return service.detail(session, actor.id, intake)


@router.get("/intakes/{intake_id}")
def read_intake(request: Request, intake_id: UUID, include_anomalies: bool = False):
    with _operation(request) as (session, actor):
        intake = service.own_intake(session, actor.id, intake_id)
        return service.detail(session, actor.id, intake, include_anomalies)


@router.patch("/intakes/{intake_id}")
def edit_intake(request: Request, intake_id: UUID, data: Change):
    with _operation(request, admin_write=True) as (session, actor):
        intake = service.edit(session, actor.id, intake_id, data)
        return service.detail(session, actor.id, intake)


@router.post("/intakes/{intake_id}/messages")
def add_message(request: Request, intake_id: UUID, data: SendMessage):
    with _operation(request, admin_write=True) as (session, actor):
        intake = service.supplement(session, actor.id, intake_id, data)
        return service.detail(session, actor.id, intake)


@router.post("/intakes/{intake_id}/resolve")
def resolve(request: Request, intake_id: UUID, data: Resolve):
    with _operation(request, admin_write=True) as (session, actor):
        intake = service.resolve_conflict(session, actor.id, intake_id, data)
        return service.detail(session, actor.id, intake)


@router.post("/intakes/{intake_id}/confirm", status_code=201)
def submit(request: Request, intake_id: UUID, data: Confirm):
    with _operation(request, admin_write=True) as (session, actor):
        intake = service.submit(session, actor.id, intake_id, data.revision)
        return service.detail(session, actor.id, intake)


@router.post("/intakes/{intake_id}/follow-up")
def start_follow_up(request: Request, intake_id: UUID):
    with _operation(request, admin_write=True) as (session, actor):
        return redrafting.follow_up(session, actor.id, intake_id)


@report_router.get("/{report_id}/versions/{version_no}/audiences")
def report_audiences(request: Request, report_id: UUID, version_no: Revision):
    with _operation(request) as (session, actor):
        return redrafting.read_report_rows(session, actor.id, report_id, version_no)


@report_router.post("/{report_id}/versions/{version_no}/audiences/{row_id}/draft-preview")
def preview_report(request: Request, report_id: UUID, version_no: Revision, row_id: UUID):
    with _operation(request, admin_write=True) as (session, actor):
        return redrafting.report_preview(session, actor.id, report_id, version_no, row_id)


@report_router.post("/{report_id}/versions/{version_no}/audiences/{row_id}/draft-preview/apply")
def apply_report(
    request: Request, report_id: UUID, version_no: Revision, row_id: UUID, data: ApplyReportDraft
):
    with _operation(request, admin_write=True) as (session, actor):
        return redrafting.report_preview(session, actor.id, report_id, version_no, row_id, data)


@task_router.post("", status_code=201)
def create_diagnosis(request: Request, data: SubmitIntake):
    return submit(request, data.intake_id, data)["task"]


@task_router.get("/{task_id}")
def read_task(request: Request, task_id: UUID):
    with _operation(request) as (session, actor):
        return service.task_view(session, actor.id, service.task_by_id(session, task_id))


@task_router.get("/{task_id}/events")
def task_events(request: Request, task_id: UUID):
    return streaming.response(request, task_id)


@task_router.get("/{task_id}/events/{sequence}/evidence/{index}")
def task_evidence(
    request: Request,
    task_id: UUID,
    sequence: Annotated[int, Path(ge=1, le=streaming.MAX_SEQUENCE)],
    index: Annotated[int, Path(ge=0, le=11)],
):
    with _operation(request) as (session, actor):
        task = service.task_by_id(session, task_id)
        service.task_view(session, actor.id, task)
        target = progress.evidence_target(session, actor.id, task, sequence, index)
        return RedirectResponse(target)


@task_router.post("/{task_id}/reply")
def reply(request: Request, task_id: UUID, data: Reply):
    with _operation(request, admin_write=True) as (session, actor):
        task = service.reply(session, actor.id, task_id, data)
        return service.task_view(session, actor.id, task)


@task_router.post("/{task_id}/cancel")
def cancel(request: Request, task_id: UUID):
    with _operation(request, admin_write=True) as (session, actor):
        return service.task_view(session, actor.id, service.cancel(session, actor.id, task_id))


@task_router.post("/{task_id}/resume")
def resume(request: Request, task_id: UUID):
    with _operation(request, admin_write=True) as (session, actor):
        return service.task_view(session, actor.id, service.resume(session, actor.id, task_id))
