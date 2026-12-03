import os
from io import BytesIO
from math import sqrt
from zipfile import ZipFile

from test_knowledge import (
    ADMIN,
    resource_workbench,  # noqa: F401
    upload,
)
from test_knowledge import knowledge_workbench as index_workbench  # noqa: F401
from test_resources import API


def test_structured_and_unreliable_chunks_preserve_verified_text_offsets():
    from app.modules.knowledge.chunking import split_version

    first = {
        "id": "r1",
        "kind": "text",
        "text": "# 项目管理手册\n## 里程碑管理\n" + "甲" * 410 + "\n\n" + "乙" * 410,
        "pages": [2],
        "locations": [],
    }
    first["source"] = {"parts": [], "text": first["text"]}
    children = split_version([first])["r1"]
    assert len(children) == 3
    assert children[1].headings == ("项目管理手册", "里程碑管理")
    assert children[1].structured and children[2].structured
    assert children[1].section == children[2].section
    for chunk in children:
        assert chunk.text == first["text"][chunk.start : chunk.end]
        assert len(chunk.text) <= 800 and chunk.pages == (2,)

    confused = {**first, "text": "第九条 错序\n" + "甲" * 810 + "\n第二条 回退"}
    assert all(not chunk.structured for chunk in split_version([confused])["r1"])
    english = {**first, "text": "\n\n".join(["word " * 350, "term " * 200])}
    assert len(split_version([english])["r1"]) == 2


def test_jieba_lexemes_keep_identifiers_whole_and_controlled_terms():
    from app.modules.knowledge.tokenizer import lexemes, surface_matches, token

    terms = lexemes("里程碑负责人 milestone_owner SYS-02.v1 PM", extra=["里程碑负责人"])
    assert token("里程碑负责人") in terms
    assert token("milestone_owner") in terms and token("owner") not in terms
    assert token("SYS-02.v1") in terms and token("sys") not in terms
    assert token("pm") in terms
    assert not surface_matches("版本 PM_SYS.v1", "PM")
    assert surface_matches("字段 PM.", "PM")
    assert token("_owner__id") in lexemes("_owner__id")
    assert token("owner__id") not in lexemes("_owner__id")


def test_chunking_handles_broken_numbering_hidden_sections_and_corrected_pages():
    from app.modules.knowledge.chunking import split_version

    start = {
        "id": "r1",
        "kind": "text",
        "position": 0,
        "text": "第一章 已发布",
        "pages": [1],
        "locations": [],
    }
    end = {**start, "id": "r3", "position": 2, "text": "第三条 内容"}
    chunks = split_version([start, end])
    assert chunks["r3"][0].headings == ("第三条 内容",)
    malformed = {**end, "text": "Article " + "1" * 5000}
    assert not split_version([malformed])["r3"][0].structured
    hard_boundary = {**end, "text": "甲" * 795 + "milestone_owner"}
    assert split_version([hard_boundary])["r3"][-1].text == "milestone_owner"

    line1, line2 = "错误" + "甲" * 790, "保持" + "乙" * 790
    corrected = {
        **end,
        "text": line1.replace("错误", "核实") + "\n" + line2,
        "pages": [3, 4],
        "source": {
            "text": line1 + "\n" + line2,
            "parts": [
                {"text": line1, "pages": [3], "location": None},
                {"text": line2, "pages": [4], "location": None},
            ],
        },
    }
    parts = split_version([corrected])["r3"]
    assert parts[0].pages == (3, 4) and not parts[0].precise
    assert parts[1].pages == (4,) and parts[1].precise


