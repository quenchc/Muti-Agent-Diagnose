import os
from contextlib import ExitStack, contextmanager
from io import BytesIO
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.database import get_engine, session_scope
from app.main import app
from app.modules.identity import admin
from app.modules.operations.db import upgrade_database
from app.modules.operations.schema import SchemaStatus, migration_config

API = "/api/v1"
PASSWORD = "Only-resource-test-2026"
PDF = b"%PDF-1.4\nM02-B3 fixture\n%%EOF"


def test_resource_reads_require_a_session(monkeypatch):
    monkeypatch.setattr("app.main.schema_status", lambda: SchemaStatus("ready", "test", "test"))
    with TestClient(app) as client:
        assert client.get(f"{API}/documents").status_code == 401
        assert client.get(f"{API}/reports/{uuid4()}/versions/1/pdf").status_code == 401


@pytest.fixture
def workbench(monkeypatch, tmp_path):
    with resource_workspace(monkeypatch, tmp_path) as workspace:
        yield workspace


@contextmanager
def resource_workspace(monkeypatch, tmp_path, *, retain=False):
    url = os.environ.get("CXO_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CXO_TEST_DATABASE_URL is required for resource integration tests")
    schema = f"test_resources_{uuid4().hex}"
    with psycopg.connect(url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setenv(
        "CXO_DATABASE_URL", make_conninfo(url, options=f"-c search_path={schema},public")
    )
    monkeypatch.setenv("CXO_DATA_PATH", str(tmp_path))
    try:
        upgrade_database(get_engine(), migration_config())
        with session_scope() as session:
            for project in ("rd1", "prod1"):
                admin.create_project(session, None, project, project, "isolated resources")
            ids = {}
            for name in ("owner", "member", "outsider", "reviewer", "operator"):
                account = admin.create_account(
                    session,
                    name,
                    PASSWORD,
                    actor=None,
                    action="account.fixture",
                    reason="isolated resources",
                )
                account.must_change_password = False
                ids[name] = account.id
                if name == "operator":
                    admin.set_grant(session, None, account.id, "role", "admin", True, None, "test")
                    continue
                if name == "reviewer":
                    admin.set_grant(
                        session, None, account.id, "role", "data_owner", True, None, "test"
                    )
                project = "prod1" if name == "outsider" else "rd1"
                access = "contribute" if name == "owner" else "read"
                admin.set_grant(session, None, account.id, "project", project, True, access, "test")
        with ExitStack() as clients:
            actors = {}
            for name in ids:
                client = clients.enter_context(TestClient(app))
                response = client.post(
                    f"{API}/auth/login", json={"username": name, "password": PASSWORD}
                )
                assert response.status_code == 200, response.text
                actors[name] = client
            yield actors, ids, tmp_path
    finally:
        get_engine().dispose()
        if not retain:
            with psycopg.connect(url) as connection:
                connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def upload(client, filename="memo.txt", payload=b"private memo", *, document=None):
    path = "/documents" if document is None else f"/documents/{document}/versions"
    response = client.post(
        API + path, params={"project_code": "rd1", "filename": filename}, content=payload
    )
    assert response.status_code == 201, response.text
    return response.json()


def confirm_requirement(client, attachments=()):
    response = client.post(
        f"{API}/requirements",
        json={
            "project_codes": ["rd1"],
            "fields": {"goal": "original requirement"},
            "attachment_version_ids": list(attachments),
        },
    )
    assert response.status_code == 201, response.text
    draft = response.json()
    response = client.post(
        f"{API}/requirements/{draft['requirement_id']}/confirm",
        json={"revision": draft["revision"]},
    )
    assert response.status_code == 201, response.text
    return response.json()


def share(client, kind, resource, version, recipient):
    return client.post(
        f"{API}/{kind}/{resource}/shares",
        json={"version_no": version, "recipient_id": str(recipient)},
    )


def publish(ids, requirement, sources, report_id=None, status="complete"):
    from app.modules.resources.service import publish_report
    from app.modules.resources.storage import configured_store

    with session_scope() as session:
        report = publish_report(
            session,
            ids["owner"],
            UUID(requirement["id"]),
            {"summary": "Test report"},
            sources,
            report_id=report_id,
            diagnosis_status=status,
            pdf=PDF,
            store=configured_store(),
        )
        return report.id, report.report_id


def test_private_sources_filter_search_preview_download_and_report_citations(workbench):
    actors, ids, _ = workbench
    owner, member, outsider = (actors[name] for name in ("owner", "member", "outsider"))
    doc = upload(owner, "controlled-note.txt")
    assert (
        upload(owner, "revised.txt", b"new content", document=doc["document_id"])["version_no"] == 2
    )
    root = f"{API}/documents/{doc['document_id']}/versions"
    search = f"{API}/documents?q=controlled-note"
    assert [item["id"] for item in owner.get(search).json()] == [doc["id"]]
    for client in (member, outsider, actors["operator"]):
        assert client.get(search).json() == []
        assert client.get(f"{root}/1").status_code == 404
        assert client.get(f"{root}/1/download").status_code == 404
    file = owner.get(f"{root}/1/download")
    assert file.content == b"private memo"
    assert file.headers["x-content-type-options"] == "nosniff"
    assert "controlled-note.txt" in file.headers["content-disposition"]

    requirement = confirm_requirement(owner)
    _, report = publish(ids, requirement, [(UUID(doc["id"]), None)])
    versions = f"{API}/reports/{report}/versions/1"
    citation = owner.get(versions).json()["citations"][0]
    assert share(owner, "reports", report, 1, ids["member"]).status_code == 201
    for path in (versions, f"{versions}/pdf", f"{API}/citations/{citation}"):
        assert member.get(path).status_code == 404
    assert share(owner, "documents", doc["document_id"], 1, ids["outsider"]).status_code == 404
    permission = share(owner, "documents", doc["document_id"], 1, ids["member"])
    assert permission.status_code == 201, permission.text
    assert member.get(f"{root}/1/download").content == b"private memo"
    assert member.get(f"{root}/2").status_code == 404
    assert member.get(f"{versions}/pdf").content == PDF
    assert member.get(f"{API}/citations/{citation}/original").content == b"private memo"
    assert outsider.get(f"{versions}/pdf").status_code == 404
    base = f"{API}/documents/{doc['document_id']}/shares/{permission.json()['id']}"
    assert owner.delete(base, params={"reason": "withdrawn evidence"}).status_code == 204
    assert member.get(f"{API}/citations/{citation}/original").status_code == 404
    assert member.get(f"{versions}/pdf").status_code == 404


def test_report_shares_pin_versions_and_project_revocation_does_not_resurrect_them(workbench):
    actors, ids, _ = workbench
    owner, member = actors["owner"], actors["member"]
    requirement = confirm_requirement(owner)
    _, report = publish(ids, requirement, [])
    first = share(owner, "reports", report, 1, ids["member"])
    assert first.status_code == 201
    assert share(owner, "reports", report, 1, ids["member"]).json()["id"] == first.json()["id"]
    publish(ids, requirement, [], report_id=report, status="incomplete")
    root = f"{API}/reports/{report}"
    assert member.get(f"{root}/versions/1").json()["diagnosis_status"] == "complete"
    assert member.get(f"{root}/versions/2").status_code == 404
    assert share(owner, "reports", report, 2, ids["member"]).status_code == 201
    assert member.get(f"{root}/versions/2").json()["diagnosis_status"] == "incomplete"
    assert member.delete(f"{root}/shares/{first.json()['id']}").status_code == 404
    payload = {
        "account_id": str(ids["member"]),
        "kind": "project",
        "value": "rd1",
        "reason": "transfer",
    }
    for enabled in (False, True):
        change = {**payload, "enabled": enabled}
        if enabled:
            change["access"] = "read"
        assert actors["operator"].post(f"{API}/admin/grants", json=change).status_code == 204
        assert member.get(f"{root}/versions/1").status_code == 404
        assert member.get(f"{root}/versions/2/pdf").status_code == 404
    history = owner.get(f"{root}/shares").json()
    assert len(history) == 2 and all(item["revoked_at"] for item in history)
    assert share(owner, "reports", report, 1, ids["member"]).status_code == 201
    assert member.get(f"{root}/versions/1/pdf").content == PDF
    assert member.get(f"{root}/versions/2").status_code == 404


def test_confirmed_drafts_pin_versions_and_review_material_is_minimal(workbench):
    from app.modules.resources.reviews import create_review

    actors, ids, _ = workbench
    owner, reviewer = actors["owner"], actors["reviewer"]
    attached = upload(owner, "necessary.txt")
    excluded = upload(owner, "conversation-export.txt", b"out-of-scope")
    req = confirm_requirement(owner, [attached["id"], excluded["id"]])
    endpoint = f"{API}/requirements/{req['requirement_id']}"
    draft = owner.get(f"{endpoint}/draft").json()
    body = {
        "revision": draft["revision"],
        "project_codes": ["rd1"],
        "fields": {"goal": "revision two"},
        "attachment_version_ids": [attached["id"]],
    }
    assert owner.patch(f"{endpoint}/draft", json=body).status_code == 200
    assert owner.patch(f"{endpoint}/draft", json=body).status_code == 409
    assert owner.post(f"{endpoint}/confirm", json={"revision": body["revision"]}).status_code == 409
    _, report = publish(ids, req, [(UUID(attached["id"]), None)])
    report_version_id = owner.get(f"{API}/reports/{report}/versions/1").json()["id"]
    with session_scope() as session:
        assignments = create_review(
            session,
            ids["owner"],
            UUID(report_version_id),
            {"data_owner": [UUID(attached["id"])]},
        )
        item = assignments["data_owner"]
    route = f"{API}/reviews/{item}/materials"
    assert [entry["id"] for entry in reviewer.get(route).json()["materials"]] == [attached["id"]]
    assert reviewer.get(f"{route}/{attached['id']}/download").content == b"private memo"
    assert reviewer.get(f"{route}/{excluded['id']}/download").status_code == 404
    assert (
        reviewer.get(f"{API}/documents/{attached['document_id']}/versions/1/download").status_code
        == 404
    )
    assert reviewer.get(f"{endpoint}/versions/1").status_code == 404
    assert reviewer.get(f"{API}/reports/{report}/versions/1").status_code == 404
    assert actors["member"].get(route).status_code == 404
    original = owner.get(f"{endpoint}/versions/1").json()
    assert original["fields"] == {"goal": "original requirement"}
    assert set(original["attachment_version_ids"]) == {attached["id"], excluded["id"]}
    response = owner.post(f"{endpoint}/confirm", json={"revision": body["revision"] + 1})
    assert response.json()["version_no"] == 2
    assert owner.get(f"{endpoint}/versions/1").json() == original


def test_field_scoped_source_rights_stay_current_for_reports(workbench):
    from app.modules.resources.service import create_document
    from app.modules.resources.storage import configured_store

    actors, ids, _ = workbench
    owner, member = actors["owner"], actors["member"]
    field = actors["operator"].post(
        f"{API}/admin/projects/rd1/fields",
        json={
            "code": "owner-code",
            "label": "Owner",
            "sensitivity": "restricted",
            "reason": "test",
        },
    )
    source_id = None
    with session_scope() as session:
        doc = create_document(
            session,
            ids["owner"],
            "rd1",
            "dictionary.txt",
            BytesIO(b"AB-001"),
            configured_store(),
            visibility="project",
        )
        source_id = doc.id
    for account in ("owner",):
        grant = {
            "account_id": str(ids[account]),
            "kind": "field",
            "value": field.json()["id"],
            "enabled": True,
            "reason": "source authority",
        }
        assert actors["operator"].post(f"{API}/admin/grants", json=grant).status_code == 204
    req = confirm_requirement(owner)
    _, report = publish(ids, req, [(source_id, "owner-code")])
    assert share(owner, "reports", report, 1, ids["member"]).status_code == 201
    path = f"{API}/reports/{report}/versions/1"
    assert member.get(path).status_code == 404
    grant["account_id"] = str(ids["member"])
    assert actors["operator"].post(f"{API}/admin/grants", json=grant).status_code == 204
    assert member.get(path).status_code == 200
    grant["enabled"] = False
    assert actors["operator"].post(f"{API}/admin/grants", json=grant).status_code == 204
    assert member.get(f"{path}/pdf").status_code == 404


def test_current_project_access_is_required_for_cross_project_evidence(workbench):
    from app.modules.resources.service import create_document
    from app.modules.resources.storage import configured_store

    actors, ids, _ = workbench
    owner, member, operator = (actors[name] for name in ("owner", "member", "operator"))

    def project_grant(account, enabled, level=None):
        payload = {
            "account_id": str(ids[account]),
            "kind": "project",
            "value": "prod1",
            "enabled": enabled,
            "reason": "cross-project source",
        }
        if level:
            payload["access"] = level
        assert operator.post(f"{API}/admin/grants", json=payload).status_code == 204

    project_grant("owner", True, "contribute")
    with session_scope() as session:
        source = create_document(
            session,
            ids["owner"],
            "prod1",
            "prod.txt",
            BytesIO(b"production"),
            configured_store(),
            visibility="project",
        ).id
    requirement = confirm_requirement(owner)
    _, report = publish(ids, requirement, [(source, None)])
    assert share(owner, "reports", report, 1, ids["member"]).status_code == 201
    path = f"{API}/reports/{report}/versions/1"
    assert member.get(path).status_code == 404
    project_grant("member", True, "read")
    assert member.get(f"{path}/pdf").content == PDF
    project_grant("member", False)
    assert member.get(f"{path}/pdf").status_code == 404


def test_req_share_grants_only_the_confirmed_version(workbench):
    actors, ids, _ = workbench
    owner, member = actors["owner"], actors["member"]
    req = confirm_requirement(owner)
    base = f"{API}/requirements/{req['requirement_id']}"
    assert member.get(f"{base}/versions/1").status_code == 404
    assert share(owner, "requirements", req["requirement_id"], 1, ids["member"]).status_code == 201
    assert member.get(f"{base}/versions/1").json() == req
    assert member.get(f"{base}/draft").status_code == 404
    assert (
        member.patch(
            f"{base}/draft",
            json={"revision": 2, "project_codes": ["rd1"], "fields": {}},
        ).status_code
        == 404
    )


def test_oversize_and_malformed_inputs_do_not_create_files(workbench, monkeypatch):
    from app.modules.resources import service

    actors, _, root = workbench
    owner = actors["owner"]
    monkeypatch.setattr(service, "MAX_FILE_BYTES", 4)
    assert (
        owner.post(
            f"{API}/documents",
            params={"project_code": "rd1", "filename": "oversize.txt"},
            content=b"12345",
        ).status_code
        == 413
    )
    assert (
        owner.post(
            f"{API}/documents",
            params={"project_code": "rd1", "filename": "../invalid.txt"},
            content=b"x",
        ).status_code
        == 422
    )
    assert (
        owner.post(
            f"{API}/documents",
            params={"project_code": "\x00rd1", "filename": "same.txt"},
            content=b"x",
        ).status_code
        == 422
    )
    assert owner.get(f"{API}/documents", params={"q": "\x00"}).status_code == 422
    assert owner.get(f"{API}/documents").json() == []
    assert list(root.iterdir()) == []
