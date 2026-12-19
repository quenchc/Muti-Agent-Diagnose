import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event, Timer
from time import monotonic
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from test_diagnosis_lifecycle import _submit
from test_resources import API, upload
from test_resources import workbench as resource_fixture

from app.database import session_scope
from app.modules.assets import batch_maintenance
from app.modules.diagnosis import execution, progress, queue
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.operations import backup, maintenance
from app.modules.operations.backup import BackupError, backup_directory, check_space
from app.modules.operations.backup_archive import read_archive, write_archive
from app.modules.resources.storage import LocalBlobStore

workbench = resource_fixture


def test_space_timeout_is_local_to_size_check(workbench, monkeypatch, tmp_path):
    def estimate(conn):
        assert conn.execute("SHOW statement_timeout").fetchone()[0] == "15s"
        return 1

    monkeypatch.setattr(backup, "_estimate", estimate)
    with maintenance.maintenance_session() as window:
        conn = window.connection
        before = conn.execute("SHOW statement_timeout").fetchone()
        backup._check_database_space(conn, tmp_path)
        assert conn.execute("SHOW statement_timeout").fetchone() == before


def test_migration_free_maintenance_status_and_drain(workbench, monkeypatch, capsys):
    actors, _, _ = workbench
    owner = actors["owner"]
    entered = Event()
    finish = Event()

    def active_work():
        with maintenance.writer("diagnosis:fixture") as lease:
            assert lease
            entered.set()
            assert finish.wait(5)

    with ThreadPoolExecutor() as pool:
        running = pool.submit(active_work)
        assert entered.wait(3)
        try:
            with maintenance.maintenance_session() as window:
                assert owner.get(f"{API}/maintenance/status").json() == {"state": "draining"}
                assert owner.get(f"{API}/documents").status_code == 200
                blocked = owner.post(f"{API}/documents")
                assert blocked.status_code == 503
                assert blocked.json()["code"] == "maintenance_active"
                monkeypatch.setattr(
                    sys,
                    "argv",
                    ["cxo", "current", "--project", "rd1", "--clear", "--reason", "test"],
                )
                with pytest.raises(SystemExit) as exit_info:
                    batch_maintenance.main()
                assert exit_info.value.code == 1
                assert "Backup maintenance is active" in capsys.readouterr().err
                with maintenance.writer("knowledge") as lease:
                    assert lease is None
                with pytest.raises(maintenance.MaintenanceError, match="diagnosis:fixture"):
                    window.wait(0.05)
                finish.set()
                running.result(timeout=5)
                window.wait(1)
                assert owner.get(f"{API}/maintenance/status").json() == {"state": "backup"}
        finally:
            finish.set()
    assert owner.get(f"{API}/maintenance/status").json() == {"state": "normal"}
    upload(owner)


def test_directory_and_space_checks_keep_existing_backups(tmp_path, monkeypatch):
    data = tmp_path / "data"
    backups = tmp_path / "backups"
    data.mkdir()
    backups.mkdir()
    for target in (data, data / "nested", tmp_path):
        with pytest.raises(BackupError, match="separate"):
            backup_directory(data, target)
    assert backup_directory(data, backups) == backups
    existing = backups / "existing.age"
    existing.write_bytes(b"keep me")
    with pytest.raises(BackupError, match="must exist"):
        backup_directory(data, existing)
    malformed = backups / "cxo-20261208T010203123456Z-0123456789ab.tar.age"
    malformed.mkdir()
    assert backup.list_backups(backups) == []
    with pytest.raises(BackupError, match="missing or unsafe"):
        backup.clean_backups(backups, [malformed.name], lambda _: None, lambda: True)
    monkeypatch.setattr("app.modules.operations.backup.shutil.disk_usage", lambda _: (100, 0, 100))
    check_space(backups, 66)
    with pytest.raises(BackupError, match="space"):
        check_space(backups, 67)
    assert existing.read_bytes() == b"keep me"


def test_streaming_archive_manifest_and_full_content_validation(tmp_path):
    store = LocalBlobStore(tmp_path)
    blob = store.put(BytesIO(b"original"), max_bytes=8)
    manifest = {
        "revision": "fixture",
        "files": [
            {
                "path": f"blobs/{blob.digest}",
                "size": blob.byte_size,
                "sha256": blob.digest,
                "versions": [{"type": "document", "id": "document-version"}],
            }
        ],
    }
    archive = BytesIO()
    expected_dump = b"PGDMP" + b"database" * 120
    write_archive(archive, BytesIO(expected_dump), store, manifest)
    restored = BytesIO()
    assert (
        read_archive(BytesIO(archive.getvalue()), database_target=restored)["files"]
        == (manifest["files"])
    )
    assert restored.getvalue() == expected_dump
    damaged = archive.getvalue().replace(b"original", b"modified", 1)
    with pytest.raises(BackupError, match=blob.digest):
        read_archive(BytesIO(damaged))


