"""Stage and validate an independent recovery database and content-addressed files."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb
from sqlalchemy import select

from app.database import _conninfo, _engine, session_scope
from app.modules.operations import backup
from app.modules.operations.backup_archive import BLOB_PATH, BackupError
from app.modules.operations.db import upgrade_database
from app.modules.operations.recovery_models import FEATURES, visual_models
from app.modules.operations.schema import database_version, migration_scripts
from app.modules.resources.storage import BlobUnavailable, LocalBlobStore, StoredBlob

DATABASE_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
IDENTITY_FILE = ".cxo-restore"


def db_options(name=None):
    params = conninfo_to_dict(_conninfo())
    if name is not None:
        if not DATABASE_NAME.fullmatch(name):
            raise BackupError(
                "Use a PostgreSQL database name with lowercase letters and underscores"
            )
        params["dbname"] = name
    return params


def connect(name=None, **kwargs):
    return psycopg.connect(make_conninfo(**db_options(name)), **kwargs)


def _empty_target(source_data, archives, destination):
    for other in (source_data, archives):
        backup.backup_directory(other, destination)
    destination = destination.resolve()
    if any(destination.iterdir()):
        raise BackupError("The independent recovery directory must be empty")
    return destination


def validate_files(path: Path, manifest):
    store = LocalBlobStore(path)
    for item in manifest["files"]:
        digest = item["sha256"]
        if not BLOB_PATH.fullmatch(item["path"]) or item["path"] != f"blobs/{digest}":
            raise BackupError("Invalid manifest path")
        try:
            # LocalBlobStore streams the entire hash, including same-sized replacements.
            for _ in store._verified_chunks(StoredBlob(digest, item["size"])):
                pass
        except (BlobUnavailable, OSError) as error:
            raise BackupError(f"Restored file missing or corrupt: {item['path']}") from error


def _validate_database(connection, manifest):
    restored = backup.file_inventory(connection)
    if restored != manifest["files"]:
        raise BackupError("Restored database file and version inventory differs from the manifest")
    bad_report = connection.execute(
        """
        SELECT v.id FROM report_version v JOIN report r ON r.id = v.report_id
        JOIN requirement_version q ON q.id = v.requirement_version_id
        WHERE r.requirement_id <> q.requirement_id LIMIT 1
        """
    ).fetchone()
    if bad_report:
        raise BackupError(f"Report belongs to a different requirement: {bad_report[0]}")
    vector = connection.execute(
        """
        SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'vector'),
               EXISTS (SELECT FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid
                       JOIN pg_class idx ON idx.oid = i.indexrelid
                       JOIN pg_am a ON a.oid = idx.relam
                       WHERE t.oid = to_regclass('knowledge_chunk') AND a.amname = 'hnsw'
                         AND i.indisvalid)
        """
    ).fetchone()
    if not vector[0] or not vector[1]:
        raise BackupError("Restored PostgreSQL vector extension or index is unavailable")


def _sample_reports(database):
    from app.modules.identity.errors import IdentityError
    from app.modules.knowledge.citations import DocumentCitations
    from app.modules.reports.builder import assemble_web_report
    from app.modules.resources import access
    from app.modules.resources.models import Report, ReportEvidence, ReportVersion, Requirement

    engine = _engine(make_conninfo(**db_options(database)))
    try:
        with session_scope(engine) as session:
            entries = session.execute(
                select(ReportVersion, Requirement.owner_id)
                .join(Report, Report.id == ReportVersion.report_id)
                .join(Requirement, Requirement.id == Report.requirement_id)
                .order_by(ReportVersion.created_at.desc(), ReportVersion.id)
                .limit(5)
            ).all()
            allowed = citations = 0
            for version, owner in entries:
                scope = access.scope_for(session, version)
                if access._base_read_allowed(session, owner, scope):
                    report = assemble_web_report(
                        session, owner, version.report_id, version.version_no
                    )
                    if report["id"] != version.id:
                        raise BackupError(
                            f"Report rendered against a different version: {version.id}"
                        )
                    for item in report["evidence"]:
                        if (
                            item.get("status") == "verified"
                            and item.get("region_id")
                            and item.get("start") is not None
                            and item.get("end") is not None
                        ):
                            if not item.get("version_id"):
                                raise BackupError(f"Citation has no document version: {version.id}")
                            location = DocumentCitations(
                                session,
                                owner,
                                UUID(str(item["version_id"])),
                            ).cite(item["region_id"], item["start"], item["end"])
                            if str(location["version_id"]) != str(item["version_id"]):
                                raise BackupError(f"Citation version mismatch: {version.id}")
                    allowed += 1
                denied = uuid4()
                try:
                    access.require_read(session, denied, scope)
                except IdentityError as error:
                    if error.status not in {403, 404}:
                        raise
                else:
                    raise BackupError(f"Unprivileged report access: {version.id}")
                for citation_id in session.scalars(
                    select(ReportEvidence.id).where(ReportEvidence.report_version_id == version.id)
                ):
                    try:
                        access.citation_source(session, owner, citation_id)
                    except IdentityError as error:
                        if error.status not in {403, 404}:
                            raise
                    else:
                        citations += 1
                    try:
                        access.citation_source(session, denied, citation_id)
                    except IdentityError as error:
                        if error.status not in {403, 404}:
                            raise
                    else:
                        raise BackupError(f"Unprivileged citation access: {citation_id}")
            return {
                "sampled_reports": len(entries),
                "readable_reports": allowed,
                "readable_citations": citations,
                "report_ids": [str(version.id) for version, _ in entries],
            }
    finally:
        engine.dispose()


def _models(manifest, model_root):
    result = []
    entries = {entry["path"]: entry for entry in visual_models()}
    entries.update({entry["path"]: entry for entry in manifest.get("models", [])})
    for entry in entries.values():
        relative = Path(entry["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise BackupError("Invalid model manifest path")
        source = model_root / relative
        if not source.is_file() and "/" in entry["model"] and entry.get("layout") != "cache":
            snapshot = "models--" + entry["model"].replace("/", "--")
            source = (
                model_root
                / "huggingface"
                / "hub"
                / snapshot
                / "snapshots"
                / entry["revision"]
                / relative.name
            )
        state = "missing"
        if source.is_file():
            with source.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            state = "matched" if actual == entry["sha256"] else "checksum_mismatch"
        result.append(
            {
                "model": entry["model"],
                "revision": entry["revision"],
                "path": entry["path"],
                "status": state,
                "feature": entry.get("feature", FEATURES.get(entry["model"])),
            }
        )
    return result


def _restore_dump(name, dump):
    params = db_options(name)
    password = params.pop("password", None)
    env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
    if password is not None:
        env["PGPASSWORD"] = password
    result = subprocess.run(
        [
            "pg_restore",
            "--exit-on-error",
            "--single-transaction",
            "--no-owner",
            "--no-privileges",
            "--no-password",
            "--dbname",
            make_conninfo(**params),
            str(dump),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode != 0:
        raise BackupError("pg_restore failed in the independent database")


def _prepare_database(
    connection,
    source,
    manifest,
    restore_id,
    report_samples,
    models,
    *,
    review_access_again=True,
    rollback_mode=False,
):
    from app.modules.operations.recovery_access import close_access
    from app.modules.operations.recovery_billing import initialize_billing

    # Only the newly created database is modified here. Recovered operational flags never reopen.
    if not rollback_mode:
        connection.execute("DROP SCHEMA IF EXISTS cxo_deployment CASCADE")
    connection.execute("DROP SCHEMA IF EXISTS cxo_recovery CASCADE")
    connection.execute("CREATE SCHEMA cxo_recovery")
    connection.execute("""
        CREATE TABLE cxo_recovery.state (
            id boolean PRIMARY KEY CHECK (id),
            source_db text NOT NULL,
            backup_at timestamptz NOT NULL,
            restored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            activated_at timestamptz,
            access_reviewed_at timestamptz,
            billing_reviewed_at timestamptz,
            restore_id uuid NOT NULL,
            manifest jsonb NOT NULL,
            samples jsonb NOT NULL,
            model_status jsonb NOT NULL,
            rollback_mode boolean NOT NULL DEFAULT false
        )
    """)
    connection.execute("""
        CREATE TABLE cxo_recovery.task (
            task_id uuid PRIMARY KEY,
            confirmed_at timestamptz
        )
    """)
    connection.execute(
        """
        INSERT INTO cxo_recovery.state
            (id, source_db, backup_at, restore_id, manifest, samples, model_status, rollback_mode)
        VALUES (true, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            source,
            manifest["created_at"],
            restore_id,
            Jsonb(manifest),
            Jsonb(report_samples),
            Jsonb(models),
            rollback_mode,
        ),
    )
    if review_access_again:
        close_access(connection)
    else:
        connection.execute(
            "UPDATE cxo_recovery.state SET access_reviewed_at = clock_timestamp() WHERE id"
        )
    initialize_billing(connection)
    connection.execute("""
        INSERT INTO cxo_recovery.task (task_id)
        SELECT id FROM diagnosis_task
        WHERE state IN ('queued', 'running', 'manual_confirmation', 'paused',
                        'awaiting_clarification', 'incomplete', 'cancelled')
    """)
    connection.execute("""
        WITH stopped AS (
            UPDATE diagnosis_task
            SET state = 'manual_confirmation', execution_lease = NULL,
                event_sequence = event_sequence + 1,
                progress = progress || '{"reason":"restored_snapshot"}'::jsonb
            WHERE state IN ('running', 'queued')
            RETURNING id, event_sequence
        )
        INSERT INTO diagnosis_event (task_id, sequence, payload)
        SELECT id, event_sequence,
               '{"kind":"status","state":"manual_confirmation","reason":"restored_snapshot"}'
        FROM stopped
    """)


