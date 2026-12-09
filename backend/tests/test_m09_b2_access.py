import os
from contextlib import contextmanager
from io import BytesIO
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import get_engine
from app.main import app
from app.modules.identity import maintenance, security
from app.modules.identity.errors import IdentityError
from app.modules.operations.db import upgrade_database
from app.modules.operations.schema import migration_config
from app.modules.resources.storage import LocalBlobStore

PASSWORD = "access-test-current-password"
OLD_PASSWORD = "access-test-snapshot-password"


def _seed_reports(source, data, ids):
    store = LocalBlobStore(data)
    document = store.put(BytesIO(b"shared project attachment"), max_bytes=100)
    pdf = store.put(BytesIO(b"%PDF-1.4\nfixture\n%%EOF"), max_bytes=100)
    for blob in (document, pdf):
        source.execute("INSERT INTO file_blob VALUES (%s, %s)", (blob.digest, blob.byte_size))
    rows = {}
    for name, project in (("revoked_project", "aa"), ("revoked_share", "bb"), ("retained", "bb")):
        req, version, report, report_version, share, doc, doc_version, cite = (
            uuid4() for _ in range(8)
        )
        source.execute("INSERT INTO requirement VALUES (%s, %s)", (req, ids["owner"]))
        source.execute(
            """
            INSERT INTO requirement_version
                (id, requirement_id, version_no, project_codes, fields, confirmed_by)
            VALUES (%s, %s, 1, %s, '{}', %s)
            """,
            (version, req, [project], ids["owner"]),
        )
        source.execute("INSERT INTO report VALUES (%s, %s)", (report, req))
        source.execute(
            """
            INSERT INTO report_version
                (id, report_id, version_no, requirement_version_id, sections,
                 diagnosis_status, pdf_digest)
            VALUES (%s, %s, 1, %s, '{}', 'complete', %s)
            """,
            (report_version, report, version, pdf.digest),
        )
        source.execute(
            "INSERT INTO document (id, owner_id, project_code) VALUES (%s, %s, %s)",
            (doc, ids["owner"], project),
        )
        source.execute(
            """
            INSERT INTO document_version (id, document_id, version_no, filename, media_type,
                                          blob_digest, visibility, required_fields)
            VALUES (%s, %s, 1, 'fixture.txt', 'text/plain', %s, 'project', '{}')
            """,
            (doc_version, doc, document.digest),
        )
        source.execute(
            "INSERT INTO report_evidence (id, report_version_id, document_version_id) "
            "VALUES (%s, %s, %s)",
            (cite, report_version, doc_version),
        )
        source.execute(
            "INSERT INTO version_share (id, report_version_id, recipient_id, shared_by) "
            "VALUES (%s, %s, %s, %s)",
            (share, report_version, ids["member"], ids["owner"]),
        )
        rows[name] = (report, share, cite)
    return rows