def test_diagnosis_yields_between_committed_rounds_without_replaying_tools(
    workbench,
    monkeypatch,
):
    actors, _, _ = workbench
    owner = actors["owner"]
    task_id = _submit(owner, title="展示字段甲")
    paused = _submit(owner, title="已超限")
    waiting = _submit(owner, title="等待补充")
    with session_scope() as session:
        states = {
            paused: progress.Status(state="paused", reason="monthly_budget"),
            waiting: progress.Status(state="awaiting_clarification", reason="incomplete_evidence"),
        }
        for task, status in states.items():
            progress.append(session, session.get(DiagnosisTask, task), status)

    in_tool, release = Event(), Event()
    calls = Counter()

    def observe(session, actor, request, manifest, expert, call, **kwargs):
        targeted = bool(kwargs.get("target"))
        calls[(expert, targeted)] += 1
        if expert == "assets" and not targeted:
            in_tool.set()
            assert release.wait(10)
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(execution, "execute_tool", observe)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(queue.run_next)
        try:
            assert in_tool.wait(10)
            with maintenance.maintenance_session() as window:
                release_later = Timer(0.15, release.set)
                release_later.start()
                try:
                    started = monotonic()
                    window.wait(8)
                    elapsed = monotonic() - started
                    print(f"Maintenance drain to committed diagnosis round: {elapsed:.3f}s")
                finally:
                    release_later.cancel()
                assert worker.result(timeout=5)
                assert not queue.run_next()
                assert owner.get(f"{API}/diagnoses/{task_id}").json()["state"] == "running"
                assert all(not targeted for _, targeted in calls)
                initial = calls.copy()
        finally:
            release.set()
    assert queue.run_next()
    assert any(targeted for _, targeted in calls)
    assert {key: count for key, count in calls.items() if not key[1]} == initial
    with session_scope() as session:
        for task, status in states.items():
            row = session.get(DiagnosisTask, task)
            assert row.state == status.state and row.progress["reason"] == status.reason