def restore(source_data, archivedir, name, passphrase, database, destination, *, db_free):
    source = db_options()["dbname"]
    db_options(database)
    if source == database or database in {"postgres", "template0", "template1"}:
        raise BackupError("Choose a new independent database name")
    destination = _empty_target(source_data, archivedir, destination)
    archive = backup._backup_file(archivedir, name)
    backup.check_space(destination, archive.stat().st_size)
    if db_free < (archive.stat().st_size * 3 + 1) // 2:
        raise BackupError("Insufficient PostgreSQL disk space for restore")
    manifest = backup.verify_backup(archivedir, name, passphrase)
    backup.check_space(
        destination, manifest["database"]["size"] + sum(i["size"] for i in manifest["files"])
    )
    scripts = migration_scripts()
    revisions = [
        item.revision for item in scripts.iterate_revisions("heads", "0023_report_pdf_cache")
    ]
    if manifest["revision"] not in {*revisions, "0023_report_pdf_cache"}:
        raise BackupError("The archive schema revision is outside the supported recovery range")
    with connect("postgres", autocommit=True) as source_conn:
        source_bytes = source_conn.execute(
            "SELECT pg_database_size(oid) FROM pg_database WHERE datname = %s", (source,)
        ).fetchone()
        database_bytes = max(
            manifest.get("database_bytes", 0),
            source_bytes[0] if source_bytes else 0,
            manifest["database"]["size"],
        )
        if db_free < (database_bytes * 3 + 1) // 2:
            raise BackupError("Insufficient PostgreSQL disk space for restore")
        with tempfile.TemporaryDirectory(dir=destination, prefix=".staging-") as work:
            work = Path(work)
            dump = work / "database.dump"
            blobs = work / "blobs"
            blobs.mkdir(mode=0o700)
            with dump.open("xb") as stream:
                second = backup.verify_backup(
                    archivedir,
                    name,
                    passphrase,
                    database_target=stream,
                    blob_target=lambda digest: (blobs / digest).open("xb"),
                )
            if second != manifest:
                raise BackupError("Archive changed between preflight and extraction")
            validate_files(work, manifest)
            model_root = Path(os.environ.get("CXO_MODEL_CACHE", "/var/lib/cxo-models"))
            models = _models(manifest, model_root)
            with source_conn.cursor() as cursor:
                cursor.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                        sql.Identifier(database)
                    )
                )
            published = False
            try:
                _restore_dump(database, dump)
                engine = _engine(make_conninfo(**db_options(database)))
                try:
                    with engine.connect() as database_conn:
                        current = database_version(database_conn, scripts)
                        if current.current != manifest["revision"]:
                            raise BackupError("Restored schema revision differs from the manifest")
                    if not current.ready:
                        from app.modules.operations.schema import migration_config

                        upgrade_database(engine, migration_config())
                finally:
                    engine.dispose()
                samples = _sample_reports(database)
                restore_id = uuid4()
                with connect(database) as recovered:
                    _validate_database(recovered, manifest)
                    samples["fingerprint"] = _sample_fingerprint(recovered, samples["report_ids"])
                    _prepare_database(recovered, source, manifest, restore_id, samples, models)
                if any(p != work for p in destination.iterdir()):
                    raise BackupError("Restore destination changed during staging")
                (work / IDENTITY_FILE).write_text(str(restore_id), encoding="ascii")
                blobs.rename(destination / "blobs")
                try:
                    (work / IDENTITY_FILE).rename(destination / IDENTITY_FILE)
                except OSError:
                    (destination / "blobs").rename(blobs)
                    raise
                published = True
            finally:
                if not published:
                    with suppress(psycopg.Error):
                        source_conn.execute(
                            sql.SQL("DROP DATABASE {}").format(sql.Identifier(database))
                        )
            return {"database": database, **samples, "models": models}


