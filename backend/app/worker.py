import os
import sys
from collections.abc import Callable
from time import perf_counter

from celery import Celery
from celery.signals import setup_logging, worker_init

from app.database import get_engine
from app.modules.diagnosis.queue import expire_attempts, run_next
from app.modules.knowledge.index import run_pending
from app.modules.knowledge.queue import process_next
from app.modules.operations import maintenance, technical_logs
from app.modules.operations.schema import MAINTENANCE, schema_status

celery_app = Celery("cxo_diag", broker=os.environ["CELERY_BROKER_URL"])
celery_app.conf.update(
    broker_connection_retry_on_startup=True,
    worker_hijack_root_logger=False,
    worker_redirect_stdouts=False,
    beat_schedule={
        "parse-knowledge": {
            "task": "knowledge.parse_next",
            "schedule": 5.0,
            "options": {"expires": 5},
        },
        "index-knowledge": {
            "task": "knowledge.index_pending",
            "schedule": 7.0,
            "options": {"expires": 7},
        },
        "diagnosis-queue": {
            "task": "diagnosis.run_next",
            "schedule": 3.0,
            "options": {"expires": 15},
        },
        "diagnosis-reconcile": {
            "task": "diagnosis.expire_attempts",
            "schedule": 30.0,
            "options": {"expires": 30},
        },
        "technical-log-retention": {
            "task": "operations.cleanup_technical_logs",
            "schedule": 3600.0,
            "options": {"expires": 3600},
        },
        "temporary-cache-retention": {
            "task": "operations.cleanup_retention_cache",
            "schedule": 3600.0,
            "options": {"expires": 3600},
        },
    },
)


def _guarded_operation(label: str, phase: str, execute: Callable):
    started = perf_counter()
    try:
        with maintenance.writer(label) as operation:
            if operation is not None:
                result = execute()
                if result:
                    technical_logs.log_event(
                        "worker",
                        "operation",
                        phase=phase,
                        elapsed_ms=round((perf_counter() - started) * 1000),
                    )
    except Exception as error:
        technical_logs.log_event(
            "worker",
            "operation",
            phase=phase,
            error=error,
            elapsed_ms=round((perf_counter() - started) * 1000),
        )
        raise


@celery_app.task(name="knowledge.parse_next", ignore_result=True)
def parse_knowledge():
    _guarded_operation("knowledge:parse", "knowledge_parse", process_next)


@celery_app.task(name="knowledge.index_pending", ignore_result=True)
def index_knowledge():
    _guarded_operation("knowledge:index", "knowledge_index", run_pending)


@celery_app.task(
    name="diagnosis.run_next", ignore_result=True, acks_late=True, reject_on_worker_lost=True
)
def run_diagnosis():
    run_next()


@celery_app.task(name="diagnosis.expire_attempts", ignore_result=True)
def reconcile_attempts():
    _guarded_operation("diagnosis:reconcile", "diagnosis_reconcile", expire_attempts)


@celery_app.task(name="operations.cleanup_technical_logs", ignore_result=True)
def cleanup_technical_logs():
    technical_logs.cleanup()


@celery_app.task(name="operations.cleanup_retention_cache", ignore_result=True)
def cleanup_retention_cache():
    from app.modules.operations import retention_cache

    _guarded_operation("operations:cache-retention", "cache_retention", retention_cache.cleanup)


@setup_logging.connect
def configure_worker_logging(**kwargs):
    technical_logs.configure_logging("worker")


@worker_init.connect
def require_current_schema(sender, **kwargs):
    if sender.app is not celery_app:
        return
    status = schema_status()
    if not status.ready:
        technical_logs.log_event(
            "worker", "service_status", phase="startup", error="schema_unavailable"
        )
        if not os.environ.get("CXO_TECH_LOG_PATH"):
            print(
                f"Database schema {status.current} requires revision {status.target}. "
                f"Run {MAINTENANCE}.",
                file=sys.stderr,
            )
        raise SystemExit(78)
    cleanup_technical_logs()
    # The prefork pool must open its own connections.
    get_engine().dispose()
