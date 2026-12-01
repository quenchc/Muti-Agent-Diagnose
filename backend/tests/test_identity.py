import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.main import app

BOOTSTRAP = ("Only-a-first-2026", "Only-b-first-2026")
PERMANENT = "Changed-password-2026"
API = "/api/v1"


def test_authentication_endpoint_returns_a_safe_error_without_a_session(monkeypatch):
    from app.modules.operations.schema import SchemaStatus

    monkeypatch.setattr("app.main.schema_status", lambda: SchemaStatus("ready", "test", "test"))
    with TestClient(app) as client:
        response = client.get(f"{API}/auth/me")
    assert response.status_code == 401
    assert response.json()["code"] == "authentication_required"
    assert response.headers["cache-control"] == "no-store"


@pytest.fixture
def environment(monkeypatch):
    url = os.environ.get("CXO_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CXO_TEST_DATABASE_URL is required for identity integration tests")
    from app.database import get_engine
    from app.modules.operations.db import upgrade_database
    from app.modules.operations.schema import migration_config

    schema = f"test_identity_{uuid4().hex}"
    with psycopg.connect(url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    conninfo = make_conninfo(url, options=f"-c search_path={schema},public")
    monkeypatch.setenv("CXO_DATABASE_URL", conninfo)
    try:
        upgrade_database(get_engine(), migration_config())
        yield conninfo
    finally:
        get_engine().dispose()
        with psycopg.connect(url) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def administrators(environment):
    from app.modules.identity import maintenance

    with patch.object(maintenance, "read_new_password", side_effect=BOOTSTRAP):
        assert maintenance.main(["init-admins"]) == 0
    return environment


def login(client, username, password):
    return client.post(f"{API}/auth/login", json={"username": username, "password": password})


def change_password(client, current, new=PERMANENT):
    return client.post(
        f"{API}/auth/password", json={"current_password": current, "new_password": new}
    )


def ready_login(client, username, password):
    started = login(client, username, password)
    assert started.status_code == 200, started.text
    assert started.json()["must_change_password"]
    changed = change_password(client, password)
    assert changed.status_code == 200, changed.text
    return changed.json()


def grant(client, account, kind, value, *, enabled=True, access=None):
    payload = {
        "account_id": account["id"],
        "kind": kind,
        "value": value,
        "enabled": enabled,
        "reason": "integration grant",
    }
    if access is not None:
        payload["access"] = access
    return client.post(f"{API}/admin/grants", json=payload)


def create_project(client, code):
    return client.post(
        f"{API}/admin/projects", json={"code": code, "name": code, "reason": "integration project"}
    )


def test_cookie_first_change_lockout_idle_timeout_and_logout(administrators):
    from app.modules.identity import security

    start = datetime(2026, 12, 1, tzinfo=UTC)
    with TestClient(app, base_url="https://testserver") as client:
        with patch.object(security, "now", return_value=start):
            assert login(client, "admin_a\x00", "wrong-password").status_code == 401
            for _ in range(5):
                assert login(client, "admin_a", "wrong-password").status_code == 401
            assert login(client, "admin_a", BOOTSTRAP[0]).status_code == 401
        with patch.object(security, "now", return_value=start + timedelta(minutes=15)):
            response = login(client, "ADMIN_A", BOOTSTRAP[0])
            assert response.status_code == 200, response.text
            cookie = response.headers["set-cookie"].lower()
            assert all(flag in cookie for flag in ("httponly", "samesite=lax", "secure"))
            before_change = client.cookies.get("cxo_session")
            assert client.get(f"{API}/admin/accounts").status_code == 403
            assert change_password(client, BOOTSTRAP[0]).status_code == 200
            assert client.cookies.get("cxo_session") != before_change
            with TestClient(app, base_url="https://testserver") as stolen:
                stolen.cookies.set("cxo_session", before_change)
                assert stolen.get(f"{API}/auth/me").status_code == 401
            assert client.get(f"{API}/projects").json() == []
        with patch.object(security, "now", return_value=start + timedelta(hours=8, minutes=15)):
            assert client.get(f"{API}/auth/me").status_code == 401
            assert login(client, "admin_a", PERMANENT).status_code == 200
            token = client.cookies.get("cxo_session")
            assert client.post(f"{API}/auth/logout").status_code == 204
            client.cookies.set("cxo_session", token)
            assert client.get(f"{API}/auth/me").status_code == 401
    with psycopg.connect(administrators) as connection:
        hashes = connection.execute(
            "SELECT password_hash FROM account ORDER BY username"
        ).fetchall()
        assert len(hashes) == 2 and all(row[0].startswith("$argon2id$") for row in hashes)
        assert connection.execute(
            "SELECT count(*) FROM audit_log WHERE action = 'account.locked'"
        ).fetchone() == (1,)


def test_direct_and_indirect_access_and_disable_are_enforced(administrators):
    from uuid import UUID

    from app.database import session_scope
    from app.modules.identity import maintenance
    from app.modules.identity.access import can_access_project, readable_fields

    with TestClient(app) as a, TestClient(app) as b, TestClient(app) as member:
        admin_a = ready_login(a, "admin_a", BOOTSTRAP[0])
        admin_b = ready_login(b, "admin_b", BOOTSTRAP[1])
        assert a.get(f"{API}/projects").json() == b.get(f"{API}/projects").json() == []
        assert create_project(a, "rd1").status_code == 201
        assert create_project(a, "prod1").status_code == 201
        assert grant(a, admin_a, "project", "rd1", access="contribute").status_code == 404
        assert grant(a, admin_a, "role", "requester").status_code == 404
        assert grant(a, admin_a, "permission", "start_evaluation").status_code == 404
        rejected = a.post(
            f"{API}/admin/accounts",
            json={"username": "member", "password": "Onboard-member-2026", "reason": "demo"},
        )
        assert rejected.status_code == 422
        response = a.post(f"{API}/admin/accounts", json={"username": "member", "reason": "demo"})
        assert response.status_code == 201, response.text
        account = response.json()
        assert account["pending_enrollment"] and not account["active"]
        assert login(member, "member", "Onboard-member-2026").status_code == 401
        assert (
            a.patch(
                f"{API}/admin/accounts/{account['id']}",
                json={"active": True, "reason": "try activation"},
            ).status_code
            == 409
        )
        assert grant(a, account, "role", "admin").status_code == 404
        assert grant(a, admin_b, "project", "rd1", access="read").status_code == 204
        assert a.get(f"{API}/projects").json() == []
        assert b.get(f"{API}/projects").json()[0]["access"] == "read"
        assert grant(a, account, "project", "rd1", access="contribute").status_code == 204
        with patch.object(maintenance, "read_new_password", return_value="Onboard-member-2026"):
            assert (
                maintenance.main(["issue-account", "member", "--reason", "verified recipient"]) == 0
            )
            assert maintenance.main(["issue-account", "member", "--reason", "already issued"]) == 1
        ready_login(member, "member", "Onboard-member-2026")
        assert member.get(f"{API}/admin/accounts").status_code == 404
        assert [item["code"] for item in member.get(f"{API}/projects").json()] == ["rd1"]

        fields = []
        for key, sensitivity in (("milestone", "internal"), ("owner", "restricted")):
            response = a.post(
                f"{API}/admin/projects/rd1/fields",
                json={"code": key, "label": key, "sensitivity": sensitivity, "reason": "demo"},
            )
            assert response.status_code == 201, response.text
            fields.append(response.json()["id"])
        assert grant(a, admin_a, "field", fields[1]).status_code == 404
        with session_scope() as session:
            assert readable_fields(session, UUID(account["id"]), "rd1") == {"milestone"}
            assert not can_access_project(session, UUID(account["id"]), "prod1")
        assert grant(a, account, "field", fields[1]).status_code == 204
        with session_scope() as session:
            assert readable_fields(session, UUID(account["id"]), "rd1") == {"milestone", "owner"}
        assert grant(a, account, "project", "rd1", enabled=False).status_code == 204
        with session_scope() as session:
            assert readable_fields(session, UUID(account["id"]), "rd1") == set()
        response = a.patch(
            f"{API}/admin/accounts/{account['id']}",
            json={"active": False, "reason": "offboarding"},
        )
        assert response.status_code == 200, response.text
        assert member.get(f"{API}/auth/me").status_code == 401
        assert login(member, "member", PERMANENT).status_code == 401
        assert response.json()["active"] is False


def test_local_recovery_restores_same_admin_and_grants(administrators, capsys):
    from app.modules.identity import maintenance

    with TestClient(app) as a, TestClient(app) as b:
        admin_a = ready_login(a, "admin_a", BOOTSTRAP[0])
        ready_login(b, "admin_b", BOOTSTRAP[1])
        assert create_project(b, "rd1").status_code == 201
        assert grant(b, admin_a, "project", "rd1", access="read").status_code == 204
    with psycopg.connect(administrators) as connection:
        connection.execute("UPDATE account SET active = false")
        grants = connection.execute("SELECT * FROM project_grant ORDER BY id").fetchall()
        roles = connection.execute("SELECT * FROM role_grant ORDER BY id").fetchall()
    recovered = "Recovered-admin-2026"
    with TestClient(app) as client:
        assert login(client, "admin_a", PERMANENT).status_code == 401
        assert login(client, "admin_b", PERMANENT).status_code == 401
        with patch.object(maintenance, "read_new_password", return_value=recovered):
            assert (
                maintenance.main(["recover-admin", "admin_a", "--reason", "operators locked out"])
                == 0
            )
        assert recovered not in capsys.readouterr().out
        response = login(client, "admin_a", recovered)
        assert response.json()["id"] == admin_a["id"]
        assert response.json()["roles"] == ["admin"]
        assert response.json()["must_change_password"]
        assert change_password(client, recovered).status_code == 200
        assert client.get(f"{API}/projects").json() == [
            {"code": "rd1", "name": "rd1", "access": "read"}
        ]
    with psycopg.connect(administrators) as connection:
        assert connection.execute("SELECT * FROM project_grant ORDER BY id").fetchall() == grants
        assert connection.execute("SELECT * FROM role_grant ORDER BY id").fetchall() == roles
        assert connection.execute(
            "SELECT actor_id, object_id, reason FROM audit_log WHERE action = 'account.recover'"
        ).fetchone() == (None, admin_a["id"], "operators locked out")


def test_demo_seed_and_distinct_reviewer_matching(administrators, capsys):
    from app.database import session_scope
    from app.modules.identity import maintenance
    from app.modules.identity.access import select_reviewers

    assert maintenance.main(["seed-demo"]) == 0
    issued = capsys.readouterr().out
    assert all(f"{name}\t" in issued for name in ("req_pm", "dual_1", "viewer_rd", "eval_1"))
    with psycopg.connect(administrators) as connection:
        accounts = dict(connection.execute("SELECT username, id FROM account").fetchall())
        assert len(accounts) == 11
        assert connection.execute(
            "SELECT count(*) FROM account WHERE must_change_password"
        ).fetchone() == (11,)
    roles = ("data_owner", "security_reviewer")
    with session_scope() as session:
        result = select_reviewers(session, accounts["req_pm"], {"demo-rd"}, roles)
        assert result["data_owner"] in {accounts["data_1"], accounts["data_2"], accounts["dual_1"]}
        assert result["security_reviewer"] in {accounts["sec_1"], accounts["dual_1"]}
        assert len(set(result.values())) == 2
        isolated = select_reviewers(session, accounts["dual_1"], {"demo-rd"}, roles)
        assert accounts["dual_1"] not in isolated.values()
        pending = select_reviewers(session, accounts["req_pm"], {"missing"}, roles)
        assert pending == {"data_owner": None, "security_reviewer": None}
    with psycopg.connect(administrators) as connection:
        connection.execute(
            "UPDATE account SET active = false WHERE username IN ('data_1', 'data_2', 'sec_1')"
        )
    with session_scope() as session:
        partial = select_reviewers(session, accounts["req_pm"], {"demo-rd"}, roles)
        assert list(partial.values()).count(accounts["dual_1"]) == 1
        assert list(partial.values()).count(None) == 1


def test_cross_origin_mutation_and_read_only_demo_scope(administrators, capsys):
    from app.database import session_scope
    from app.modules.identity import maintenance
    from app.modules.identity.access import can_access_project, has_permission

    assert maintenance.main(["seed-demo"]) == 0
    capsys.readouterr()
    with TestClient(app) as client:
        admin = ready_login(client, "admin_a", BOOTSTRAP[0])
        denied = client.post(
            f"{API}/admin/projects",
            headers={"Origin": "http://other.test"},
            json={"code": "new-proj", "name": "New project", "reason": "integration"},
        )
        assert denied.status_code == 403 and denied.json()["code"] == "origin_denied"
        assert "new-proj" not in {
            item["code"] for item in client.get(f"{API}/admin/projects").json()
        }
        malformed = client.post(
            f"{API}/admin/projects/demo-rd%00/fields",
            json={"code": "owner", "label": "Owner", "sensitivity": "restricted", "reason": "test"},
        )
        assert malformed.status_code == 404
    with psycopg.connect(administrators) as connection:
        accounts = dict(connection.execute("SELECT username, id FROM account").fetchall())
    from uuid import UUID

    with session_scope() as session:
        assert has_permission(session, accounts["eval_1"], "start_evaluation")
        assert not can_access_project(session, accounts["eval_1"], "demo-rd")
        assert not has_permission(session, UUID(admin["id"]), "manage_budget")
        assert can_access_project(session, accounts["viewer_rd"], "demo-rd")
        assert not can_access_project(session, accounts["viewer_rd"], "demo-rd", write=True)


def test_cookie_switch_cannot_apply_mutation_under_stale_account(administrators):
    with TestClient(app) as a, TestClient(app) as b:
        admin_a = ready_login(a, "admin_a", BOOTSTRAP[0])
        admin_b = ready_login(b, "admin_b", BOOTSTRAP[1])
        previous = {"Origin": "http://testserver", "X-CXO-Account": admin_a["id"]}
        request = {"code": "verified", "name": "Verified", "reason": "test"}
        wrong_owner = b.post(f"{API}/admin/projects", headers=previous, json=request)
        assert wrong_owner.status_code == 409 and wrong_owner.json()["code"] == "session_changed"
        assert b.get(f"{API}/admin/projects").json() == []
        assert b.post(f"{API}/auth/logout", headers=previous).status_code == 409
        assert b.get(f"{API}/auth/me").json()["id"] == admin_b["id"]
        actual = {"Origin": "http://testserver", "X-CXO-Account": admin_b["id"]}
        assert b.post(f"{API}/admin/projects", headers=actual, json=request).status_code == 201