def test_real_age_pg_dump_independent_restore_and_confirmation(workbench, monkeypatch, tmp_path):
    if not os.environ.get("CXO_TEST_MAINT_TOOLS"):
        pytest.skip(
            "Set CXO_TEST_MAINT_TOOLS and put matching pg_dump, pg_restore, age-stream on PATH"
        )
    assert all(shutil.which(tool) for tool in ("pg_dump", "pg_restore", "age-stream"))
    actors, _, data = workbench
    payload = b"cxo M09 backup fixture"
    original = upload(actors["owner"], payload=payload)
    target = tmp_path.parent / f"backup-{uuid4().hex}"
    target.mkdir()
    dump = target / "restore-check.dump"
    passphrase = "test-backup-passphrase"
    key = "test-external-key-placeholder"
    (data / ".env").write_text(f"DEEPSEEK_API_KEY={key}")
    monkeypatch.setenv("DEEPSEEK_API_KEY", key)
    monkeypatch.setenv("CXO_MODEL_CACHE", str(tmp_path / "missing-model-cache"))

    with maintenance.maintenance_session():
        with pytest.raises(maintenance.MaintenanceError, match="Another local"):
            backup.create_backup(data, target, passphrase, "fixture", 3)
    with maintenance.writer("diagnosis:blocked"):
        with pytest.raises(maintenance.MaintenanceError, match="diagnosis:blocked"):
            backup.create_backup(data, target, passphrase, "fixture", 0.02)
    assert maintenance.state() == "normal"
    assert not list(target.iterdir())

    collect_manifest = backup._manifest
    late_digest = hashlib.sha256(b"committed on a separate source connection").hexdigest()

    def add_after_snapshot(connection, started, hint, models):
        manifest = collect_manifest(connection, started, hint, models)
        with psycopg.connect(os.environ["CXO_DATABASE_URL"]) as late:
            late.execute("INSERT INTO file_blob (digest, byte_size) VALUES (%s, 1)", (late_digest,))
        return manifest

    with monkeypatch.context() as patch:
        patch.setattr(backup, "_manifest", add_after_snapshot)
        path = backup.create_backup(data, target, passphrase, "fixture", 3)
    assert path.read_bytes().startswith(b"age-encryption.org/v1\n")
    assert not backup.list_backups(target)[0]["verified_at"]
    with pytest.raises(BackupError, match="decryption failed"):
        backup.verify_backup(target, path.name, "incorrect")
    assert not backup.list_backups(target)[0]["verified_at"]
    with dump.open("wb") as restore_target:
        manifest = backup.verify_backup(
            target, path.name, passphrase, database_target=restore_target
        )
    assert backup.list_backups(target)[0]["verified_at"]
    assert manifest["passphrase_hint"] == "fixture"
    assert manifest["external_credentials"] == {"DEEPSEEK_API_KEY": "reconfiguration_required"}
    assert all(
        model["status"] == "missing" and len(model["sha256"]) == 64 for model in manifest["models"]
    )
    assert key not in str(manifest) and passphrase not in str(manifest)
    assert key.encode() not in dump.read_bytes()
    assert len(manifest["files"]) == 1
    assert manifest["files"][0]["versions"][0]["id"] == original["id"]
    filename = manifest["files"][0]["path"]
    restore_files = target / "restore-check-files"
    with subprocess.Popen(
        [shutil.which("age-stream"), "decrypt", str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as age:
        backup._send_passphrase(age.stdin, passphrase)
        age.stdin.close()
        with tarfile.open(fileobj=age.stdout, mode="r|") as tar:
            for item in tar:
                if item.name == filename:
                    restored_blob = restore_files / filename
                    restored_blob.parent.mkdir(parents=True)
                    with tar.extractfile(item) as source, restored_blob.open("wb") as destination:
                        shutil.copyfileobj(source, destination)
        age.stdout.read()
        assert age.wait() == 0
    assert restored_blob.read_bytes() == payload
    assert sorted(path.name for path in restore_files.iterdir()) == ["blobs"]

    params = conninfo_to_dict(os.environ["CXO_DATABASE_URL"])
    password = params.pop("password", None)
    destination = f"m09_restore_{uuid4().hex}"
    with psycopg.connect(os.environ["CXO_TEST_DATABASE_URL"], autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(destination)))
        try:
            connection = make_conninfo(**(params | {"dbname": destination}))
            subprocess.run(
                [
                    "pg_restore",
                    "--exit-on-error",
                    "--no-owner",
                    "--no-privileges",
                    "--dbname",
                    connection,
                    str(dump),
                ],
                env=os.environ | {"PGPASSWORD": password or ""},
                check=True,
            )
            with psycopg.connect(connection, password=password) as restored:
                row = restored.execute(
                    "SELECT id::text, blob_digest FROM document_version"
                ).fetchone()
                assert row == (original["id"], manifest["files"][0]["sha256"])
                assert (
                    restored.execute(
                        "SELECT digest FROM file_blob WHERE digest = %s", (late_digest,)
                    ).fetchone()
                    is None
                )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(destination)))
    seen = []
    assert backup.clean_backups(target, [path.name], seen.extend, lambda: False) == 0
    assert seen[0]["name"] == path.name and path.is_file()
    assert backup.clean_backups(target, [path.name], lambda _: None, lambda: True) == 1
    assert not path.exists()


def test_interrupted_dump_and_failed_encryption_leave_no_archive(workbench, monkeypatch, tmp_path):
    if not os.environ.get("CXO_TEST_MAINT_TOOLS"):
        pytest.skip("Set CXO_TEST_MAINT_TOOLS for real age failure path tests")
    _, _, data = workbench
    target = tmp_path.parent / f"backup-{uuid4().hex}"
    target.mkdir()
    monkeypatch.setenv("CXO_MODEL_CACHE", str(tmp_path / "missing-model-cache"))
    with monkeypatch.context() as patch:
        patch.setattr(
            backup,
            "_dump_arguments",
            lambda _snapshot: (
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.stdout.buffer.write(b'PGDMP'); sys.exit(1)",
                ],
                os.environ.copy(),
            ),
        )
        with pytest.raises(BackupError, match="pg_dump did not complete"):
            backup.create_backup(data, target, "test-passphrase", "fixture", 3)
    assert not list(target.iterdir())
    assert maintenance.state() == "normal"
    monkeypatch.setattr(backup, "_age_program", lambda: sys.executable)
    with pytest.raises(BackupError, match="age encryption"):
        backup.create_backup(data, target, "test-passphrase", "fixture", 3)
    assert not list(target.iterdir())
    assert maintenance.state() == "normal"