@pytest.fixture
def restored_pair(tmp_path):
    url = os.environ.get("CXO_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CXO_TEST_DATABASE_URL is required for recovery access tests")
    source_name, target_name = (f"test_access_{uuid4().hex}" for _ in range(2))

    def connect(name):
        return psycopg.connect(make_conninfo(url, dbname=name))

    current = security.HASHER.hash(PASSWORD)
    old = security.HASHER.hash(OLD_PASSWORD)
    ids = dict.fromkeys(("admin", "member", "other", "missing", "owner"))
    with psycopg.connect(url, autocommit=True) as service:
        service.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(source_name)))
        try:
            engine = create_engine("postgresql+psycopg://", creator=lambda: connect(source_name))
            try:
                upgrade_database(engine, migration_config())
            finally:
                engine.dispose()
            with connect(source_name) as source:
                for name in ids:
                    ids[name] = uuid4()
                    source.execute(
                        "INSERT INTO account (id, username, password_hash) VALUES (%s, %s, %s)",
                        (ids[name], name, old if name == "member" else current),
                    )
                source.execute(
                    "INSERT INTO role_grant (id, account_id, role) VALUES (%s, %s, 'admin')",
                    (uuid4(), ids["admin"]),
                )
                source.execute("INSERT INTO project VALUES ('aa', 'A'), ('bb', 'B')")
                for account, project, level in (
                    ("member", "aa", "read"),
                    ("member", "bb", "contribute"),
                    ("other", "bb", "read"),
                ):
                    source.execute(
                        "INSERT INTO project_grant (id, account_id, project_code, access) "
                        "VALUES (%s, %s, %s, %s)",
                        (uuid4(), ids[account], project, level),
                    )
                source.execute(
                    "INSERT INTO auth_session (token_digest, account_id) VALUES (%s, %s)",
                    ("a" * 64, ids["member"]),
                )
                reports = _seed_reports(source, tmp_path, ids)
            service.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(target_name), sql.Identifier(source_name)
                )
            )
            with connect(source_name) as source:
                source.execute("CREATE SCHEMA cxo_deployment")
                source.execute("CREATE TABLE cxo_deployment.retired (successor text NOT NULL)")
                source.execute("INSERT INTO cxo_deployment.retired VALUES (%s)", (target_name,))
            with connect(target_name) as target:
                target.execute("CREATE SCHEMA cxo_recovery")
                target.execute("""
                    CREATE TABLE cxo_recovery.state (
                        id boolean PRIMARY KEY, source_db text NOT NULL,
                        restored_at timestamptz NOT NULL, backup_at timestamptz NOT NULL,
                        access_reviewed_at timestamptz, billing_reviewed_at timestamptz,
                        activated_at timestamptz,
                        manifest jsonb NOT NULL
                    )
                """)
                target.execute(
                    "INSERT INTO cxo_recovery.state VALUES "
                    "(true, %s, now(), now(), NULL, NULL, now(), '{}')",
                    (source_name,),
                )

            @contextmanager
            def connections():
                with connect(target_name) as target, connect(source_name) as source:
                    yield target, source

            yield connections, ids, current, make_conninfo(url, dbname=target_name), reports
        finally:
            for name in (target_name, source_name):
                service.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))


def test_review_restores_only_current_scope_and_credentials(restored_pair):
    from app.modules.operations import recovery_access

    connections, ids, current, _, _ = restored_pair
    member = ids["member"]
    with connections() as (target, source):
        source.execute("UPDATE account SET password_hash = %s WHERE id = %s", (current, member))
        source.execute("UPDATE account SET active = false WHERE id = %s", (ids["missing"],))
        source.execute(
            "UPDATE project_grant SET revoked_at = now() WHERE account_id = %s", (member,)
        )
        source.execute(
            "INSERT INTO project_grant (id, account_id, project_code, access) "
            "VALUES (%s, %s, 'bb', 'read')",
            (uuid4(), member),
        )
        recovery_access.close_access(target)
        assert target.execute("SELECT count(*) FROM auth_session").fetchone() == (0,)
        assert target.execute("SELECT count(*) FROM account WHERE active").fetchone() == (0,)
        assert target.execute(
            "SELECT count(*) FROM project_grant WHERE revoked_at IS NULL"
        ).fetchone() == (0,)

    with connections() as (target, source):
        result = recovery_access.review_access(
            target, source, "admin", PASSWORD, [member, ids["missing"]], reason="review"
        )
        assert result["opened"] == [str(member)]
        assert result["closed"] == [str(ids["missing"])]
        assert result["withheld_grants"][str(member)]["project_grant"] == 2
        active = target.execute("SELECT id, password_hash FROM account WHERE active").fetchall()
        assert active == [(member, current)]
        allowed = target.execute(
            "SELECT project_code, access FROM project_grant WHERE revoked_at IS NULL"
        ).fetchall()
        assert allowed == [("bb", "read")]
        assert target.execute(
            "SELECT access_reviewed_at IS NOT NULL, billing_reviewed_at IS NULL "
            "FROM cxo_recovery.state"
        ).fetchone() == (True, True)
    with connections() as (target, source):
        recovery_access.review_access(
            target, source, "admin", PASSWORD, [ids["other"]], reason="second review"
        )
        assert set(target.execute("SELECT id FROM account WHERE active").fetchall()) == {
            (member,),
            (ids["other"],),
        }
        target.execute(
            "UPDATE project_grant SET revoked_at = now() WHERE account_id = %s", (member,)
        )
        repeated = recovery_access.review_access(
            target, source, "admin", PASSWORD, [member], reason="repeat review"
        )
        assert repeated["already_reviewed"] == [str(member)]
        assert target.execute(
            "SELECT count(*) FROM project_grant WHERE account_id = %s AND revoked_at IS NULL",
            (member,),
        ).fetchone() == (0,)


