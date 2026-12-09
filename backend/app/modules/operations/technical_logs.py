import json
import logging
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from uuid import UUID

DEFAULT_RETENTION_DAYS = 30
_DATABASE = "technical-logs.sqlite3"
_APPLICATION_ID = 0x43584F4C  # CXOL
_MANAGED_FILES = (_DATABASE, f"{_DATABASE}-journal", f"{_DATABASE}-wal", f"{_DATABASE}-shm")
_COMPONENTS = {"api", "worker", "model"}
_EVENTS = {"http_request", "framework_warning", "operation", "tool_call", "service_status"}
_PHASES = {
    "http",
    "startup",
    "diagnosis",
    "diagnosis_reconcile",
    "knowledge_parse",
    "knowledge_index",
    "log_retention",
    "cache_retention",
    "inference",
}
_TOOLS = {"embeddings", "rerank", "context_budget", "parse", "review"}
_METHODS = {"GET", "HEAD", "POST", "PUT", "DELETE", "CONNECT", "OPTIONS", "TRACE", "PATCH"}
_SOURCES = {
    "app",
    "uvicorn",
    "celery",
    "kombu",
    "redis",
    "sqlalchemy",
    "psycopg",
    "httpx",
    "httpx2",
    "httpcore",
    "transformers",
    "huggingface_hub",
    "torch",
    "docling",
    "rapidocr",
    "pydantic",
}
_ERROR_TYPES = {
    ("app", "InvalidModelInput"): "validation_error",
    ("app", "MaintenancePause"): "maintenance_pause",
    ("app", "IdentityError"): "authorization_error",
    ("app", "QueueFull"): "queue_full",
    ("asyncio", "CancelledError"): "cancelled",
    ("builtins", "ConnectionError"): "connection_error",
    ("builtins", "OSError"): "io_error",
    ("builtins", "TimeoutError"): "timeout",
    ("builtins", "ValueError"): "invalid_value",
    ("fastapi", "RequestValidationError"): "validation_error",
    ("httpx", "HTTPStatusError"): "upstream_error",
    ("httpx", "TimeoutException"): "timeout",
    ("httpx2", "HTTPStatusError"): "upstream_error",
    ("httpx2", "TimeoutException"): "timeout",
    ("psycopg", "Error"): "database_error",
    ("pydantic_core", "ValidationError"): "validation_error",
    ("sqlite3", "Error"): "database_error",
    ("sqlalchemy", "IntegrityError"): "integrity_error",
    ("sqlalchemy", "SQLAlchemyError"): "database_error",
}
_ERROR_CODES = {*_ERROR_TYPES.values(), "schema_unavailable", "unhandled_error"}


class LogStorageError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def _timestamp(moment: datetime) -> int:
    return int(moment.timestamp() * 1_000_000)


