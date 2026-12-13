import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from sqlalchemy import Text, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from app.main import app
from app.modules.operations import health

BASELINE = "0001_m01_baseline"
IDENTITY = "0002_identity"
RESOURCES = "0003_resources"
ASSETS = "0004_assets"
DELIVERY = "0005_delivery_stats"
PREVIEW = "0006_asset_preview"
HEAD = "0031_evaluation_gates"
HISTORY_HEAD = "0010_history_backfill"
LEGACY = (Path(__file__).resolve().parents[2] / "deploy/postgres/002-model-ledger.sql").read_text(
    encoding="utf-8"
)
HISTORY = Path(__file__).parent / "fixtures" / "m02_b1"


@pytest.fixture
def database(monkeypatch):
    url = os.environ.get("CXO_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CXO_TEST_DATABASE_URL is required for PostgreSQL integration tests")
    schema = "test_m02b1_" + uuid4().hex
    with psycopg.connect(url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    isolated = make_conninfo(url, options=f"-c search_path={schema},public")
    monkeypatch.setenv("CXO_DATABASE_URL", isolated)

    try:
        yield lambda: psycopg.connect(isolated)
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def maintenance(operation):
    return subprocess.run(
        [sys.executable, "-m", "app.modules.operations.db", operation],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def upgrade():
    result = maintenance("upgrade")
    assert result.returncode == 0, result.stdout + result.stderr
    assert HEAD in result.stdout


def current_tables(connection):
    return connection.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() ORDER BY 1"
    ).fetchall()


def install_legacy(database):
    with database() as connection:
        connection.autocommit = True
        connection.execute(LEGACY)


def install_revision(revision=BASELINE):
    from app.database import get_engine
    from app.modules.operations.schema import migration_config

    config = migration_config()
    with get_engine().begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)


def test_progress_migration_keeps_published_reports_and_live_task_state(database):
    install_revision("0015_report_redrafting")
    actor, requirement, version, intake, task, report = (uuid4() for _ in range(6))
    old_report, latest_report = UUID(int=2), UUID(int=1)
    with database() as connection:
        connection.execute(
            "INSERT INTO account (id, username, password_hash) VALUES (%s, 'legacy', 'fixture')",
            (actor,),
        )
        connection.execute(
            "INSERT INTO requirement (id, owner_id) VALUES (%s, %s)", (requirement, actor)
        )
        connection.execute(
            """
            INSERT INTO requirement_version
                (id, requirement_id, version_no, project_codes, fields, confirmed_by)
            VALUES (%s, %s, 1, '{rd1}', '{}', %s)
        """,
            (version, requirement, actor),
        )
        connection.execute(
            """
            INSERT INTO diagnosis_intake
                (id, owner_id, origin_key, messages, revision, card, provenance, conflicts,
                 attachment_ids)
            VALUES (%s, %s, '', '[]', 1, '{}', '{}', '{}', '{}')
        """,
            (intake, actor),
        )
        connection.execute(
            """
            INSERT INTO diagnosis_task
                (id, intake_id, requirement_version_id, submitted_revision, state, clarifications)
            VALUES (%s, %s, %s, 1, 'awaiting_clarification', %s)
        """,
            (task, intake, version, Jsonb([{"id": str(uuid4()), "text": "请补充", "reply": None}])),
        )
        connection.execute(
            "INSERT INTO report (id, requirement_id) VALUES (%s, %s)", (report, requirement)
        )
        connection.execute(
            """
            INSERT INTO report_version
                (id, report_id, version_no, requirement_version_id, sections, diagnosis_status)
            VALUES (%s, %s, 1, %s, '{}', 'incomplete'), (%s, %s, 2, %s, '{}', 'complete')
        """,
            (old_report, report, version, latest_report, report, version),
        )
    upgrade()
    with database() as connection:
        row = connection.execute(
            "SELECT state, clarifications, event_sequence, progress "
            "FROM diagnosis_task WHERE id = %s",
            (task,),
        ).fetchone()
        assert row[0] == "awaiting_clarification" and row[1][0]["text"] == "请补充"
        assert row[2] == 3 and row[3]["reason"] == "waiting_for_input"
        assert row[3]["report"]["report_version_id"] == str(latest_report)
        rows = connection.execute(
            "SELECT sequence, payload->>'kind' FROM diagnosis_event ORDER BY sequence"
        ).fetchall()
        assert rows == [(1, "submitted"), (2, "report"), (3, "report")]


