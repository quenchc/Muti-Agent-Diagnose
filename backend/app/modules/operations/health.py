import os
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from app.modules.operations.schema import schema_status

router = APIRouter(prefix="/health", tags=["health"])


def broker_ready() -> bool:
    try:
        with Redis.from_url(
            os.environ["CELERY_BROKER_URL"],
            socket_connect_timeout=2,
            socket_timeout=2,
            retry=Retry(NoBackoff(), 0),
        ) as broker:
            return bool(broker.ping())
    except (KeyError, ValueError, RedisError):
        return False


def storage_ready() -> bool:
    data_path = os.environ.get("CXO_DATA_PATH")
    return bool(
        data_path and Path(data_path).is_dir() and os.access(data_path, os.R_OK | os.W_OK | os.X_OK)
    )


@router.get("/live")
def liveness():
    return {"status": "ok"}


@router.get("/ready")
def readiness():
    schema = schema_status()
    checks = {"database": schema.ready, "broker": broker_ready(), "storage": storage_ready()}
    ready = all(checks.values())
    response = {"status": "ok" if ready else "unavailable", "checks": checks}
    if not schema.ready:
        response["schema"] = schema.details()
    return JSONResponse(
        response,
        status_code=200 if ready else 503,
    )
