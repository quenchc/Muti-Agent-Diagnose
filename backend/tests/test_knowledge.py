import os
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from test_resources import API
from test_resources import workbench as resource_workbench  # noqa: F401

from app.main import app
from app.modules.operations.schema import SchemaStatus

ADMIN = f"{API}/admin/knowledge"


def test_knowledge_import_requires_a_session(monkeypatch):
    monkeypatch.setattr("app.main.schema_status", lambda: SchemaStatus("ready", "test", "test"))
    with TestClient(app) as client:
        assert client.post(f"{ADMIN}/batches").status_code == 401


@pytest.mark.parametrize("filename", ["long.txt", "long.md", "long.docx"])
def test_rejects_extracted_text_over_limit_without_truncating(filename):
    from app.modules.knowledge.formats import ParseRejected, inspect_file

    text = "文" * 300_001
    content = BytesIO(text.encode())
    if filename.endswith(".docx"):
        content = BytesIO()
        with ZipFile(content, "w") as archive:
            archive.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
            )
    with pytest.raises(ParseRejected, match="300,000"):
        inspect_file(filename, content, knowledge=False)


@pytest.fixture
def knowledge_workbench(resource_workbench):  # noqa: F811
    from app.database import session_scope
    from app.modules.identity import admin

    actors, ids, path = resource_workbench
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_knowledge", True, None, "test"
        )
    return actors, ids, path


def upload(client, name, data, **params):
    return client.post(
        f"{ADMIN}/batches",
        params={"project_code": "rd1", **params},
        files=[("files", (name, data))],
    )


def test_partial_publication_checks_appendix_and_keeps_drafts_private(knowledge_workbench):
    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.knowledge.queue import process_next
    from app.modules.knowledge.service import published_scope
    from app.modules.resources.models import DocumentVersion

    actors, ids, _ = knowledge_workbench
    assert upload(actors["owner"], "policy.txt", b"draft").status_code == 404
    operator = actors["operator"]
    original = "第一条 里程碑字段定义\n第二条 适用角色见附表二\n附表二 角色明细".encode()
    batch = upload(operator, "policy.txt", original)
    assert batch.status_code == 201, batch.text
    version = batch.json()[0]
    with session_scope() as session:
        original_version = session.get(DocumentVersion, UUID(version["id"]))
        assert str(original_version.document_id) == version["document_id"]
    review_url = f"{ADMIN}/versions/{version['id']}"
    doc_url = f"{API}/documents/{version['document_id']}/versions/1/clauses"
    original_url = doc_url.removesuffix("/clauses") + "/download"
    assert operator.get(original_url).status_code == 404
    assert operator.get(review_url).json()["parse_state"] == "queued"
    assert process_next()
    assert not process_next()
    detail = operator.get(review_url).json()
    assert detail["parse_state"] == "ready"
    first, second, appendix = detail["regions"]
    assert second["references"][0]["target_id"] == appendix["id"]
    assert actors["member"].get(review_url).status_code == 404

    def verify(region, revision):
        response = operator.patch(
            f"{review_url}/regions/{region['id']}",
            json={"revision": revision, "text": region["text"], "targets": {}, "dependencies": []},
        )
        assert response.status_code == 200, response.text
        return response.json()["revision"]

    def change(action, revision, *regions):
        return operator.post(
            f"{review_url}/{action}",
            json={"revision": revision, "region_ids": [region["id"] for region in regions]},
        )

    revision = verify(first, detail["revision"])
    self_target = operator.patch(
        f"{review_url}/regions/{second['id']}",
        json={
            "revision": revision,
            "text": second["text"],
            "targets": {second["references"][0]["id"]: second["id"]},
        },
    )
    assert self_target.status_code == 422
    revision = verify(second, revision)
    assert change("publish", revision, second).status_code == 409
    response = change("publish", revision, first)
    assert response.status_code == 200, response.text
    revision = response.json()["revision"]
    assert [row["text"] for row in actors["member"].get(doc_url).json()] == [first["text"]]
    assert actors["outsider"].get(doc_url).status_code == 404
    assert operator.get(f"{review_url}/original").content == original
    assert actors["member"].get(original_url).status_code == 404
    assert operator.get(f"{API}/documents", params={"q": "policy.txt"}).json() == []
    assert (
        operator.post(
            f"{API}/documents/{version['document_id']}/versions",
            params={"filename": "bypass.txt"},
            content=b"private route",
        ).status_code
        == 404
    )

    revision = verify(appendix, revision)
    response = change("publish", revision, second, appendix)
    assert response.status_code == 200, response.text
    response = change("disable", response.json()["revision"], appendix)
    assert response.status_code == 200, response.text
    assert [row["id"] for row in actors["member"].get(doc_url).json()] == [first["id"]]

    batch = upload(
        operator, "revised.txt", "第一条 新里程碑定义".encode(), document_id=version["document_id"]
    )
    assert batch.status_code == 201, batch.text
    assert batch.json()[0]["version_no"] == 2
    assert process_next()
    review_url = f"{ADMIN}/versions/{batch.json()[0]['id']}"
    detail = operator.get(review_url).json()
    region = detail["regions"][0]
    revision = verify(region, detail["revision"])
    assert change("publish", revision, region).status_code == 200
    assert actors["member"].get(doc_url).status_code == 200
    with session_scope() as session:
        assert [row.version_no for row in session.execute(published_scope(ids["member"]))] == [2]
        assert session.execute(published_scope(ids["outsider"])).all() == []
        admin.set_grant(session, None, ids["member"], "project", "rd1", False, "read", "test")
    assert actors["member"].get(doc_url).status_code == 404


