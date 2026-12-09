import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from psycopg import sql
from test_diagnosis_lifecycle import _submit
from test_resources import API, confirm_requirement, publish, upload
from test_resources import workbench as resource_fixture

from app.database import session_scope
from app.modules.diagnosis import progress
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.operations import backup, recovery, recovery_state
from app.modules.operations.backup_archive import BackupError

workbench = resource_fixture


def test_restored_file_validation_detects_missing_and_same_size_corruption(tmp_path):
    digest = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    path = Path("blobs") / digest
    manifest = {"files": [{"path": path.as_posix(), "sha256": digest, "size": 3}]}
    (tmp_path / "blobs").mkdir()
    with pytest.raises(BackupError, match=digest):
        recovery.validate_files(tmp_path, manifest)
    (tmp_path / path).write_bytes(b"abd")
    with pytest.raises(BackupError, match=digest):
        recovery.validate_files(tmp_path, manifest)
    (tmp_path / path).write_bytes(b"abc")
    recovery.validate_files(tmp_path, manifest)


def test_model_inventory_reports_match_missing_and_checksum_failure(tmp_path):
    digest = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    manifest = {
        "models": [
            {
                "path": "model.bin",
                "sha256": digest,
                "model": "fixture",
                "revision": "locked",
                "feature": "embedding",
            },
        ]
    }
    weights = tmp_path / "model.bin"
    for body, expected in [(None, "missing"), (b"abc", "matched"), (b"abd", "checksum_mismatch")]:
        if body is not None:
            weights.write_bytes(body)
        entries = recovery._models(manifest, tmp_path)
        assert next(item for item in entries if item["model"] == "fixture")["status"] == expected


def test_independent_restore_cutover_and_rollback(workbench, monkeypatch, tmp_path):
    if not os.getenv("CXO_TEST_MAINT_TOOLS"):
        pytest.skip("Test uses matching real pg_dump, pg_restore and age-stream")
    actors, ids, data = workbench
    owner = actors["owner"]
    doc = upload(owner, payload=b"three-byte replacement cannot fool SHA-256")
    requirement = confirm_requirement(owner, [doc["id"]])
    publish(ids, requirement, [(UUID(doc["id"]), None)])
    states = {
        _submit(owner, title="正在诊断"): ("running", None),
        _submit(owner, title="等待补充"): ("awaiting_clarification", "waiting_for_input"),
        _submit(owner, title="费用超限"): ("paused", "monthly_budget"),
    }
    with session_scope() as session:
        for task_id, (state, reason) in states.items():
            progress.append(
                session,
                session.get(DiagnosisTask, task_id),
                progress.Status(state=state, reason=reason),
            )
    fixture = tmp_path.parent / f"recovery-{uuid4().hex}"
    archives = fixture / "backups"
    archives.mkdir(parents=True)
    destination = fixture / "independent"
    destination.mkdir()
    monkeypatch.setenv("CXO_MODEL_CACHE", str(fixture / "missing-models"))
    db = f"m09_b2_{uuid4().hex[:12]}"
    passphrase = "isolated-fixture-only"
    original_database = recovery.db_options()["dbname"]
    archive = backup.create_backup(data, archives, passphrase, "fixture", 4)
    done = False
    try:
        info = recovery.restore(
            data,
            archives,
            archive.name,
            passphrase,
            db,
            destination,
            db_free=shutil.disk_usage(destination).free,
        )
        assert info["readable_reports"] == 1 and info["readable_citations"] == 1
        assert all(row["status"] == "missing" for row in info["models"])
        assert owner.get(f"{API}/auth/me").status_code == 200
        with recovery.connect(db) as restored:
            assert restored.execute("SELECT count(*) FROM account WHERE active").fetchone() == (0,)
            assert restored.execute("SELECT count(*) FROM auth_session").fetchone() == (0,)
            row = recovery_state.status(restored)
            assert row[3:] == (None, None, None)
            for identifier, (state, reason) in states.items():
                actual = restored.execute(
                    "SELECT state, progress->>'reason' FROM diagnosis_task WHERE id = %s",
                    (identifier,),
                ).fetchone()
                assert actual == (
                    ("manual_confirmation", "restored_snapshot")
                    if state == "running"
                    else (state, reason)
                )
        blob = next(
            path
            for path in (destination / "blobs").iterdir()
            if path.read_bytes().startswith(b"three-byte")
        )
        correct = blob.read_bytes()
        blob.write_bytes(b"!" * len(correct))
        with pytest.raises(BackupError, match=blob.name):
            recovery.activate(original_database, db, destination)
        assert owner.get(f"{API}/auth/me").status_code == 200
        blob.write_bytes(correct)
        recovery.activate(original_database, db, destination)
        done = True
        assert owner.get(f"{API}/auth/me").status_code == 503
        with recovery.connect(db) as promoted:
            assert recovery_state.status(promoted)[3] is not None
            # Reproduce interruption after fencing the successor but before reopening the source.
            recovery._retire(promoted, original_database)
        recovery.reverse_cutover(original_database, db)
        recovery.reverse_cutover(original_database, db)
        done = False
        assert owner.get(f"{API}/auth/me").status_code == 200
    finally:
        if done:
            recovery.reverse_cutover(original_database, db)
        with recovery.connect(autocommit=True) as source:
            source.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db)))