def validate_candidate(connection, path):
    row = connection.execute(
        """SELECT restore_id, source_db, manifest, samples
           FROM cxo_recovery.state WHERE id FOR UPDATE"""
    ).fetchone()
    if not row:
        raise BackupError("The target database has no staged restore")
    restore_id, source, manifest, samples = row
    marker = path / IDENTITY_FILE
    if not marker.is_file() or marker.is_symlink() or marker.read_text("ascii") != str(restore_id):
        raise BackupError(
            "The recovered database and file directory do not belong to the same restore"
        )
    validate_files(path, manifest)
    _validate_database(connection, manifest)
    if samples.get("report_ids") and _sample_fingerprint(
        connection, samples["report_ids"]
    ) != samples.get("fingerprint"):
        raise BackupError("The sampled reports or their bound evidence changed after staging")
    return source


def _sample_fingerprint(connection, ids):
    hashes = connection.execute(
        """
        SELECT to_jsonb(v) || jsonb_build_object(
            'refs', COALESCE((SELECT jsonb_agg(to_jsonb(e) ORDER BY e.id)
                             FROM report_evidence e WHERE e.report_version_id = v.id), '[]')
        )
        FROM report_version v WHERE id = ANY(%s::uuid[]) ORDER BY id
    """,
        (ids,),
    ).fetchall()
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def activate(source, destination, path):
    if db_options()["dbname"] != source or source == destination:
        raise BackupError("The active source database changed")
    from app.modules.operations.maintenance import maintenance_session

    with connect("postgres") as admin:
        exists = admin.execute(
            "SELECT EXISTS (SELECT FROM pg_database WHERE datname = %s)", (source,)
        ).fetchone()[0]
    if not exists:
        with connect(destination) as prepared:
            _mark_activated(prepared, path, source)
        return

    with maintenance_session() as window:
        window.wait(backup.DEFAULT_WAIT_SECONDS)
        with connect(destination) as prepared:
            _mark_activated(prepared, path, source)
        try:
            with window.connection.transaction():
                _retire(window.connection, destination)
        except BaseException:
            with connect(destination) as prepared:
                prepared.execute("UPDATE cxo_recovery.state SET activated_at = NULL WHERE id")
            raise