def test_parse_fault_no_result_and_limit_rejection_remain_distinct(knowledge_workbench):
    from app.modules.knowledge.queue import process_next

    actors, _, path = knowledge_workbench
    operator = actors["operator"]
    for filename, content, expected in (
        ("empty.md", b"\n  \n", "no_result"),
        ("too-long.txt", b"x" * 300_001, "rejected"),
        ("missing.txt", b"unavailable", "failed"),
    ):
        response = upload(operator, filename, content)
        assert response.status_code == 201, response.text
        version = response.json()[0]
        if expected == "failed":
            (path / "blobs" / version["sha256"]).unlink()
        assert process_next()
        url = f"{ADMIN}/versions/{version['id']}"
        detail = operator.get(url).json()
        assert detail["parse_state"] == expected
        assert detail["parse_message"]
        assert detail["regions"] == []
        result = operator.post(f"{url}/retry", json={"revision": detail["revision"]})
        if expected in {"failed", "no_result"}:
            assert result.json()["parse_state"] == "queued"
            assert process_next()
        else:
            assert result.status_code == 409


def test_bad_result_and_interrupted_job_do_not_block_later_imports(
    knowledge_workbench, monkeypatch
):
    from app.database import session_scope
    from app.modules.knowledge import queue
    from app.modules.knowledge.models import KnowledgeVersion

    actors, _, _ = knowledge_workbench
    operator = actors["operator"]
    original = queue._parse_version

    def corrupted_result(version, data):
        if data == b"bad storage data":
            return [{"id": "r1", "text": "unwritable\x00"}]
        return original(version, data)

    monkeypatch.setattr(queue, "_parse_version", corrupted_result)
    bad = upload(operator, "bad.txt", b"bad storage data").json()[0]["id"]
    stopped = upload(operator, "stopped.txt", b"interrupted").json()[0]["id"]
    healthy = upload(operator, "healthy.txt", b"remains queued").json()[0]["id"]
    with session_scope() as session:
        abandoned = session.get(KnowledgeVersion, UUID(stopped))
        abandoned.parse_state = "processing"
        abandoned.attempts = 2
    assert queue.process_next()
    assert queue.process_next()
    assert queue.process_next()
    assert not queue.process_next()
    outcomes = [operator.get(f"{ADMIN}/versions/{key}").json() for key in (bad, stopped, healthy)]
    assert [value["parse_state"] for value in outcomes] == ["failed", "failed", "ready"]
    assert "无法保存" in outcomes[0]["parse_message"]
    assert "多次中断" in outcomes[1]["parse_message"]


