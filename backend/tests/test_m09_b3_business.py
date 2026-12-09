from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from test_diagnosis_lifecycle import _submit
from test_m09_b3_eval_retention import _batch
from test_resources import API, confirm_requirement, publish, upload
from test_resources import workbench as resource_fixture

from app.database import session_scope
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.diagnosis.progress import Status, append
from app.modules.operations import retention_cache, technical_logs

workbench = resource_fixture
RETENTION = f"{API}/admin/retention"


def mutation(client, account_id, path, reason, token):
    return client.post(
        path,
        json={"reason": reason, "token": token},
        headers={"X-CXO-Account": str(account_id)},
    )


def test_mark_undo_and_confirm_document_cleanup(workbench):
    actors, accounts, _ = workbench
    admin, owner = actors["operator"], actors["owner"]
    doc = upload(owner)
    path = f"{RETENTION}/business/document-version/{doc['id']}"
    link = f"{API}/documents/{doc['document_id']}/versions/1"
    assert owner.get(path).status_code == 404
    preview = admin.get(path).json()
    assert not preview["blockers"] and preview["bytes"] > 0
    assert mutation(
        admin, accounts["operator"], path + "/mark", "fixture", preview["token"]
    ).is_success
    assert owner.get(link).status_code == 404
    marked = admin.get(path).json()
    assert (
        mutation(
            admin, accounts["operator"], path + "/purge", "fixture", marked["token"]
        ).status_code
        == 409
    )
    assert mutation(
        admin, accounts["operator"], path + "/undo", "fixture", marked["token"]
    ).is_success
    assert owner.get(link).status_code == 200
    token = admin.get(path).json()["token"]
    assert mutation(admin, accounts["operator"], path + "/mark", "fixture", token).is_success
    with session_scope() as session:
        session.execute(
            text("""
            UPDATE document_version SET cleanup_marked_at = now() - interval '8 days' WHERE id=:id
        """),
            {"id": UUID(doc["id"])},
        )
    token = admin.get(path).json()["token"]
    assert mutation(admin, accounts["operator"], path + "/purge", "fixture", token).is_success
    assert owner.get(link).status_code == 404
    assert admin.get(path).status_code == 404
    assert retention_cache.cleanup()["reclaimed_blobs"] == 1
    assert upload(owner, document=doc["document_id"])["version_no"] == 2


def test_preview_blocks_versions_cited_by_a_retained_requirement(workbench):
    actors, accounts, _ = workbench
    owner, admin = actors["owner"], actors["operator"]
    doc = upload(owner)
    path = f"{RETENTION}/business/document-version/{doc['id']}"
    preview = admin.get(path).json()
    confirm_requirement(owner, [doc["id"]])
    assert (
        mutation(
            admin, accounts["operator"], path + "/mark", "fixture", preview["token"]
        ).status_code
        == 409
    )
    current = admin.get(path).json()
    assert any(item["table"] == "requirement_attachment" for item in current["blockers"])


def test_purged_diagnosis_preserves_only_the_authorized_sse_gap(workbench):
    actors, accounts, _ = workbench
    owner, admin = actors["owner"], actors["operator"]
    task = _submit(owner, title="已取消任务")
    with session_scope() as session:
        record = session.get(DiagnosisTask, task)
        intake_url = f"{API}/diagnosis/intakes/{record.intake_id}"
        revision = record.submitted_revision
        append(session, record, Status(state="cancelled"))
    path = f"{RETENTION}/business/diagnosis/{task}"
    token = admin.get(path).json()["token"]
    assert mutation(admin, accounts["operator"], path + "/mark", "fixture", token).is_success
    assert owner.get(intake_url).json()["submitted"] is True
    assert owner.get(intake_url).json()["task"] is None
    assert owner.post(intake_url + "/confirm", json={"revision": revision}).status_code == 409
    with session_scope() as session:
        session.execute(
            text("""
            UPDATE diagnosis_task SET cleanup_marked_at = now() - interval '8 days' WHERE id=:id
        """),
            {"id": task},
        )
    token = admin.get(path).json()["token"]
    assert mutation(admin, accounts["operator"], path + "/purge", "fixture", token).is_success
    events = f"{API}/diagnoses/{task}/events"
    observed = owner.get(events)
    assert observed.status_code == 200 and "event: gap" in observed.text
    assert "event: retention_removed" in observed.text
    assert "event: progress" not in observed.text
    assert actors["member"].get(events).status_code == 404
    assert owner.get(intake_url).json()["removed_progress"]["from"] == 1
    assert owner.post(intake_url + "/confirm", json={"revision": revision}).status_code == 409
    with session_scope() as session:
        assert (
            session.scalar(
                text("SELECT count(*) FROM diagnosis_event WHERE task_id=:id"), {"id": task}
            )
            == 0
        )