def test_empty_database_upgrades_only_on_command(database):
    result = maintenance("status")
    assert result.returncode == 1
    assert "uninitialized" in result.stdout and HEAD in result.stdout
    with database() as connection:
        assert current_tables(connection) == []

    upgrade()
    result = maintenance("status")
    assert result.returncode == 0
    with database() as connection:
        assert current_tables(connection) == [
            ("account",),
            ("alembic_version",),
            ("asset_catalog",),
            ("asset_delivery_history",),
            ("asset_milestone",),
            ("asset_preview_config",),
            ("asset_production_batch",),
            ("asset_project",),
            ("asset_quality_record",),
            ("asset_research_task",),
            ("asset_source_project_mapping",),
            ("asset_template_row",),
            ("asset_template_scope",),
            ("asset_template_version",),
            ("audit_log",),
            ("auth_session",),
            ("basis_impact_record",),
            ("clause_mapping_revision",),
            ("data_batch",),
            ("data_batch_asset",),
            ("data_batch_check",),
            ("data_batch_current",),
            ("data_batch_project",),
            ("data_batch_reader",),
            ("delivery_asset_project",),
            ("delivery_asset_version",),
            ("delivery_stat_batch",),
            ("delivery_stat_scope",),
            ("diagnosis_budget_limit",),
            ("diagnosis_call",),
            ("diagnosis_checkpoint",),
            ("diagnosis_checkpoint_write",),
            ("diagnosis_event",),
            ("diagnosis_intake",),
            ("diagnosis_task",),
            ("document",),
            ("document_version",),
            ("evaluation_atomic_review",),
            ("evaluation_batch",),
            ("evaluation_batch_case",),
            ("evaluation_benchmark_recheck",),
            ("evaluation_benchmark_release",),
            ("evaluation_case_detail",),
            ("evaluation_corpus",),
            ("evaluation_corpus_region",),
            ("evaluation_cost_preview",),
            ("evaluation_gate",),
            ("evaluation_plan",),
            ("evaluation_retention_preview",),
            ("evaluation_share",),
            ("evaluation_version_reference",),
            ("field_grant",),
            ("file_blob",),
            ("governance_rule",),
            ("governance_rule_trial",),
            ("knowledge_chunk",),
            ("knowledge_document",),
            ("knowledge_index",),
            ("knowledge_region",),
            ("knowledge_source_rule",),
            ("knowledge_source_statement",),
            ("knowledge_term",),
            ("knowledge_version",),
            ("model_budget_month",),
            ("model_call_ledger",),
            ("model_price",),
            ("permission_grant",),
            ("project",),
            ("project_field",),
            ("project_grant",),
            ("qa_attempt",),
            ("qa_question",),
            ("qa_session",),
            ("qa_session_attachment",),
            ("quality_field_catalog",),
            ("quality_rule_draft",),
            ("quality_rule_release",),
            ("quality_rule_trial",),
            ("report",),
            ("report_batch_check",),
            ("report_evidence",),
            ("report_pdf_cache",),
            ("report_version",),
            ("requirement",),
            ("requirement_attachment",),
            ("requirement_draft",),
            ("requirement_version",),
            ("retention_blob_gc",),
            ("retention_diagnosis_gap",),
            ("retention_version_watermark",),
            ("review_item",),
            ("review_item_entry",),
            ("review_material",),
            ("review_opinion",),
            ("review_pause_reason",),
            ("review_task",),
            ("role_grant",),
            ("version_share",),
            ("work_calendar_config",),
            ("work_calendar_exception",),
        ]
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (HEAD,)
        assert connection.execute(
            "SELECT EXISTS(SELECT FROM pg_extension WHERE extname = 'vector')"
        ).fetchone() == (True,)