def test_upload_and_parse_limits_at_their_real_boundaries(knowledge_workbench):
    from pypdfium2 import PdfDocument

    actors, _, _ = knowledge_workbench
    operator = actors["operator"]
    response = operator.post(
        f"{ADMIN}/batches",
        params={"project_code": "rd1"},
        files=[("files", (f"document-{index}.txt", b"sample")) for index in range(51)],
    )
    assert response.status_code == 413, response.text
    with PdfDocument.new() as pdf:
        for _ in range(101):
            pdf.new_page(20, 20).close()
        file = BytesIO()
        pdf.save(file)
        length_101 = file.getvalue()
        for _ in range(200):
            pdf.new_page(20, 20).close()
        file = BytesIO()
        pdf.save(file)
        length_301 = file.getvalue()
    attachment = actors["owner"].post(
        f"{API}/documents",
        params={"project_code": "rd1", "filename": "many.pdf"},
        content=length_101,
    )
    assert attachment.status_code == 422 and "100" in attachment.json()["message"]
    too_many = actors["owner"].post(
        f"{API}/requirements",
        json={
            "project_codes": ["rd1"],
            "fields": {"goal": "附件边界"},
            "attachment_version_ids": [str(uuid4()) for _ in range(11)],
        },
    )
    assert too_many.status_code == 422 and "10 个附件" in too_many.json()["message"]
    accepted = upload(operator, "many.pdf", length_101)
    assert accepted.status_code == 201, accepted.text
    rejected = upload(operator, "too-many.pdf", length_301)
    assert rejected.status_code == 422 and "300" in rejected.json()["message"]
    versions = operator.get(f"{ADMIN}/versions", params={"project_code": "rd1"}).json()
    assert [version["filename"] for version in versions] == ["many.pdf"]


def test_sparse_xlsx_preserves_real_coordinates_and_rejects_out_of_bounds_cells():
    from openpyxl import Workbook

    from app.modules.knowledge.formats import ParseRejected, inspect_file

    workbook = Workbook()
    workbook.active.title = "附表二"
    workbook.active.cell(row=50_000, column=200, value="末列")
    content = BytesIO()
    workbook.save(content)
    parsed = inspect_file("boundary.xlsx", content, knowledge=True, extract=True)
    assert parsed == [
        {"kind": "table", "rows": [["GR50000 末列"]], "location": "附表二", "issues": []}
    ]
    workbook.active.cell(row=50_001, column=200, value="超限")
    content = BytesIO()
    workbook.save(content)
    with pytest.raises(ParseRejected, match="50,000"):
        inspect_file("oversized.xlsx", content, knowledge=False)


def test_csv_grid_and_image_pixels_have_independent_parse_limits():
    from PIL import Image

    from app.modules.knowledge.formats import ParseRejected, inspect_file

    with pytest.raises(ParseRejected, match="200 列"):
        inspect_file("wide.csv", BytesIO(b",".join([b"value"] * 201)), knowledge=False)
    image = BytesIO()
    with Image.new("1", (10_000, 4_001)) as bitmap:
        bitmap.save(image, "PNG")
    with pytest.raises(ParseRejected, match="4,000 万像素"):
        inspect_file("large.png", image, knowledge=False)


def test_duplicate_or_unclear_appendix_requires_manual_resolution():
    from app.modules.knowledge.structure import build_regions

    regions = build_regions(
        [
            {"kind": "text", "text": "第一条 见附表2\n第二条 见附表乙\n第三条 除第六条所列情形外"},
            {"kind": "ocr", "text": "第六条 同意条件", "confidence": 0.79, "pages": [2]},
            {
                "kind": "table",
                "rows": [["附表二", "范围"]],
                "issues": ["nested_header"],
                "pages": [3],
            },
            {"kind": "table", "rows": [["附表二", "其他范围"]], "pages": [4]},
        ]
    )
    assert regions[0]["references"][0]["target_id"] is None
    assert regions[0]["references"][0]["quote"] == "第一条 见附表2"
    assert regions[1]["references"][0]["target_id"] is None
    assert regions[2]["references"][0]["target_id"] == regions[3]["id"]
    assert regions[3]["issues"] == ["low_ocr_confidence"]
    assert regions[4]["issues"] == ["nested_header"]


