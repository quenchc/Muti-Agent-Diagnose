"""Database-wide maintenance admission and drain for application work."""

from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic, sleep

from psycopg import Connection

from app.database import database_connection
from app.modules.operations.recovery_state import retired

LOCK_NAMESPACE = 731149
SIGNAL = 1
WORK = 2

_LOCKS = """
    FROM pg_locks AS lock
    LEFT JOIN pg_stat_activity AS activity USING (pid)
    WHERE lock.locktype = 'advisory' AND lock.granted
      AND lock.database = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND lock.classid = %s AND lock.objsubid = 2
"""


class MaintenanceError(RuntimeError):
    pass


class MaintenancePause(Exception):
    """Yield a durable diagnosis at a committed round boundary."""


def _state(connection: Connection) -> str:
    if retired(connection):
        return "retired"
    rows = connection.execute(
        "SELECT lock.objid " + _LOCKS + " AND lock.mode = 'ExclusiveLock'",
        (LOCK_NAMESPACE,),
    ).fetchall()
    held = {row[0] for row in rows}
    if SIGNAL not in held:
        return "normal"
    return "backup" if WORK in held else "draining"


def state() -> str:
    with database_connection() as connection:
        return _state(connection)


@contextmanager
def writer(label: str) -> Iterator[Connection | None]:
    """Admit one unit through its final commit, or return without starting it."""
    with database_connection() as connection:
        connection.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
        acquired = connection.execute(
            "SELECT pg_try_advisory_xact_lock_shared(%s, %s)", (LOCK_NAMESPACE, WORK)
        ).fetchone()[0]
        if not acquired or _state(connection) != "normal":
            # Release a rejected shared lock before the caller continues in read-only mode.
            connection.rollback()
            yield None
            return
        label_work(connection, label)
        yield connection


def label_work(connection: Connection, label: str) -> None:
    connection.execute("SELECT set_config('application_name', %s, true)", (f"cxo:{label}",))


@contextmanager
def require_writer(label: str) -> Iterator[None]:
    with writer(label) as connection:
        if connection is None:
            raise MaintenanceError("Backup maintenance is active")
        yield


def diagnosis_checkpoint() -> None:
    if state() != "normal":
        raise MaintenancePause


class MaintenanceWindow:
    def __init__(self, connection: Connection):
        self.connection = connection

    def wait(self, seconds: float) -> None:
        start = monotonic()
        while True:
            if self.connection.execute(
                "SELECT pg_try_advisory_lock(%s, %s)", (LOCK_NAMESPACE, WORK)
            ).fetchone()[0]:
                return
            remaining = seconds - (monotonic() - start)
            if remaining <= 0:
                labels = self.connection.execute(
                    "SELECT COALESCE(activity.application_name, '') "
                    + _LOCKS
                    + " AND lock.objid = %s AND lock.mode = 'ShareLock' ORDER BY lock.pid",
                    (LOCK_NAMESPACE, WORK),
                ).fetchall()
                work = ", ".join(
                    label.removeprefix("cxo:") if label.startswith("cxo:") else "active writer"
                    for (label,) in labels
                )
                raise MaintenanceError(
                    f"Maintenance timed out after {seconds:g}s waiting for work to finish a "
                    f"safe unit: {work or 'active work at the deadline'}"
                )
            sleep(min(0.1, remaining))


@contextmanager
def maintenance_session(connect=None, *, allow_retired=False) -> Iterator[MaintenanceWindow]:
    # An unpooled connection owns both locks. Closing it also releases them after an interrupt.
    with (connect or database_connection)() as connection:
        connection.autocommit = True
        connection.execute("SET idle_session_timeout = 0")
        connection.execute("SET idle_in_transaction_session_timeout = 0")
        if not connection.execute(
            "SELECT pg_try_advisory_lock(%s, %s)", (LOCK_NAMESPACE, SIGNAL)
        ).fetchone()[0]:
            raise MaintenanceError("Another local maintenance operation is active")
        if not allow_retired and retired(connection):
            raise MaintenanceError("This database has been retired")
        yield MaintenanceWindow(connection)