def test_review_rejects_bad_credentials_and_self_authorization(restored_pair):
    from app.modules.operations import recovery_access

    connections, ids, _, _, _ = restored_pair
    with connections() as (target, source):
        recovery_access.close_access(target)
        for reviewer, password, subjects in (
            ("admin", "wrong-password", [ids["member"]]),
            ("owner", PASSWORD, [ids["member"]]),
            ("admin", PASSWORD, [ids["admin"], ids["member"]]),
        ):
            with pytest.raises(recovery_access.RecoveryAccessError):
                recovery_access.review_access(
                    target, source, reviewer, password, subjects, reason="review"
                )
        assert target.execute("SELECT count(*) FROM account WHERE active").fetchone() == (0,)
        assert target.execute("SELECT access_reviewed_at FROM cxo_recovery.state").fetchone() == (
            None,
        )


def test_review_blocks_revoked_report_pdf_and_citation(restored_pair, monkeypatch, tmp_path):
    from app.modules.operations import recovery_access

    connections, ids, _, target_url, reports = restored_pair
    monkeypatch.setenv("CXO_DATABASE_URL", target_url)
    monkeypatch.setenv("CXO_DATA_PATH", str(tmp_path))
    with connections() as (target, source):
        recovery_access.close_access(target)
        # The source loses project A after the snapshot. Its project B report
        # share is revoked independently of the access to project B itself.
        source.execute(
            "UPDATE project_grant SET revoked_at = now() "
            "WHERE account_id = %s AND project_code = 'aa'",
            (ids["member"],),
        )
        source.execute(
            "UPDATE version_share SET revoked_at = now() WHERE id = %s",
            (reports["revoked_share"][1],),
        )
    with connections() as (target, source):
        recovery_access.review_access(
            target, source, "admin", PASSWORD, [ids["member"]], reason="review report access"
        )
        assert target.execute(
            "SELECT id FROM version_share WHERE revoked_at IS NULL"
        ).fetchall() == [(reports["retained"][1],)]

    try:
        with TestClient(app) as client:
            assert (
                client.post(
                    "/api/v1/auth/login", json={"username": "member", "password": OLD_PASSWORD}
                ).status_code
                == 200
            )
            for name, (report, _, citation) in reports.items():
                path = f"/api/v1/reports/{report}/versions/1"
                expected = 200 if name == "retained" else 404
                assert client.get(path).status_code == expected
                assert client.get(path + "/pdf").status_code == expected
                assert client.get(f"/api/v1/citations/{citation}/original").status_code == expected
    finally:
        get_engine().dispose()


def test_local_enrollment_cannot_reopen_unreviewed_snapshot_account(restored_pair):
    from app.modules.operations import recovery_access

    connections, _, _, target_url, _ = restored_pair
    with connections() as (target, _):
        recovery_access.close_access(target)
    engine = create_engine("postgresql+psycopg://", creator=lambda: psycopg.connect(target_url))
    try:
        with Session(engine) as session, session.begin():
            with pytest.raises(IdentityError, match="复核"):
                maintenance.issue_account(session, "member", PASSWORD, "test local enrollment")
    finally:
        engine.dispose()