def test_appendix_reference_targets_the_table_across_an_introduction():
    from app.modules.knowledge.structure import build_regions

    regions = build_regions(
        [
            {"kind": "text", "text": "第二条 见附表二\n附表二 权限\n以下为角色及范围。"},
            {"kind": "table", "rows": [["角色", "范围"]], "issues": ["nested_header"]},
        ]
    )
    assert len(regions) == 2
    assert regions[0]["references"][0]["target_id"] == regions[1]["id"]
    assert regions[1]["issues"] == ["nested_header"]


def test_adjacent_aligned_tables_at_page_break_are_linked_without_repeated_header():
    from app.modules.models.local_parse import _continues_table

    first = {
        "pages": [1],
        "rows": [["角色", "范围"]],
        "bbox": [
            {"l": 40, "r": 500, "t": 610, "b": 795, "coord_origin": "TOPLEFT"},
        ],
    }
    second = {
        "pages": [2],
        "rows": [["审计", "全项目"]],
        "bbox": [
            {"l": 44, "r": 504, "t": 40, "b": 290, "coord_origin": "TOPLEFT"},
        ],
    }
    assert _continues_table(first, second, {1: 800, 2: 800})
    second["bbox"][0]["t"] = 300
    assert not _continues_table(first, second, {1: 800, 2: 800})


@pytest.mark.skipif(
    not os.environ.get("CXO_TEST_KNOWLEDGE_SCAN"),
    reason="requires a local OCR model and scan fixture",
)
def test_scanned_policy_can_publish_independent_clause_before_appendix(knowledge_workbench):
    from app.modules.knowledge.queue import process_next

    actors, _, _ = knowledge_workbench
    operator = actors["operator"]
    original = Path(os.environ["CXO_TEST_KNOWLEDGE_SCAN"]).read_bytes()
    response = upload(operator, "扫描版看板规范.pdf", original)
    assert response.status_code == 201, response.text
    version = response.json()[0]
    assert process_next()
    admin_url = f"{ADMIN}/versions/{version['id']}"
    detail = operator.get(admin_url).json()
    assert detail["parse_state"] == "ready", detail["parse_message"]
    regions = detail["regions"]
    milestone = next(region for region in regions if region["label"] == "第一条")
    access = next(region for region in regions if region["label"] == "第二条")
    appendix = next(region for region in regions if region["label"] == "附表二")
    assert access["references"][0]["target_id"] == appendix["id"], regions
    assert {"cross_page"} <= set(appendix["issues"]), regions
    continuation = next(
        region for region in regions if region["id"] in appendix["parser_dependencies"]
    )
    assert continuation["pages"] == [2]

    def verify(region, revision):
        result = operator.patch(
            f"{admin_url}/regions/{region['id']}",
            json={"revision": revision, "text": region["text"]},
        )
        assert result.status_code == 200, result.text
        return result.json()["revision"]

    def publish(revision, *regions):
        return operator.post(
            f"{admin_url}/publish",
            json={"revision": revision, "region_ids": [region["id"] for region in regions]},
        )

    revision = verify(milestone, detail["revision"])
    revision = verify(access, revision)
    assert publish(revision, access).status_code == 409
    result = publish(revision, milestone)
    assert result.status_code == 200, result.text
    reader_url = f"{API}/documents/{version['document_id']}/versions/1/clauses"
    reader = actors["member"]
    assert [region["label"] for region in reader.get(reader_url).json()] == ["第一条"]
    assert reader.get(f"{reader_url}/{access['id']}").status_code == 404

    revision = verify(appendix, result.json()["revision"])
    assert publish(revision, access, appendix).status_code == 409
    revision = verify(continuation, revision)
    result = publish(revision, access, appendix, continuation)
    assert result.status_code == 200, result.text
    assert reader.get(f"{reader_url}/{access['id']}").json()[0]["dependencies"] == [appendix["id"]]
    assert operator.get(f"{admin_url}/original").content == original