def test_quality_migration_preserves_registered_normal_asset_versions(database):
    install_revision(PREVIEW)
    with database() as connection:
        connection.execute(
            "INSERT INTO asset_template_version "
            "(asset_code, version, digest, dependencies, source_file) "
            "VALUES ('milestone', 'old-v1', %s, '{}', 'old.csv')",
            ("a" * 64,),
        )
    upgrade()
    with database() as connection:
        assert connection.execute(
            "SELECT version, quality_only, source_file FROM asset_template_version"
        ).fetchone() == ("old-v1", False, "old.csv")


@pytest.mark.parametrize("recorded_baseline", [False, True], ids=["unversioned-m01", "recorded-b1"])
def test_upgrade_preserves_price_ledger_and_sequence(database, recorded_baseline):
    if recorded_baseline:
        install_revision()
        with database() as connection:
            assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
                BASELINE,
            )
    else:
        install_legacy(database)
    with database() as connection:
        connection.execute(
            """
            INSERT INTO model_price (
                model, source_url, effective_from, peak_cached, peak_uncached, peak_output,
                off_peak_cached, off_peak_uncached, off_peak_output
            ) VALUES ('old-model', 'https://example.test/price', '2026-11-01Z', 1, 2, 3, 1, 2, 3)
            """
        )
        connection.execute(
            """
            INSERT INTO model_call_ledger (
                call_id, attempt, task_or_batch_id, scope, price_id, dispatch_intended_at, month,
                reserved, actual, status, settlement_evidence
            ) VALUES (%s, 1, 'old-eval', 'evaluation', 1, '2026-11-02Z', '2026-11-01',
                      .0001, .00005, 'settled', 'old-statement')
            """,
            (uuid4(),),
        )
        price = connection.execute("SELECT * FROM model_price").fetchall()
        ledger = connection.execute(
            "SELECT to_jsonb(model_call_ledger) FROM model_call_ledger"
        ).fetchall()

    result = maintenance("status")
    assert result.returncode == 1
    assert (BASELINE if recorded_baseline else "m01-ledger") in result.stdout
    upgrade()
    upgrade()
    with database() as connection:
        assert connection.execute("SELECT * FROM model_price").fetchall() == price
        assert (
            connection.execute(
                "SELECT to_jsonb(model_call_ledger) - 'retry_not_before' - 'structured_result' "
                "- 'evaluation_case_id' FROM model_call_ledger"
            ).fetchall()
            == ledger
        )
        assert connection.execute(
            "SELECT retry_not_before, structured_result, evaluation_case_id FROM model_call_ledger"
        ).fetchone() == (None, None, None)
        assert connection.execute(
            "SELECT nextval(pg_get_serial_sequence('model_price', 'id'))"
        ).fetchone() == (2,)


@pytest.mark.parametrize(
    ("revision", "conflicting_table"),
    [
        (BASELINE, "project"),
        (IDENTITY, "report"),
        (RESOURCES, "asset_quality_record"),
        (ASSETS, "delivery_stat_scope"),
        (DELIVERY, "asset_template_row"),
    ],
)
def test_failed_upgrade_rolls_back_schema_and_revision(database, revision, conflicting_table):
    install_revision(revision)
    with database() as connection:
        connection.execute(
            sql.SQL("CREATE TABLE {} (legacy_id INTEGER PRIMARY KEY)").format(
                sql.Identifier(conflicting_table)
            )
        )
        before = current_tables(connection)

    result = maintenance("upgrade")
    assert result.returncode == 1
    assert f'relation "{conflicting_table}" already exists' in result.stderr
    with database() as connection:
        assert current_tables(connection) == before
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            revision,
        )


