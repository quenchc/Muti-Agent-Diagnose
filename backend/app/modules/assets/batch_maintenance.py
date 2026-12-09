"""Publish data manifests and configure their default or restricted access on the host."""

import argparse
from pathlib import Path
from uuid import UUID

from psycopg import Error as DatabaseError
from sqlalchemy.exc import SQLAlchemyError

from app.database import session_scope
from app.modules.assets.batch_store import (
    BatchPublication,
    project_codes,
    publish_batch,
    set_batch_access,
    set_current_batch,
)
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError
from app.modules.operations.maintenance import MaintenanceError, require_writer


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish")
    publish.add_argument("manifest", type=Path)
    current = commands.add_parser("current")
    current.add_argument("--project", action="append", required=True)
    choice = current.add_mutually_exclusive_group(required=True)
    choice.add_argument("--batch")
    choice.add_argument("--clear", action="store_true")
    access = commands.add_parser("access")
    access.add_argument("batch")
    access.add_argument("account_id", type=UUID)
    access.add_argument("action", choices=("grant", "revoke"))
    for command in (publish, current, access):
        command.add_argument("--reason", required=True)
    args = parser.parse_args()
    reason = args.reason.strip()
    if not 0 < len(reason) <= 1000:
        parser.error("a reason of 1 to 1,000 characters is required")
    try:
        with require_writer("local:data-batch"), session_scope() as session:
            if args.command == "publish":
                manifest = BatchPublication.model_validate_json(args.manifest.read_bytes())
                publish_batch(session, manifest)
                subject = manifest.batch_id
                after = {"kind": manifest.kind, "project_codes": manifest.project_codes}
            elif args.command == "current":
                scope = project_codes(args.project)
                set_current_batch(session, scope, args.batch)
                subject = ",".join(scope)
                after = {"batch_id": args.batch}
            else:
                enabled = args.action == "grant"
                set_batch_access(session, args.batch, args.account_id, enabled)
                subject = args.batch
                after = {"account_id": str(args.account_id), "readable": enabled}
            record(
                session,
                None,
                f"data_batch.{args.command}",
                "data_batch",
                subject,
                reason,
                after=after,
            )
    except DatabaseError:
        parser.exit(1, "Data batch: database connection failed\n")
    except (OSError, ValueError, SQLAlchemyError, IdentityError, MaintenanceError) as exc:
        parser.exit(1, f"Data batch: {exc}\n")
    print(subject)


if __name__ == "__main__":
    main()