def test_docx_heading_styles_split_without_changing_the_published_excerpt():
    from app.modules.knowledge.chunking import split_version
    from app.modules.knowledge.formats import inspect_file
    from app.modules.knowledge.structure import build_regions

    docx = BytesIO()
    with ZipFile(docx, "w") as archive:
        archive.writestr(
            "word/document.xml",
            """
          <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
            <w:body>
              <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>操作手册</w:t></w:r></w:p>
              <w:p><w:pPr><w:outlineLvl w:val="1"/></w:pPr><w:r><w:t>项目视图</w:t></w:r></w:p>
              <w:p><w:r><w:t>显示已获授权的项目。</w:t></w:r></w:p>
            </w:body>
          </w:document>
        """,
        )
    region = build_regions(inspect_file("manual.docx", docx, knowledge=True, extract=True))[0]
    chunks = split_version([{**region, "source": region}])[region["id"]]
    assert chunks[1].headings == ("操作手册", "项目视图")
    assert chunks[1].text == "项目视图\n显示已获授权的项目。"
    assert chunks[1].locations == ("第 2 段", "第 3 段") and chunks[1].precise


def test_dual_index_and_term_clarification_follow_current_source_scope(
    index_workbench,  # noqa: F811
    monkeypatch,
):
    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.knowledge import index, search
    from app.modules.knowledge.queue import process_next
    from tools.m04_b2 import starter_glossary

    actors, ids, _ = index_workbench
    editor, member, owner = (actors[name] for name in ("operator", "member", "owner"))
    with session_scope() as session:
        for name in ("operator", "owner"):
            admin.set_grant(
                session, None, ids[name], "project", "prod1", True, "contribute", "test"
            )

    def fake_embed(texts):
        return [[1 / sqrt(2), 1 / sqrt(2)] + [0.0] * 1022 for _ in texts]

    if not os.environ.get("CXO_TEST_KNOWLEDGE_EMBED"):
        monkeypatch.setattr(index, "embed", fake_embed)
        monkeypatch.setattr(search, "embed", fake_embed)

    def publish(project, system, text, terms):
        response = upload(
            editor, system + ".md", text.encode(), project_code=project, system_code=system
        )
        assert response.status_code == 201, response.text
        version = response.json()[0]
        assert process_next()
        url = f"{ADMIN}/versions/{version['id']}"
        detail = editor.get(url).json()
        region = detail["regions"][0]
        verified = editor.patch(
            f"{url}/regions/{region['id']}", json={"revision": detail["revision"]}
        )
        published = editor.post(
            f"{url}/publish",
            json={"revision": verified.json()["revision"], "region_ids": [region["id"]]},
        )
        assert published.status_code == 200, published.text
        for term in terms:
            result = editor.post(f"{url}/terms", json={"region_id": region["id"], **term})
            assert result.status_code == 201, result.text
        return version, region, published.json()["revision"]

    project_source, production_source = starter_glossary()
    project, project_region, _ = publish(
        "rd1",
        project_source["system_code"],
        project_source["body"] + "系统编号 PRJ-SYS.v1。",
        project_source["terms"],
    )
    other, other_region, other_rev = publish(
        "prod1",
        production_source["system_code"],
        production_source["body"],
        production_source["terms"],
    )
    index.run_pending()
    index.run_pending()

    def candidates(client, query, **params):
        response = client.post(f"{API}/knowledge/search", json={"query": query, **params})
        assert response.status_code == 200, response.text
        return response.json()

    alias = candidates(member, "里程碑负责人", channel="keyword")
    exact = candidates(member, "milestone_owner", channel="keyword")
    assert alias["keyword"][0]["id"] == exact["keyword"][0]["id"]
    assert exact["keyword"][0]["version_id"] == project["id"]
    assert candidates(member, "PRJ-SYS.v1", channel="keyword")["keyword"]
    assert not candidates(member, "PRJ-SYS", channel="keyword")["keyword"]
    multiple = candidates(owner, "PM 是谁负责的？")
    assert multiple["state"] == "needs_clarification" and not multiple["keyword"]
    assert {option["system_code"] for option in multiple["options"]} == {
        "project-system",
        "prod-system",
    }
    chosen = candidates(owner, "PM 是谁负责的？", system_code="prod-system")
    assert chosen["keyword"][0]["version_id"] == other["id"]
    assert chosen["vector"][0]["version_id"] == other["id"]
    context = candidates(owner, "PM 是谁负责的？", context_system_code="project-system")
    assert context["keyword"][0]["version_id"] == project["id"]
    private = candidates(member, "PM 是谁负责的？")
    assert private["state"] == "candidates" and "生产" not in str(private)
    disabled = editor.post(
        f"{ADMIN}/versions/{other['id']}/disable",
        json={"revision": other_rev, "region_ids": [other_region["id"]]},
    )
    assert disabled.status_code == 200
    after = candidates(owner, "PM 是谁负责的？")
    assert (
        after["state"] == "candidates" and after["vector"][0]["region_id"] == project_region["id"]
    )
    assert all(row["version_id"] != other["id"] for row in after["vector"] + after["keyword"])

    reused_code, _, _ = publish(
        "prod1",
        "project-system",
        production_source["body"],
        production_source["terms"],
    )
    index.run_pending()
    project_options = candidates(owner, "PM. 谁负责？", system_code="project-system")
    assert project_options["state"] == "needs_clarification"
    assert {option["project_code"] for option in project_options["options"]} == {"rd1", "prod1"}
    selected = candidates(
        owner,
        "PM. 谁负责？",
        system_code="project-system",
        project_codes=["prod1"],
        channel="keyword",
    )
    assert selected["keyword"][0]["version_id"] == reused_code["id"]


