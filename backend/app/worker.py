import os

from celery import Celery

celery_app = Celery("cxo_diag", broker=os.environ["CELERY_BROKER_URL"])
celery_app.conf.update(broker_connection_retry_on_startup=True)