def test_recorded_identity_upgrade_preserves_accounts_sessions_grants_and_audit(database):
    install_revision(IDENTITY)
    owner, reader = uuid4(), uuid4()
    identity_snapshot = """
        SELECT to_jsonb(owner), to_jsonb(reader), to_jsonb(session), to_jsonb(project),
               to_jsonb(granted), to_jsonb(audit)
        FROM project_grant AS granted
        JOIN project ON code = granted.project_code
        JOIN account AS owner ON owner.id = granted.granted_by
        JOIN account AS reader ON reader.id = granted.account_id
        JOIN auth_session AS session ON session.account_id = reader.id
        JOIN audit_log AS audit ON audit.actor_id = owner.id
    """
    with database() as connection:
        connection.execute(
            "INSERT INTO account (id, username, password_hash) "
            "VALUES (%s, 'owner', 'owner-hash'), (%s, 'reader', 'reader-hash')",
            (owner, reader),
        )
        connection.execute(
            "INSERT INTO auth_session (token_digest, account_id) VALUES (%s, %s)",
            ("a" * 64, reader),
        )
        connection.execute("INSERT INTO project (code, name) VALUES ('P1', 'First project')")
        connection.execute(
            "INSERT INTO project_grant (id, account_id, granted_by, project_code, access) "
            "VALUES (%s, %s, %s, 'P1', 'read')",
            (uuid4(), reader, owner),
        )
        connection.execute(
            "INSERT INTO audit_log (id, actor_id, action, object_type, object_id, after, reason) "
            "VALUES (%s, %s, 'grant', 'project', 'P1', '{\"access\": \"read\"}', 'approved')",
            (uuid4(), owner),
        )
        before = connection.execute(identity_snapshot).fetchone()

    status = maintenance("status")
    assert status.returncode == 1 and IDENTITY in status.stdout and HEAD in status.stdout
    assert before is not None
    upgrade()
    upgrade()
    with database() as connection:
        assert connection.execute(identity_snapshot).fetchone() == before
        connection.execute(
            "INSERT INTO requirement (id, owner_id) VALUES (%s, %s)", (uuid4(), owner)
        )

    with pytest.raises(psycopg.errors.ForeignKeyViolation), database() as connection:
        connection.execute(
            "INSERT INTO requirement (id, owner_id) VALUES (%s, %s)", (uuid4(), uuid4())
        )


def test_assets_migrate_from_resources_and_accept_the_full_baseline(database):
    from tools.m03_baseline import SIZES, asset_catalog, build_baseline

    install_revision(RESOURCES)
    with database() as connection:
        connection.execute("INSERT INTO project (code, name) VALUES ('existing', 'Existing')")
    upgrade()
    tables = build_baseline()
    catalog = asset_catalog()
    with database() as connection:
        assert connection.execute(
            "SELECT name FROM project WHERE code = 'existing'"
        ).fetchone() == ("Existing",)
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO project (code, name) VALUES (%s, %s)",
                [(row["project_id"], row["name"]) for row in tables["project"]],
            )
            cursor.executemany(
                "INSERT INTO asset_catalog "
                "(asset_code, dictionary_version, label, owner_ref, definition) "
                "VALUES (%s, %s, %s, %s, %s)",
                [
                    (
                        code,
                        catalog["dictionary_version"],
                        meta["label"],
                        meta["owner_ref"],
                        Jsonb(meta),
                    )
                    for code, meta in catalog["assets"].items()
                ],
            )
            for asset, entries in tables.items():
                columns = [column for column in entries[0] if column != "name"]
                query = sql.SQL("COPY {} ({}) FROM STDIN").format(
                    sql.Identifier(f"asset_{asset}"),
                    sql.SQL(", ").join(map(sql.Identifier, columns)),
                )
                with cursor.copy(query) as copy:
                    for row in entries:
                        copy.write_row([row[column] for column in columns])
        for asset, count in SIZES.items():
            query = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(f"asset_{asset}"))
            assert connection.execute(query).fetchone() == (count,)
        with pytest.raises(psycopg.errors.ForeignKeyViolation), connection.transaction():
            connection.execute(
                "UPDATE asset_milestone SET source_project_no = 'RD-0002' "
                "WHERE project_id = 'SIM-P001' AND milestone_no = 'M0001'"
            )
        with pytest.raises(psycopg.errors.ForeignKeyViolation), connection.transaction():
            connection.execute(
                "UPDATE asset_quality_record SET batch_no = 'missing' "
                "WHERE project_id = 'SIM-P011' AND batch_no = 'B0001'"
            )
        with pytest.raises(psycopg.errors.CheckViolation), connection.transaction():
            connection.execute(
                """
                INSERT INTO asset_research_task (project_id, task_no, source_system,
                    source_project_no, status, planned_start_date, planned_completion_date, stage)
                VALUES ('SIM-P011', 'test', 'PROD', 'PROD-0011', '计划中',
                    '2026-11-01', '2026-11-02', 'test')
                """
            )
        with pytest.raises(psycopg.errors.CheckViolation), connection.transaction():
            connection.execute(
                """
                INSERT INTO asset_production_batch (project_id, batch_no, source_system,
                    source_project_no, status, planned_completion_date, size)
                VALUES ('SIM-P001', 'test', 'RD', 'RD-0001', '排产', '2026-11-01', 1)
                """
            )
        with pytest.raises(psycopg.errors.CheckViolation), connection.transaction():
            connection.execute(
                """
                INSERT INTO asset_source_project_mapping (source_system, source_project_no,
                    project_id, project_type, verification_status, verification_ref)
                VALUES ('PROD', 'test', 'SIM-P001', 'research', 'verified', 'test-evidence')
                """
            )