def test_stale_headings_and_field_restricted_sources_are_excluded(
    index_workbench,  # noqa: F811
    monkeypatch,
):
    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.identity.models import Account
    from app.modules.knowledge import index
    from app.modules.knowledge.queue import process_next
    from app.modules.knowledge.vectors import VectorUnavailable

    actors, ids, _ = index_workbench
    editor, member = actors["operator"], actors["member"]
    with session_scope() as session:
        field = admin.create_field(
            session,
            session.get(Account, ids["operator"]),
            "rd1",
            "owner_ref",
            "负责人",
            "restricted",
            "索引授权复验",
        )
        field_id = str(field.id)
        for account in ("operator", "member"):
            admin.set_grant(session, None, ids[account], "field", field_id, True, None, "测试")

    def unavailable(_texts):
        raise VectorUnavailable("offline")

    monkeypatch.setattr(index, "embed", unavailable)
    original = "# 项目只读标题\n机密标题独有项。\n第一条 公开定义\nSCOPE-ID 对应里程碑。"
    response = upload(editor, "scoped.md", original.encode(), required_fields="owner_ref")
    assert response.status_code == 201, response.text
    version = response.json()[0]
    assert process_next()
    url = f"{ADMIN}/versions/{version['id']}"
    detail = editor.get(url).json()
    head, child = detail["regions"]
    revision = detail["revision"]
    for region in (head, child):
        verified = editor.patch(f"{url}/regions/{region['id']}", json={"revision": revision})
        assert verified.status_code == 200, verified.text
        revision = verified.json()["revision"]
    published = editor.post(
        f"{url}/publish", json={"revision": revision, "region_ids": [head["id"], child["id"]]}
    )
    assert published.status_code == 200, published.text
    index.run_pending()

    def match():
        response = member.post(f"{API}/knowledge/search", json={"query": "SCOPE-ID"})
        assert response.status_code == 200, response.text
        return response.json()

    found = match()
    assert found["keyword"][0]["locator"]["headings"] == ["项目只读标题", "第一条 公开定义"]
    assert found["vector_status"] == "indexing" and found["vector"] == []
    stopped = editor.post(
        f"{url}/disable",
        json={"revision": published.json()["revision"], "region_ids": [head["id"]]},
    )
    assert stopped.status_code == 200, stopped.text
    assert match()["keyword"] == []
    index.run_pending()
    assert match()["keyword"][0]["locator"]["headings"] == ["第一条 公开定义"]

    with session_scope() as session:
        admin.set_grant(session, None, ids["member"], "field", field_id, False, None, "测试")
    assert match()["keyword"] == []
    doc = f"{API}/documents/{version['document_id']}/versions/1/clauses"
    assert member.get(doc).status_code == 404