def _mark_activated(connection, path, source):
    if validate_candidate(connection, path) != source:
        raise BackupError("The staged database belongs to another deployment")
    if not connection.execute("""
        UPDATE cxo_recovery.state SET activated_at = clock_timestamp()
        WHERE id AND activated_at IS NULL RETURNING id
    """).fetchone():
        raise BackupError("The staged database has already been activated")


def _retire(connection, successor):
    connection.execute("SELECT pg_advisory_xact_lock(731148, 102)")
    connection.execute("CREATE SCHEMA IF NOT EXISTS cxo_deployment")
    connection.execute("""
        CREATE TABLE cxo_deployment.retired (
            successor text NOT NULL,
            retired_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    connection.execute("INSERT INTO cxo_deployment.retired (successor) VALUES (%s)", (successor,))


def _retirement(connection, successor, *, finish_pending=False):
    connection.execute("SELECT pg_advisory_xact_lock(731148, 102)")
    retired = connection.execute(
        "SELECT successor, retired_at FROM cxo_deployment.retired"
    ).fetchone()
    if not retired or retired[0] != successor:
        raise BackupError("The rollback database does not match this cutover")
    if not finish_pending and (datetime.now(UTC) - retired[1]).total_seconds() > 86400:
        raise BackupError("The 24-hour rollback window has expired")
    return retired[1]


def reverse_cutover(previous, successor, *, allow_compensation=False):
    from app.modules.operations.maintenance import maintenance_session
    from app.modules.operations.recovery_state import retired

    if previous == successor or db_options()["dbname"] != previous:
        raise BackupError("The previous and successor database must differ")
    if allow_compensation:
        with connect(previous) as old:
            if not retired(old):
                return
    with maintenance_session(lambda: connect(successor), allow_retired=True) as window:
        window.wait(backup.DEFAULT_WAIT_SECONDS)
        current = window.connection
        already_retired = retired(current)
        if already_retired and current.execute(
            "SELECT successor FROM cxo_deployment.retired"
        ).fetchone() != (previous,):
            raise BackupError("The successor was retired to a different database")
        with connect(previous) as old:
            if not retired(old):
                if already_retired or allow_compensation:
                    return
                raise BackupError("No matching retired source for rollback")
            at = _retirement(old, successor, finish_pending=already_retired)
            if not already_retired:
                _prepare_rollback(old, current, previous, successor, at, allow_compensation)
        if not already_retired:
            with current.transaction():
                _retire(current, previous)
        with connect(previous) as old:
            _retirement(old, successor, finish_pending=True)
            old.execute("DROP TABLE cxo_deployment.retired")


def _prepare_rollback(old, current, previous, successor, at, allow_compensation):
    row = current.execute("""
        SELECT source_db, access_reviewed_at, billing_reviewed_at
        FROM cxo_recovery.state WHERE id
    """).fetchone()
    if row is None or row[0] != previous:
        raise BackupError("The successor database does not match the retired source")
    if not (row[1] or row[2]):
        return
    if allow_compensation:
        raise BackupError("Use explicit rollback after access or billing has reopened")
    if (
        old.execute("SELECT to_regclass('cxo_recovery.state')").fetchone()[0]
        and old.execute(
            """SELECT EXISTS (SELECT FROM cxo_recovery.state AS state
           WHERE source_db = %s AND to_jsonb(state)->>'rollback_mode' = 'true')""",
            (successor,),
        ).fetchone()[0]
    ):
        return
    # Keep the old database retired until it has fresh review holds and the successor is fenced.
    manifest = backup._manifest(old, at, None, backup._model_metadata())
    root = Path(os.environ.get("CXO_MODEL_CACHE", "/var/lib/cxo-models"))
    _prepare_database(
        old,
        successor,
        manifest,
        uuid4(),
        {},
        _models(manifest, root),
        review_access_again=bool(row[1]),
        rollback_mode=True,
    )
    old.execute("UPDATE cxo_recovery.state SET activated_at = clock_timestamp() WHERE id")


def format_model_status(database):
    with connect(database) as connection:
        manifest = connection.execute(
            "SELECT manifest FROM cxo_recovery.state WHERE id"
        ).fetchone()[0]
        root = Path(os.environ.get("CXO_MODEL_CACHE", "/var/lib/cxo-models"))
        result = _models(manifest, root)
        connection.execute(
            "UPDATE cxo_recovery.state SET model_status = %s WHERE id", (Jsonb(result),)
        )
    return json.dumps(result, ensure_ascii=False)
