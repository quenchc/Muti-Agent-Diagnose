import os
import sys

from celery import Celery
from celery.signals import worker_init

from app.database import get_engine
from app.modules.diagnosis.queue import expire_attempts, run_next
from app.modules.knowledge.index import run_pending
from app.modules.knowledge.queue import process_next
from app.modules.operations.schema import schema_status

celery_app = Celery("cxo_diag", broker=os.environ["CELERY_BROKER_URL"])
celery_app.conf.update(
    broker_connection_retry_on_startup=True,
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
    },
)


@celery_app.task(name="knowledge.parse_next", ignore_result=True)
def parse_knowledge():
    process_next()


@celery_app.task(name="knowledge.index_pending", ignore_result=True)
def index_knowledge():
    run_pending()


@celery_app.task(
    name="diagnosis.run_next", ignore_result=True, acks_late=True, reject_on_worker_lost=True
)
def run_diagnosis():
    run_next()


@celery_app.task(name="diagnosis.expire_attempts", ignore_result=True)
def reconcile_attempts():
    expire_attempts()


@worker_init.connect
def require_current_schema(sender, **kwargs):
    if sender.app is not celery_app:
        return
    status = schema_status()
    if not status.ready:
        print(f"Worker paused before starting the consumer: {status.details()}", file=sys.stderr)
        raise SystemExit(78)
    # The prefork pool must open its own connections.
    get_engine().dispose()
