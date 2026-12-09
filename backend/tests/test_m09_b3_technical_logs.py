import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import StatementError


def _entries(path):
    with sqlite3.connect(path / "technical-logs.sqlite3") as conn:
        return [json.loads(row[0]) for row in conn.execute("SELECT fields FROM events ORDER BY id")]


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    directory = tmp_path / "technical"
    directory.mkdir()
    monkeypatch.setenv("CXO_TECH_LOG_PATH", str(directory))
    monkeypatch.delenv("CXO_TECH_LOG_RETENTION_DAYS", raising=False)
    return directory


def test_framework_and_http_errors_store_only_execution_metadata(log_dir):
    from app.modules.operations import technical_logs as logs

    prompt, reply, attachment = "private prompt", "full model reply", "attachment text"
    app = FastAPI()

    @app.get("/fail/{record_id}")
    async def fail(record_id: str):
        raise StatementError(reply, f"SELECT '{record_id}'", {"payload": prompt}, ValueError(reply))

    @app.post("/validate")
    async def validate(amount: int):
        return amount

    logs.install_http_logging(app, "api")

    async def requests():
        transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (
                await client.get(f"/fail/{attachment}", params={"q": prompt})
            ).status_code == 500
            assert (
                await client.post("/validate", params={"amount": attachment})
            ).status_code == 422

    asyncio.run(requests())

    sql = logging.getLogger("sqlalchemy.engine.Engine")
    handler = logs.TechnicalLogHandler("api")
    sql.addHandler(handler)
    try:
        try:
            raise ValueError(attachment)
        except ValueError:
            sql.exception("driver error %s", prompt, extra={"payload": reply})
    finally:
        sql.removeHandler(handler)

    task_id, evidence_id = uuid4(), uuid4()
    logs.log_event(
        "worker",
        "operation",
        phase="diagnosis",
        tool=prompt,
        task_id=task_id,
        error=ValueError(attachment),
        elapsed_ms=37,
        calls=1,
        evidence_ids=[evidence_id, reply],
    )
    entries = _entries(log_dir)
    assert [(item["event"], item["error_type"]) for item in entries] == [
        ("http_request", "database_error"),
        ("http_request", "validation_error"),
        ("framework_warning", "invalid_value"),
        ("operation", "invalid_value"),
    ]
    assert entries[1]["status"] == 422
    assert entries[2]["source"] == "sqlalchemy"
    assert entries[3]["task_id"] == str(task_id)
    assert entries[3]["evidence_ids"] == [str(evidence_id)]
    assert entries[3]["calls"] == 1
    assert entries[3]["elapsed_ms"] == 37
    assert not any(marker in json.dumps(entries) for marker in (prompt, reply, attachment))


def test_cleanup_is_based_on_exact_production_time_and_does_not_touch_other_files(
    log_dir,
    monkeypatch,
):
    from app.modules.operations import technical_logs as logs

    now = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    for age in (
        timedelta(days=31),
        timedelta(days=30),
        timedelta(days=30, seconds=-1),
        timedelta(days=10),
        timedelta(days=1),
    ):
        with patch.object(logs, "_now", return_value=now - age):
            logs.log_event("worker", "operation", phase="diagnosis")
    other = log_dir / "operator-notes.log"
    other.write_text("preserve", encoding="utf-8")

    result = logs.cleanup(now=now)
    assert result["retention_days"] == 30
    assert result["records_removed"] == 2
    assert len(_entries(log_dir)) == 3
    assert logs.storage_usage() > 0
    assert other.read_text(encoding="utf-8") == "preserve"

    monkeypatch.setenv("CXO_TECH_LOG_RETENTION_DAYS", "7")
    assert logs.cleanup(now=now)["records_removed"] == 2
    assert len(_entries(log_dir)) == 1


def test_log_storage_rejects_overlap_with_business_directory(log_dir, monkeypatch):
    from app.modules.operations import technical_logs as logs

    monkeypatch.setenv("CXO_DATA_PATH", str(log_dir.parent))
    with pytest.raises(logs.LogStorageError, match="separate"):
        logs.cleanup()
    assert not list(log_dir.iterdir())


def test_log_storage_rejects_linked_database(log_dir, tmp_path):
    from app.modules.operations import technical_logs as logs

    original = tmp_path / "business.sqlite3"
    original.write_bytes(b"do not touch")
    try:
        (log_dir / "technical-logs.sqlite3").hardlink_to(original)
    except OSError as error:
        pytest.skip(f"Hard links unavailable: {type(error).__name__}")
    with pytest.raises(logs.LogStorageError, match="regular file"):
        logs.cleanup()
    assert original.read_bytes() == b"do not touch"