@pytest.fixture
def resource_snapshots(database):
    install_revision(HEAD)
    owner, reader, requirement, requirement_version, document, document_version = (
        uuid4() for _ in range(6)
    )
    report, report_version, review_task, review_item = (uuid4() for _ in range(4))
    digest = "a" * 64
    with database() as connection:
        connection.execute(
            "INSERT INTO account (id, username, password_hash) "
            "VALUES (%s, 'owner', 'owner-hash'), (%s, 'reader', 'reader-hash')",
            (owner, reader),
        )
        connection.execute("INSERT INTO project (code, name) VALUES ('P1', 'First project')")
        connection.execute("INSERT INTO file_blob (digest, byte_size) VALUES (%s, 42)", (digest,))
        connection.execute(
            "INSERT INTO requirement (id, owner_id) VALUES (%s, %s)", (requirement, owner)
        )
        connection.execute(
            "INSERT INTO requirement_version "
            "(id, requirement_id, version_no, project_codes, fields, confirmed_by) "
            "VALUES (%s, %s, 1, ARRAY['P1'], '{}', %s)",
            (requirement_version, requirement, owner),
        )
        connection.execute(
            "INSERT INTO document (id, owner_id, project_code) VALUES (%s, %s, 'P1')",
            (document, owner),
        )
        connection.execute(
            "INSERT INTO document_version "
            "(id, document_id, version_no, filename, media_type, blob_digest, visibility) "
            "VALUES (%s, %s, 1, 'source.txt', 'text/plain', %s, 'private')",
            (document_version, document, digest),
        )
        connection.execute(
            "INSERT INTO requirement_attachment VALUES (%s, %s)",
            (requirement_version, document_version),
        )
        connection.execute(
            "INSERT INTO report (id, requirement_id) VALUES (%s, %s)", (report, requirement)
        )
        connection.execute(
            "INSERT INTO report_version "
            "(id, report_id, version_no, requirement_version_id, sections, diagnosis_status) "
            "VALUES (%s, %s, 1, %s, '{}', 'completed')",
            (report_version, report, requirement_version),
        )
        connection.execute(
            "INSERT INTO report_evidence (id, report_version_id, document_version_id) "
            "VALUES (%s, %s, %s)",
            (uuid4(), report_version, document_version),
        )
        connection.execute(
            "INSERT INTO review_task (id, report_version_id) VALUES (%s, %s)",
            (review_task, report_version),
        )
        connection.execute(
            "INSERT INTO review_item (id, task_id, role, assignee_id) "
            "VALUES (%s, %s, 'architecture_reviewer', %s)",
            (review_item, review_task, reader),
        )
        connection.execute(
            "INSERT INTO review_opinion (id, review_item_id, author_id, action, comments) "
            "VALUES (%s, %s, %s, 'approve', 'Original opinion')",
            (uuid4(), review_item, reader),
        )
        yield connection, owner, reader, requirement, requirement_version, report_version


