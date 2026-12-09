import argparse
import json
import logging
import sys

import psycopg
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.database import get_engine
from app.modules.operations import maintenance
from app.modules.operations.schema import (
    LOCK_KEY,
    LOCK_MIGRATION,
    SchemaStatus,
    database_version,
    migration_config,
    schema_status,
)


def upgrade_database(engine: Engine, config: Config) -> SchemaStatus:
    scripts = ScriptDirectory.from_config(config)
    with engine.begin() as connection:
        connection.exec_driver_sql("SET LOCAL lock_timeout TO '5s'")
        acquired = connection.exec_driver_sql(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", (LOCK_KEY, LOCK_MIGRATION)
        ).scalar_one()
        if not acquired:
            raise RuntimeError("Another database operation holds the migration lock; retry status")
        before = database_version(connection, scripts)
        if before.ready:
            return before
        if before.state != "upgrade_required":
            raise RuntimeError(f"{before.current}: {before.state}; target is {before.target}")
        config.attributes["connection"] = connection
        try:
            command.upgrade(config, "head")
        finally:
            config.attributes.pop("connection")
        after = database_version(connection, scripts)
        if not after.ready:
            raise RuntimeError(f"Database verification failed: {after.state}, {after.current}")
    return after


def main() -> int:
    parser = argparse.ArgumentParser(description="Local PostgreSQL schema maintenance")
    parser.add_argument("operation", choices=("status", "upgrade"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.operation == "status":
            status = schema_status()
        else:
            with maintenance.writer("local:schema-upgrade") as lease:
                if lease is None:
                    raise maintenance.MaintenanceError("Backup maintenance is active")
                status = upgrade_database(get_engine(), migration_config())
    except (DBAPIError, psycopg.Error) as error:
        cause = error.orig if isinstance(error, DBAPIError) else error
        diagnostic = getattr(cause, "diag", None)
        sqlstate = getattr(diagnostic, "sqlstate", None)
        reason = getattr(diagnostic, "message_primary", None)
        if reason is None:
            reason = (
                "database connection failed"
                if isinstance(cause, psycopg.OperationalError)
                else str(cause)
            )
        print(
            f"Database {args.operation} failed ({sqlstate or type(cause).__name__}): {reason}",
            file=sys.stderr,
        )
        return 1
    except (RuntimeError, CommandError, KeyError, SQLAlchemyError) as error:
        print(f"Database {args.operation} failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(status.details()))
    return 0 if status.ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
