"""Local entry point for `cxo-maint`."""

import argparse
import getpass
import json
import math
import os
import sys
import warnings
from pathlib import Path

from psycopg import Error as DatabaseError
from psycopg.conninfo import conninfo_to_dict

from app.database import _conninfo
from app.modules.operations import backup, maintenance, recovery, recovery_state


def _passphrase(*, confirm=False, prompt="Backup passphrase: "):
    if not sys.stdin.isatty():
        raise backup.BackupError("An interactive terminal is required to enter the passphrase")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        value = getpass.getpass(prompt)
        if not 0 < len(value.encode("utf-8")) <= 4096:
            raise backup.BackupError("Enter a non-empty passphrase of up to 4096 UTF-8 bytes")
        if confirm and value != getpass.getpass("Confirm backup passphrase: "):
            raise backup.BackupError("Passphrases do not match")
    return value


def _catalog(rows):
    if not rows:
        print("No backups.")
    for row in rows:
        mark = f"archive verified {row['verified_at']}" if row["verified_at"] else "unverified"
        print(f"{row['name']}\t{row['created_at']}\t{row['size']} bytes\t{mark}")


def _seconds(raw):
    try:
        seconds = float(raw)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a finite non-negative number") from error
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("expected a finite non-negative number")
    return seconds


def _object_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise backup.BackupError(f"Repeated key in reconciliation evidence: {key}")
        result[key] = value
    return result


def _recovery_command(args, live_data, archives):
    from uuid import UUID

    from app.modules.operations.recovery_access import review_access
    from app.modules.operations.recovery_billing import reconcile_billing

    command = args.command
    active = recovery.db_options()["dbname"]
    path = Path(os.environ.get("CXO_RESTORE_PATH", "/var/lib/cxo-diag/recovery"))
    if command == "restore":
        print(f"Source archive: {archives / args.name}\nCurrent database: {active}")
        print(f"Restore database: {args.database}\nIndependent directory: {path}")
        result = recovery.restore(
            live_data,
            archives,
            args.name,
            _passphrase(),
            args.database,
            path,
            db_free=int(os.environ["CXO_RESTORE_DB_FREE_BYTES"]),
        )
    elif command in {"validate-restore", "activate-restore"}:
        print(f"Current database: {active}\nRestore database: {args.database}\nFiles: {path}")
        if command == "activate-restore":
            recovery.activate(active, args.database, path)
            return
        with recovery.connect(args.database) as connection:
            if recovery.validate_candidate(connection, path) != active:
                raise backup.BackupError("The staged database belongs to another deployment")
        print("Independent database and all files verified.")
        return
    elif command == "reverse-cutover":
        print(f"Successor database: {args.database}\nPrevious database: {active}")
        recovery.reverse_cutover(active, args.database, allow_compensation=args.compensate)
        return
    elif command == "models":
        with maintenance.require_writer("local:recovery-models"):
            print(recovery.format_model_status(active))
        return
    else:
        with recovery.connect() as target:
            state = recovery_state.status(target)
            if not state or not state[3]:
                raise backup.BackupError("Activate the validated recovery database first")
            source_name = state[0]
        print(f"Trusted current evidence database: {source_name}\nRecovered database: {active}")
        if command == "review-access":
            accounts = [UUID(value) for value in args.account]
            print("Confirm only these account IDs: " + ", ".join(args.account), flush=True)
            secret = _passphrase(prompt="Current reviewer password: ")
        else:
            with args.evidence.open(encoding="utf-8") as stream:
                evidence = json.load(stream, object_pairs_hook=_object_without_duplicates)
            if not sys.stdin.isatty() or input("Type RECONCILE to confirm: ") != "RECONCILE":
                raise backup.BackupError("Reconciliation canceled")
        with maintenance.require_writer(f"local:{command}"):
            with recovery.connect() as target, recovery.connect(source_name) as source:
                if command == "review-access":
                    result = review_access(
                        target,
                        source,
                        args.reviewer,
                        secret,
                        accounts,
                        reason=args.reason,
                    )
                else:
                    result = reconcile_billing(target, source, evidence)
    print(json.dumps(result, ensure_ascii=False, default=str))