def test_historical_resource_rows_reject_in_place_edits_and_deletes(resource_snapshots):
    connection, *_ = resource_snapshots
    edits = {
        "requirement_version": "version_no = 2",
        "document_version": "filename = 'replacement.txt'",
        "report_version": "diagnosis_status = 'cancelled'",
        "requirement_attachment": "document_version_id = gen_random_uuid()",
        "report_evidence": "field_code = 'replacement'",
        "review_opinion": "comments = 'Replacement opinion'",
    }
    for table, edit in edits.items():
        with pytest.raises(psycopg.IntegrityError, match=f"{table} is immutable"):
            with connection.transaction():
                connection.execute(f"UPDATE {table} SET {edit}")
        with pytest.raises(psycopg.IntegrityError, match=f"{table} is immutable"):
            with connection.transaction():
                connection.execute(f"DELETE FROM {table}")


def test_draft_base_version_belongs_to_same_requirement(resource_snapshots):
    connection, owner, _, requirement, requirement_version, _ = resource_snapshots
    draft = (
        "INSERT INTO requirement_draft "
        "(requirement_id, revision, base_version_id, project_codes, fields) "
        "VALUES (%s, 1, %s, ARRAY['P1'], '{}') RETURNING attachment_version_ids"
    )
    assert connection.execute(draft, (requirement, requirement_version)).fetchone() == ([],)
    other_requirement = uuid4()
    connection.execute(
        "INSERT INTO requirement (id, owner_id) VALUES (%s, %s)", (other_requirement, owner)
    )
    with pytest.raises(
        psycopg.errors.ForeignKeyViolation, match="fk_requirement_draft_base_version"
    ):
        with connection.transaction():
            connection.execute(draft, (other_requirement, requirement_version))
    assert connection.execute(draft, (other_requirement, None)).fetchone() == ([],)


def test_share_targets_one_version_and_accepts_new_share_after_revocation(resource_snapshots):
    connection, owner, reader, _, requirement_version, report_version = resource_snapshots
    share = (
        "INSERT INTO version_share "
        "(id, shared_by, recipient_id, requirement_version_id, report_version_id) "
        "VALUES (%s, %s, %s, %s, %s)"
    )
    for targets in [(None, None), (requirement_version, report_version)]:
        with pytest.raises(psycopg.errors.CheckViolation, match="ck_version_share_target"):
            with connection.transaction():
                connection.execute(share, (uuid4(), owner, reader, *targets))

    first_share, next_share = uuid4(), uuid4()
    connection.execute(share, (first_share, owner, reader, None, report_version))
    with pytest.raises(psycopg.errors.UniqueViolation):
        with connection.transaction():
            connection.execute(share, (next_share, owner, reader, None, report_version))
    connection.execute("UPDATE version_share SET revoked_at = now() WHERE id = %s", (first_share,))
    connection.execute(share, (next_share, owner, reader, None, report_version))
    rows = connection.execute(
        "SELECT id, revoked_at IS NOT NULL FROM version_share WHERE recipient_id = %s", (reader,)
    ).fetchall()
    assert set(rows) == {(first_share, True), (next_share, False)}


def test_incompatible_legacy_migration_fails_without_stamping(database):
    install_legacy(database)
    with database() as connection:
        connection.execute("DROP INDEX model_call_pending_idx")
    result = maintenance("upgrade")
    assert result.returncode == 1
    assert "model_call_ledger" in result.stderr and "indexes" in result.stderr
    with database() as connection:
        assert current_tables(connection) == [("model_call_ledger",), ("model_price",)]
    assert maintenance("status").returncode == 1

    with database() as connection:
        connection.execute(
            "CREATE INDEX model_call_pending_idx ON model_call_ledger (dispatch_intended_at)"
            " WHERE status IN ('in_flight', 'awaiting_receipt')"
        )
    upgrade()