def test_technical_expiry_keeps_business_evidence_and_backups(workbench, tmp_path, monkeypatch):
    actors, accounts, _ = workbench
    owner = actors["owner"]
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("CXO_DATA_PATH", str(data_dir))
    doc = upload(owner)
    requirement = confirm_requirement(owner, [doc["id"]])
    report, report_id = publish(accounts, requirement, [(UUID(doc["id"]), None)])
    review_id, item_id = uuid4(), uuid4()
    with session_scope() as session:
        _batch(session)
        session.execute(
            text("INSERT INTO review_task (id, report_version_id) VALUES (:id, :report)"),
            {"id": review_id, "report": report},
        )
        session.execute(
            text("INSERT INTO review_item (id, task_id, role) VALUES (:id, :task, 'compliance')"),
            {"id": item_id, "task": review_id},
        )
        session.execute(
            text("""
                INSERT INTO review_opinion (id, review_item_id, author_id, action, comments)
                VALUES (:id, :item, :author, 'approve', 'fixture opinion')
            """),
            {"id": uuid4(), "item": item_id, "author": accounts["operator"]},
        )

    def counts():
        with session_scope() as session:
            return session.execute(
                text("""
                SELECT (SELECT count(*) FROM requirement_version),
                       (SELECT count(*) FROM report_version),
                       (SELECT count(*) FROM report_evidence),
                       (SELECT count(*) FROM review_opinion),
                       (SELECT count(*) FROM evaluation_case_detail),
                       (SELECT count(*) FROM audit_log)
            """)
            ).one()

    log_dir = tmp_path / "logs"
    backup_dir = tmp_path / "backups"
    log_dir.mkdir()
    backup_dir.mkdir()
    fixture_archive = backup_dir / "fixture.tar.age"
    fixture_archive.write_bytes(b"fixture archive")
    monkeypatch.setenv("CXO_TECH_LOG_PATH", str(log_dir))
    monkeypatch.setenv("CXO_BACKUP_PATH", str(backup_dir))
    monkeypatch.delenv("CXO_TECH_LOG_RETENTION_DAYS", raising=False)
    issued = datetime.now(UTC)
    monkeypatch.setattr(technical_logs, "_now", lambda: issued)
    technical_logs.log_event("worker", "operation", phase="diagnosis")
    now = issued + timedelta(days=31)
    monkeypatch.setattr(technical_logs, "_now", lambda: now - timedelta(days=5))
    technical_logs.log_event("api", "operation", phase="http")
    original = counts()
    assert all(original)

    assert technical_logs.cleanup(now=now)["records_removed"] == 1
    assert counts() == original
    monkeypatch.setenv("CXO_TECH_LOG_RETENTION_DAYS", "4")
    assert technical_logs.cleanup(now=now)["records_removed"] == 1
    assert counts() == original
    assert fixture_archive.read_bytes() == b"fixture archive"
    assert owner.get(f"{API}/reports/{report_id}/versions/1").status_code == 200
    assert actors["outsider"].get(f"{API}/reports/{report_id}/versions/1").status_code == 404
