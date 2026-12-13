import logging
import os
import re
from contextlib import asynccontextmanager

from anyio import CancelScope
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg import Error as DatabaseError
from starlette.concurrency import run_in_threadpool

from app.database import database_connection
from app.modules.assets.api import router as assets_router
from app.modules.assets.quality_admin_api import router as quality_admin_router
from app.modules.diagnosis.api import report_router, task_router
from app.modules.diagnosis.api import router as diagnosis_router
from app.modules.evaluation.api import router as evaluation_router
from app.modules.governance.api import governance_router, rules_router
from app.modules.governance.calendar_api import calendar_router
from app.modules.governance.impact_api import impact_router
from app.modules.governance.review_api import review_router
from app.modules.identity.api import PREFIX
from app.modules.identity.api import router as identity_router
from app.modules.identity.errors import IdentityError
from app.modules.identity.security import COOKIE
from app.modules.knowledge.api import router as knowledge_router
from app.modules.knowledge.source_api import router as source_rules_router
from app.modules.models.budget_api import router as budget_router
from app.modules.operations import maintenance, recovery_state, technical_logs
from app.modules.operations.business_retention_api import router as business_retention_router
from app.modules.operations.evaluation_retention_api import router as evaluation_retention_router
from app.modules.operations.health import router
from app.modules.operations.schema import schema_status
from app.modules.qa.api import router as qa_router
from app.modules.reports.api import router as reports_router
from app.modules.resources.api import router as resources_router
from app.modules.resources.storage import BlobTooLarge, BlobUnavailable

technical_logs.configure_logging("api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    status = await run_in_threadpool(schema_status)
    if not status.ready:
        logging.getLogger("uvicorn.error").warning("Business API paused: %s", status.details())
    yield


app = FastAPI(title="CXO 诊断智能体 API", lifespan=lifespan)
MAINTENANCE_STATUS = f"{PREFIX}/maintenance/status"
PDF_EXPORT = re.compile(rf"{PREFIX}/reports/[^/]+/versions/[^/]+/pdf(?:/.*)?/?$")
READ_ONLY_POSTS = {
    f"{PREFIX}/knowledge/search",
    f"{PREFIX}/knowledge/retrieve",
    f"{PREFIX}/knowledge/sources/resolve",
}


@app.get(MAINTENANCE_STATUS)
def maintenance_status():
    try:
        message = {"state": maintenance.state()}
        with database_connection() as connection:
            recovery = recovery_state.status(connection)
            if recovery:
                model_rows = connection.execute(
                    "SELECT model_status FROM cxo_recovery.state WHERE id"
                ).fetchone()[0]
                message["recovery"] = {
                    "access": "reviewed" if recovery[4] else "pending",
                    "billing": "reviewed" if recovery[5] else "pending",
                    "reconfigure_external_credentials": (
                        os.environ.get("CXO_EXTERNAL_CREDENTIAL_CONFIGURED") != "1"
                    ),
                    "unavailable_features": sorted(
                        {
                            row["feature"]
                            for row in model_rows
                            if row.get("feature") and row["status"] != "matched"
                        }
                    ),
                }
        return message
    except (DatabaseError, KeyError, ValueError):
        return JSONResponse({"state": "unavailable"}, status_code=503)


@app.exception_handler(IdentityError)
async def identity_error(request: Request, error: IdentityError):
    return JSONResponse(
        {"code": error.code, "message": str(error), "details": error.details},
        status_code=error.status,
    )


@app.exception_handler(BlobTooLarge)
async def blob_too_large(request: Request, error: BlobTooLarge):
    return JSONResponse(
        {"code": "attachment_too_large", "message": "附件超过单件或需求总量限制", "details": None},
        status_code=413,
    )


@app.exception_handler(BlobUnavailable)
async def blob_unavailable(request: Request, error: BlobUnavailable):
    return JSONResponse(
        {"code": "storage_unavailable", "message": "已授权的文件暂不可用", "details": None},
        status_code=503,
    )


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, error: RequestValidationError):
    if not request.url.path.startswith(PREFIX + "/"):
        return await request_validation_exception_handler(request, error)
    fields = [".".join(map(str, item["loc"])) for item in error.errors()]
    return JSONResponse(
        {"code": "invalid_input", "message": "请检查输入格式", "details": {"fields": fields}},
        status_code=422,
    )


@app.middleware("http")
async def require_current_schema(request: Request, call_next):
    if request.url.path not in {"/health/live", "/health/ready"}:
        status = await run_in_threadpool(schema_status)
        if not status.ready:
            if request.url.path.startswith(PREFIX + "/"):
                return JSONResponse(
                    {
                        "code": "schema_unavailable",
                        "message": "数据库暂未就绪",
                        "details": status.details(),
                    },
                    status_code=503,
                    headers={"Cache-Control": "no-store"},
                )
            return JSONResponse(
                {"status": "unavailable", "schema": status.details()}, status_code=503
            )
    if (
        request.url.path.startswith(PREFIX + "/")
        and request.url.path != MAINTENANCE_STATUS
        and (
            COOKIE in request.cookies
            or (request.method == "POST" and request.url.path == f"{PREFIX}/auth/login")
        )
    ):
        response = await admit_business_request(request, call_next)
    else:
        response = await call_next(request)
    if request.url.path.startswith(PREFIX + "/"):
        response.headers["Cache-Control"] = "no-store"
    return response


async def admit_business_request(request, call_next):
    group = request.url.path[len(PREFIX) + 1 :].split("/", 1)[0]
    label = f"api:{request.method}:{group}" if group.isascii() and group.isalpha() else "api"
    guard = maintenance.writer(label[:55])
    with CancelScope(shield=True):
        try:
            admitted = await run_in_threadpool(guard.__enter__)
        except (DatabaseError, KeyError, ValueError):
            return JSONResponse(
                {"code": "schema_unavailable", "message": "数据库暂未就绪", "details": None},
                status_code=503,
            )
    try:
        if admitted is None:
            if await run_in_threadpool(maintenance.state) == "retired":
                return JSONResponse(
                    {"code": "deployment_retired", "message": "此部署已退役", "details": None},
                    status_code=503,
                )
            read_only = request.method in {"GET", "HEAD", "OPTIONS"} or (
                request.method == "POST" and request.url.path in READ_ONLY_POSTS
            )
            if not read_only or PDF_EXPORT.fullmatch(request.url.path):
                return JSONResponse(
                    {
                        "code": "maintenance_active",
                        "message": "系统维护中，业务写入和 PDF 导出暂不可用。",
                        "details": None,
                    },
                    status_code=503,
                )
            request.state.maintenance_read_only = True
        return await call_next(request)
    finally:
        with CancelScope(shield=True):
            await run_in_threadpool(guard.__exit__, None, None, None)


app.include_router(router)
app.include_router(identity_router)
app.include_router(resources_router)
app.include_router(assets_router)
app.include_router(quality_admin_router)
app.include_router(source_rules_router)
app.include_router(knowledge_router)
app.include_router(qa_router)
app.include_router(diagnosis_router)
app.include_router(task_router)
app.include_router(report_router)
app.include_router(reports_router)
app.include_router(budget_router)
app.include_router(rules_router)
app.include_router(governance_router)
app.include_router(review_router)
app.include_router(calendar_router)
app.include_router(impact_router)
app.include_router(business_retention_router)
app.include_router(evaluation_retention_router)
app.include_router(evaluation_router)
technical_logs.install_http_logging(app, "api")