def test_unknown_recorded_version_is_not_replaced(database):
    upgrade()
    with database() as connection:
        connection.execute("UPDATE alembic_version SET version_num = 'future_release'")
    result = maintenance("upgrade")
    assert result.returncode == 1
    assert "future_release" in result.stderr
    with database() as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("future_release",),
        ]


def test_legacy_database_with_unvalidated_foreign_key_is_rejected(database):
    install_legacy(database)
    with database() as connection:
        connection.execute(
            "ALTER TABLE model_call_ledger DROP CONSTRAINT model_call_ledger_price_id_fkey"
        )
        connection.execute(
            "ALTER TABLE model_call_ledger ADD CONSTRAINT model_call_ledger_price_id_fkey "
            "FOREIGN KEY (price_id) REFERENCES model_price (id) NOT VALID"
        )

    result = maintenance("upgrade")
    assert result.returncode == 1
    assert "unvalidated" in result.stderr and "model_call_ledger_price_id_fkey" in result.stderr
    with database() as connection:
        assert current_tables(connection) == [("model_call_ledger",), ("model_price",)]


@pytest.mark.parametrize("table", ["model_call_ledger", "audit_log", "review_opinion"])
def test_recorded_target_without_required_table_cannot_enable_services(database, table):
    upgrade()
    with database() as connection:
        connection.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))

    result = maintenance("status")
    assert result.returncode == 1
    assert "missing_tables" in result.stdout
    assert maintenance("upgrade").returncode == 1
    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 503


def test_api_blocks_business_on_legacy_database_even_after_restart(database, monkeypatch, tmp_path):
    monkeypatch.setenv("CXO_DATA_PATH", str(tmp_path))
    monkeypatch.setattr(health, "broker_ready", lambda: True)
    install_legacy(database)

    for _ in range(2):
        with TestClient(app) as client:
            assert client.get("/health/live").status_code == 200
            response = client.get("/health/ready")
            assert response.status_code == 503
            detail = response.json()["schema"]
            assert detail["current"] == "m01-ledger"
            assert detail["target"] == HEAD
            assert "db upgrade" in detail["maintenance"]
            assert client.get("/openapi.json").status_code == 503
        with database() as connection:
            assert current_tables(connection) == [("model_call_ledger",), ("model_price",)]

    upgrade()
    with TestClient(app) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get("/openapi.json").status_code == 200


def test_worker_exits_before_consumer_initialization_on_legacy_database(database, monkeypatch):
    install_legacy(database)
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "app.worker:celery_app",
            "worker",
            "--pool=solo",
            "--loglevel=INFO",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 78, result.stdout + result.stderr
    assert "m01-ledger" in result.stderr and HEAD in result.stderr
    assert "db upgrade" in result.stderr
    assert "Connected to memory" not in result.stdout + result.stderr
    with database() as connection:
        assert current_tables(connection) == [("model_call_ledger",), ("model_price",)]


def install_history(database):
    install_revision()
    with database() as connection:
        connection.execute((HISTORY / "history.sql").read_text(encoding="utf-8"))


def history_config():
    from app.modules.operations.schema import migration_config

    config = migration_config()
    baseline = Path(config.get_main_option("script_location")) / "versions"
    locations = os.pathsep.join([str(baseline.resolve()), str((HISTORY / "versions").resolve())])
    config.set_main_option("version_locations", locations)
    return config