def retention_days() -> int:
    raw = os.environ.get("CXO_TECH_LOG_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS))
    if raw.isascii() and raw.isdecimal() and len(raw) <= 6:
        days = int(raw)
        if 1 <= days <= 365_000:
            return days
    raise LogStorageError("CXO_TECH_LOG_RETENTION_DAYS must be a positive number of days.")


def _dir_entry(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _database_path() -> Path | None:
    raw = os.environ.get("CXO_TECH_LOG_PATH")
    if raw is None:
        return None
    directory = Path(raw)
    if (
        not directory.is_absolute()
        or directory == Path(directory.anchor)
        or ".." in directory.parts
    ):
        raise LogStorageError("The technical log path must be a dedicated absolute directory.")
    for parent in (*reversed(directory.parents), directory):
        info = _dir_entry(parent)
        if info is None or not stat.S_ISDIR(info.st_mode) or _is_link(info):
            raise LogStorageError("The technical log path must be an existing, regular directory.")

    for name in ("CXO_DATA_PATH", "CXO_BACKUP_PATH", "CXO_RESTORE_PATH", "CXO_MODEL_CACHE"):
        raw = os.environ.get(name)
        if raw:
            protected = Path(raw).resolve()
            if directory.is_relative_to(protected) or protected.is_relative_to(directory):
                raise LogStorageError(
                    "The technical log directory must be separate from application data."
                )
    for name in _MANAGED_FILES:
        info = _dir_entry(directory / name)
        if info is not None and (
            _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
        ):
            raise LogStorageError(
                "Technical log storage must be a regular file with a single link."
            )
    return directory / _DATABASE


@contextmanager
def _connection(path: Path, *, create: bool = False):
    if create:
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
    url = f"{path.as_uri()}?mode=rw"
    with closing(sqlite3.connect(url, timeout=2, uri=True)) as db, db:
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("BEGIN IMMEDIATE")
        marker = db.execute("PRAGMA application_id").fetchone()[0]
        if (
            marker == 0
            and create
            and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        ):
            # Reclaim expired pages at commit, including on unattended deployments.
            db.execute("PRAGMA auto_vacuum = FULL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "id INTEGER PRIMARY KEY, produced_at INTEGER NOT NULL, fields TEXT NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS events_produced_at ON events (produced_at)")
            db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
        elif marker != _APPLICATION_ID:
            raise LogStorageError("The configured technical log database has an unexpected format.")
        yield db


def storage_usage() -> int:
    path = _database_path()
    if path is None:
        return 0
    return sum(info.st_size for name in _MANAGED_FILES if (info := _dir_entry(path.parent / name)))


def cleanup(*, now: datetime | None = None) -> dict[str, int]:
    days = retention_days()
    stats = {"retention_days": days, "records_removed": 0, "bytes_removed": 0}
    path = _database_path()
    if path is not None and path.exists():
        before = storage_usage()
        cutoff = (now or _now()) - timedelta(days=days)
        with _connection(path) as db:
            stats["records_removed"] = db.execute(
                "DELETE FROM events WHERE produced_at <= ?", (_timestamp(cutoff),)
            ).rowcount
        stats["bytes_removed"] = max(0, before - storage_usage())
    return stats


def _error_type(error: BaseException | str) -> str:
    if type(error) is str and error in _ERROR_CODES:
        return error
    if isinstance(error, BaseExceptionGroup):
        return _error_type(error.exceptions[0])
    for cls in type(error).__mro__:
        key = (cls.__module__.split(".", 1)[0], cls.__name__)
        if key in _ERROR_TYPES:
            return _ERROR_TYPES[key]
    return "unhandled_error"


def _identifier(value) -> str | None:
    if type(value) is UUID:
        return str(value)
    if type(value) is str and len(value) == 36:
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return None


def _write(component: str, event: str, fields: dict) -> None:
    if component not in _COMPONENTS or event not in _EVENTS:
        return
    now = _now()
    try:
        path = _database_path()
        if path is not None:
            entry = {
                "time": now.isoformat(timespec="milliseconds"),
                "component": component,
                "event": event,
                **fields,
            }
            with _connection(path, create=True) as db:
                db.execute(
                    "INSERT INTO events (produced_at, fields) VALUES (?, ?)",
                    (_timestamp(now), json.dumps(entry, separators=(",", ":"))),
                )
    except (OSError, sqlite3.Error, LogStorageError):
        # An unavailable log sink must not break business requests or echo raw errors.
        return


def log_event(
    component,
    event,
    *,
    phase=None,
    task_id=None,
    tool=None,
    elapsed_ms=None,
    calls=None,
    error=None,
    status=None,
    evidence_ids=(),
):
    fields = {}
    if phase in _PHASES:
        fields["phase"] = phase
    if tool in _TOOLS:
        fields["tool"] = tool
    if error is not None:
        fields["error_type"] = _error_type(error)
    for key, value, upper in (
        ("elapsed_ms", elapsed_ms, 2**63),
        ("calls", calls, 2**31),
        ("status", status, 600),
    ):
        if type(value) is int and (100 if key == "status" else 0) <= value < upper:
            fields[key] = value
    if identifier := _identifier(task_id):
        fields["task_id"] = identifier
    identifiers = [item for value in evidence_ids if (item := _identifier(value))]
    if identifiers:
        fields["evidence_ids"] = identifiers
    _write(component, event, fields)


class TechnicalLogHandler(logging.Handler):
    def __init__(self, component: str):
        super().__init__(logging.WARNING)
        self.component = component

    def emit(self, record: logging.LogRecord) -> None:
        # Never format the record. Message arguments, exception text, traceback and extras
        # may contain a request body, SQL statement or complete model interaction.
        if record.levelno < logging.WARNING or record.name == "uvicorn.access":
            return
        source = record.name.split(".", 1)[0]
        level = "error" if record.levelno >= logging.ERROR else "warning"
        fields = {"source": source if source in _SOURCES else "third_party", "level": level}
        if record.exc_info and record.exc_info[1] is not None:
            fields["error_type"] = _error_type(record.exc_info[1])
        _write(self.component, "framework_warning", fields)


def configure_logging(component: str) -> None:
    if _database_path() is None:
        return
    retention_days()
    logging.raiseExceptions = False
    root = logging.getLogger()
    root.handlers = [TechnicalLogHandler(component)]
    root.setLevel(logging.WARNING)
    for logger in root.manager.loggerDict.copy().values():
        if isinstance(logger, logging.Logger):
            logger.handlers.clear()
            logger.propagate = True
    logging.captureWarnings(True)


class _TechnicalHTTPLogging:
    def __init__(self, app, *, component, routes):
        self.app = app
        self.component = component
        self.routes = routes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not os.environ.get("CXO_TECH_LOG_PATH"):
            await self.app(scope, receive, send)
            return
        started = perf_counter()
        status = 500
        error = None

        async def capture_status(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture_status)
        except Exception as exc:
            error = _error_type(exc)
            raise
        finally:
            route = self.routes.get(id(scope.get("route")))
            if route not in {"/health/live", "/health/ready"} or status >= 400:
                fields = {
                    "phase": "http",
                    "status": status,
                    "elapsed_ms": round((perf_counter() - started) * 1000),
                }
                if route:
                    fields["route"] = route
                method = scope.get("method")
                if method in _METHODS:
                    fields["method"] = method
                if error or status == 422:
                    fields["error_type"] = error or "validation_error"
                _write(self.component, "http_request", fields)


def install_http_logging(app, component: str) -> None:
    routes = {id(route): route.path for route in app.routes if hasattr(route, "path")}
    app.add_middleware(_TechnicalHTTPLogging, component=component, routes=routes)
