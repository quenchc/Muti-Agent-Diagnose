import os
from pathlib import Path

import psycopg
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

router = APIRouter(prefix="/health", tags=["health"])


def database_connection():
    return psycopg.connect(
        host=os.environ.get("POSTGRES_HOST", "postgres"),
        dbname=os.environ.get("POSTGRES_DB", "cxo_diag"),
        user=os.environ.get("POSTGRES_USER", "cxo_diag"),
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=2,
        options="-c statement_timeout=2000",
    )


def database_ready() -> bool:
    try:
        with database_connection() as connection:
            row = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')"
            ).fetchone()
        return bool(row and row[0])
    except (KeyError, psycopg.Error):
        return False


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
    checks = {"database": database_ready(), "broker": broker_ready(), "storage": storage_ready()}
    ready = all(checks.values())
    return JSONResponse(
        {"status": "ok" if ready else "unavailable", "checks": checks},
        status_code=200 if ready else 503,
    )