def test_history_backfill_preserves_versioned_report_and_project_permission(database):
    from app.database import get_engine, session_scope
    from app.modules.operations.db import upgrade_database

    install_history(database)
    history_app = FastAPI()

    @history_app.get("/history/{account_key}/{report_id}")
    def read_report(account_key: str, report_id: str):
        query = text(
            """
            SELECT r.id AS report_version_id, d.id AS document_version_id, d.source_text,
                   review.report_version_id AS reviewed_version_id, review.opinion,
                   a.id AS answer_version_id, a.answer_text, (
                       SELECT jsonb_object_agg(s.metric, s.value)
                       FROM history_score AS s WHERE s.answer_version_id = a.id
                   ) AS scores
            FROM history_report AS r
            JOIN history_document_version AS d ON d.id = r.document_version_id
            JOIN history_review AS review ON review.report_version_id = r.id
            JOIN history_answer AS a
                ON a.id = COALESCE(to_jsonb(r) ->> 'answer_version_id', r.legacy_answer_id)
            WHERE r.id = :report_id AND EXISTS (
                SELECT 1 FROM history_project_grant AS g
                WHERE g.project_id = r.project_id AND g.account_key = :account_key
            )
            """
        )
        with session_scope() as session:
            row = (
                session.execute(query, {"account_key": account_key, "report_id": report_id})
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise HTTPException(status_code=404)
            return dict(row)

    expected = {
        "report_version_id": "R-v1",
        "document_version_id": "D-v1",
        "source_text": "Original policy",
        "reviewed_version_id": "R-v1",
        "opinion": "Original opinion",
        "answer_version_id": "A-v1",
        "answer_text": "Original answer",
        "scores": {"faithfulness": 0.91, "answer_relevancy": 0.81, "context_recall": 0.71},
    }
    with TestClient(history_app) as client:
        for stage in ("before", "after", "retry"):
            assert client.get("/history/reader/R-v1").json() == expected, stage
            assert client.get("/history/outsider/R-v1").status_code == 404
            assert client.get("/history/reader/Private-v1").status_code == 404
            assert client.get("/history/reader%27%20OR%20%271%27=%271/R-v1").status_code == 404
            if stage != "retry":
                result = upgrade_database(get_engine(), history_config())
                assert result.current == HISTORY_HEAD

    with database() as connection:
        assert connection.execute(
            "SELECT answer_version_id FROM history_report WHERE id = 'R-v1'"
        ).fetchone() == ("A-v1",)


def test_failed_history_backfill_rolls_back_schema_and_revision(database):
    from app.database import get_engine
    from app.modules.operations.db import upgrade_database

    install_history(database)
    with database() as connection:
        connection.execute(
            "UPDATE history_report SET legacy_answer_id = 'missing' WHERE id = 'R-v1'"
        )
        before = current_tables(connection)

    with pytest.raises(IntegrityError, match="violates foreign key constraint"):
        upgrade_database(get_engine(), history_config())

    with database() as connection:
        assert current_tables(connection) == before
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            BASELINE,
        )
        assert connection.execute(
            "SELECT legacy_answer_id FROM history_report WHERE id = 'R-v1'"
        ).fetchone() == ("missing",)
        assert connection.execute(
            "SELECT to_jsonb(r) ? 'answer_version_id' FROM history_report r WHERE id = 'R-v1'"
        ).fetchone() == (False,)


def test_orm_session_commits_successful_work_and_rolls_back_failed_work(database):
    from app.database import Base, session_scope

    install_history(database)

    class ProjectGrant(Base):
        __tablename__ = "history_project_grant"

        account_key: Mapped[str] = mapped_column(Text, primary_key=True)
        project_id: Mapped[str] = mapped_column(Text, primary_key=True)

    with session_scope() as session:
        session.add(ProjectGrant(account_key="operator", project_id="P1"))
    with pytest.raises(RuntimeError, match="reject operation"):
        with session_scope() as session:
            grant = session.get(ProjectGrant, ("operator", "P1"))
            assert grant is not None
            session.delete(grant)
            session.flush()
            raise RuntimeError("reject operation")
    with session_scope() as session:
        assert session.get(ProjectGrant, ("operator", "P1")) is not None


def test_governance_rules_migration_from_m06_head(database):
    install_revision("0018_model_budget")
    upgrade()
    with database() as connection:
        tables = {row[0] for row in current_tables(connection)}
        assert {
            "governance_rule",
            "governance_rule_trial",
            "review_item_entry",
            "work_calendar_config",
            "work_calendar_exception",
            "clause_mapping_revision",
            "basis_impact_record",
            "review_pause_reason",
        } <= tables
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (HEAD,)
