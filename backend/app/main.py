import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.modules.assets.api import router as assets_router
from app.modules.assets.quality_admin_api import router as quality_admin_router
from app.modules.diagnosis.api import report_router, task_router
from app.modules.diagnosis.api import router as diagnosis_router
from app.modules.governance.api import governance_router, rules_router
from app.modules.governance.calendar_api import calendar_router
from app.modules.governance.impact_api import impact_router
from app.modules.governance.review_api import review_router
from app.modules.identity.api import PREFIX
from app.modules.identity.api import router as identity_router
from app.modules.identity.errors import IdentityError
from app.modules.knowledge.api import router as knowledge_router
from app.modules.knowledge.source_api import router as source_rules_router
from app.modules.models.budget_api import router as budget_router
from app.modules.operations.health import router
from app.modules.operations.schema import schema_status
from app.modules.qa.api import router as qa_router
from app.modules.reports.api import router as reports_router
from app.modules.resources.api import router as resources_router
from app.modules.resources.storage import BlobTooLarge, BlobUnavailable


@asynccontextmanager
async def lifespan(app: FastAPI):
    status = await run_in_threadpool(schema_status)
    if not status.ready:
        logging.getLogger("uvicorn.error").warning("Business API paused: %s", status.details())
    yield


app = FastAPI(title="CXO 诊断智能体 API", lifespan=lifespan)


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
    response = await call_next(request)
    if request.url.path.startswith(PREFIX + "/"):
        response.headers["Cache-Control"] = "no-store"
    return response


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
