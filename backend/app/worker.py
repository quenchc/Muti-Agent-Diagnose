import os
import sys

from celery import Celery
from celery.signals import worker_init

from app.database import get_engine
from app.modules.operations.schema import schema_status

celery_app = Celery("cxo_diag", broker=os.environ["CELERY_BROKER_URL"])
celery_app.conf.update(broker_connection_retry_on_startup=True)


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