def main(argv=None):
    parser = argparse.ArgumentParser(description="CXO local maintenance and encrypted backups")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("backup", help="Drain writers and create an encrypted backup")
    create.add_argument("--hint", required=True, help="A reminder label, never the passphrase")
    create.add_argument(
        "--wait-seconds",
        type=_seconds,
        default=os.environ.get("CXO_MAINT_WAIT_SECONDS", str(backup.DEFAULT_WAIT_SECONDS)),
    )
    verify = commands.add_parser("verify", help="Decrypt and check every archive member")
    verify.add_argument("name")
    commands.add_parser("status", help="Show current maintenance and archive status")
    commands.add_parser("list", help="List encrypted backups and verification status")
    clean = commands.add_parser("clean", help="Preview and explicitly confirm deletion")
    clean.add_argument("names", nargs="+")
    restore = commands.add_parser("restore", help="Restore into a new database and empty directory")
    restore.add_argument("name")
    restore.add_argument("database")
    validate = commands.add_parser(
        "validate-restore", help="Verify staged recovery before switching"
    )
    validate.add_argument("database")
    activate = commands.add_parser("activate-restore", help="Mark a verified recovery for cutover")
    activate.add_argument("database")
    reverse = commands.add_parser("reverse-cutover", help="Return to the previous database")
    reverse.add_argument("database", help="Current successor database")
    reverse.add_argument("--compensate", action="store_true")
    review = commands.add_parser("review-access", help="Review selected recovered accounts")
    review.add_argument("--reviewer", required=True)
    review.add_argument("--account", action="append", required=True)
    review.add_argument("--reason", required=True)
    reconcile = commands.add_parser("reconcile", help="Verify billing and outstanding reservations")
    reconcile.add_argument("evidence", type=Path)
    commands.add_parser("models", help="Recheck offline model weight checksums")
    commands.add_parser("prune-logs", help="Apply the configured technical log retention")
    args = parser.parse_args(argv)

    try:
        if args.command == "prune-logs":
            from app.modules.operations.technical_logs import cleanup

            print(json.dumps(cleanup(), ensure_ascii=False))
            return 0
        data = Path(os.environ["CXO_DATA_PATH"])
        target = Path(os.environ.get("CXO_BACKUP_PATH", backup.DEFAULT_BACKUP_DIR))
        target = backup.backup_directory(data, target)
        if args.command in {
            "restore",
            "validate-restore",
            "activate-restore",
            "reverse-cutover",
            "review-access",
            "reconcile",
            "models",
        }:
            _recovery_command(args, data, target)
        elif args.command == "backup":
            if not 0 < len(args.hint.strip()) <= 120 or not args.hint.isprintable():
                raise backup.BackupError("Enter a printable passphrase hint of 1–120 characters")
            backup.preflight(data, target)
            database = conninfo_to_dict(_conninfo()).get("dbname", "default")
            print(f"Database: {database}\nData: {data}\nBackup destination: {target}")
            print("The passphrase prompt confirms the source and destination above.")
            passphrase = _passphrase(confirm=True)
            if passphrase == args.hint.strip():
                raise backup.BackupError("The hint must differ from the passphrase")
            result = backup.create_backup(
                data, target, passphrase, args.hint.strip(), args.wait_seconds
            )
            print(f"Encrypted archive created: {result.name}")
            _catalog([backup.describe_backup(result)])
        elif args.command == "verify":
            print(f"Verify archive: {target / args.name}")
            backup.verify_backup(target, args.name, _passphrase())
            print("Archive and all file checksums verified.")
        elif args.command == "clean":
            print(f"Cleanup directory: {target}")
            count = backup.clean_backups(
                target,
                args.names,
                _catalog,
                lambda: sys.stdin.isatty() and input("Type DELETE to confirm: ") == "DELETE",
            )
            print(f"Removed {count} backups." if count else "Cleanup canceled.")
        else:
            if args.command == "status":
                print(f"Maintenance: {maintenance.state()}")
                with recovery.connect() as connection:
                    state = recovery_state.status(connection)
                    if state:
                        print(f"Source database: {state[0]}")
                        print(f"Restored at: {state[2]}")
                        print(f"Access review: {state[4] or 'pending'}")
                        print(f"Billing reconciliation: {state[5] or 'pending'}")
                        if os.environ.get("CXO_EXTERNAL_CREDENTIAL_CONFIGURED") == "1":
                            print("External credential: configured separately")
                        else:
                            print("External credential: DEEPSEEK_API_KEY requires reconfiguration")
                        models = connection.execute(
                            "SELECT model_status FROM cxo_recovery.state WHERE id"
                        ).fetchone()[0]
                        print(json.dumps(models, ensure_ascii=False))
            print(f"Backup directory: {target}")
            _catalog(backup.list_backups(target))
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (DatabaseError, KeyError, OSError, ValueError, getpass.GetPassWarning) as error:
        print(f"Maintenance command failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("Maintenance command canceled.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
