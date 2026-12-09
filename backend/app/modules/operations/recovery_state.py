from psycopg import Connection
from sqlalchemy import text

from app.database import database_connection


def status(connection: Connection):
    if not connection.execute("SELECT to_regclass('cxo_recovery.state')").fetchone()[0]:
        return None
    return connection.execute(
        """
        SELECT source_db, backup_at, restored_at, activated_at,
               access_reviewed_at, billing_reviewed_at
        FROM cxo_recovery.state WHERE id
        """
    ).fetchone()


def retired(connection):
    return bool(connection.execute("SELECT to_regclass('cxo_deployment.retired')").fetchone()[0])


def model_available(feature):
    try:
        with database_connection() as connection:
            if retired(connection):
                return False
            if not status(connection):
                return True
            return connection.execute(
                """
                SELECT count(*) > 0 AND bool_and(entry->>'status' = 'matched')
                FROM cxo_recovery.state,
                     jsonb_array_elements(model_status) AS entry
                WHERE id AND entry->>'feature' = %s
            """,
                (feature,),
            ).fetchone()[0]
    except KeyError:
        # Local model adapters can run without a configured business database.
        return True


def confirm_task(session, task):
    if session.scalar(text("SELECT to_regclass('cxo_recovery.task')")) is None:
        return False
    entry = session.execute(
        text("SELECT confirmed_at FROM cxo_recovery.task WHERE task_id = :task_id FOR UPDATE"),
        {"task_id": task.id},
    ).first()
    if entry is None or entry[0] is not None:
        return False

    from app.modules.diagnosis.reliability import authority, capture_inputs
    from app.modules.identity.errors import IdentityError

    billing_ready = session.scalar(
        text("SELECT billing_reviewed_at IS NOT NULL FROM cxo_recovery.state WHERE id")
    )
    if not billing_ready:
        raise IdentityError("restore_billing_pending", "请先完成恢复费用对账", 409)
    actor, version = authority(session, task)
    inputs = capture_inputs(session, actor, version, task)
    saved = task.execution_inputs
    if saved and {k: v for k, v in saved.items() if k != "model"} != {
        k: v for k, v in inputs.items() if k != "model"
    }:
        raise IdentityError("restore_inputs_changed", "恢复后的输入或依据已变化，请提交新诊断", 409)
    pending = session.scalar(
        text("""
        SELECT EXISTS (SELECT FROM model_call_ledger
                        WHERE scope = 'diagnosis' AND task_or_batch_id = :task_id
                          AND actual IS NULL)
    """),
        {"task_id": str(task.id)},
    )
    if pending:
        raise IdentityError("restore_receipt_pending", "任务仍有未结调用，需核对回执", 409)
    session.execute(
        text("""
        UPDATE cxo_recovery.task SET confirmed_at = clock_timestamp() WHERE task_id = :task_id
    """),
        {"task_id": task.id},
    )
    task.execution_lease = None
    return True
