import json
import os
from math import sqrt
from pathlib import Path
from uuid import uuid4

import pytest
from test_knowledge import (
    ADMIN,
    resource_workbench,  # noqa: F401
    upload,
)
from test_knowledge import knowledge_workbench as retrieval_workbench  # noqa: F401
from test_resources import API


def passage(version, number, *, region="r1", section="r1:0", text=None):
    return {
        "id": uuid4(),
        "version_id": version,
        "region_id": region,
        "position": number,
        "text": text or f"片段{number}",
        "locator": {
            "start": number * 20,
            "end": number * 20 + 10,
            "section": section,
            "structured": section is not None,
        },
    }


def test_rrf_adds_both_routes_without_counting_duplicates_twice():
    from app.modules.knowledge.retrieval import fuse

    version = uuid4()
    a, b, c = [passage(version, i) for i in range(3)]
    duplicate_id = {**a, "id": uuid4()}
    ranked = fuse([a, duplicate_id, b], [b, c, a])
    assert [entry["id"] for entry in ranked] == [a["id"], b["id"], c["id"]]
    assert ranked[0]["rrf_score"] == ranked[1]["rrf_score"] == 1 / 61 + 1 / 63
    assert ranked[1]["keyword_rank"] == 3
    assert ranked[2]["keyword_rank"] is None


def test_adjacent_expansion_preserves_parentage_and_does_not_chain():
    from app.modules.knowledge.retrieval import expand, neighbor_positions

    version = uuid4()
    first, adjacent, last = [passage(version, i) for i in range(3)]
    other_section = passage(version, 3, section="r1:72")
    other_version = passage(uuid4(), 1)
    outside = passage(version, 4)
    unknown = passage(version, 8, section=None)
    assert neighbor_positions([first, last, unknown]) == {(version, "r1", 1), (version, "r1", 3)}
    expanded = expand([first, last, unknown], [adjacent, other_section, other_version, outside])
    assert [row["id"] for row in expanded] == [
        first["id"],
        last["id"],
        unknown["id"],
        adjacent["id"],
    ]
    assert expanded[-1]["neighbors_of"] == [first["id"], last["id"]]


def test_budget_consumes_the_jointly_reranked_order_and_counts_the_serialization():
    from app.modules.models.context_budget import choose

    main, exception, feature = "汇总规则", "例外条款", "功能说明"
    count = len
    first = choose([main, exception, feature], count, max_segments=12, max_tokens=10)
    second = choose([main, feature, exception], count, max_segments=12, max_tokens=10)
    assert first == {"indices": [0, 1], "tokens": len(main + "\n\n" + exception)}
    assert second == {"indices": [0, 1], "tokens": len(main + "\n\n" + feature)}
    assert choose([main, "x" * 50, exception], count, 12, 10)["indices"] == [0, 2]
    assert len(choose([main] * 15, count, 12, 8000)["indices"]) == 12


def test_citations_require_a_unique_contiguous_excerpt_within_the_version():
    from app.modules.knowledge.citations import locate

    phrase = "可展示汇总进度。"

    def region(key, body):
        return {"id": key, "text": body, "pages": [], "locations": [], "source": {}}

    one = region("r1", phrase)
    assert locate([one], one, 0, len(phrase))["status"] == "verified"
    two = region("r2", "客户甲的适用条件。" + phrase)
    start = two["text"].index(phrase)
    result = locate([one, two], two, start, start + len(phrase))
    assert result["status"] == "verified" and result["excerpt"] == two["text"]
    unresolved = region("r2", phrase)
    assert locate([one, unresolved], one, 0, len(phrase))["status"] == "needs_verification"
    long = region("r2", "相同" * 160 + "唯一结尾。")
    selected = locate([region("r1", "相同" * 170), long], long, 0, len(long["text"]))
    assert selected["status"] == "verified" and "唯一结尾" in selected["excerpt"]


def test_only_final_context_contributes_to_necessary_fact_recall():
    from app.modules.knowledge.retrieval import coverage

    version = uuid4()
    permission = {
        "id": "permission",
        "version_id": version,
        "region_id": "r1",
        "start": 0,
        "end": 5,
    }
    scope = {"id": "scope", "version_id": version, "region_id": "r2", "start": 0, "end": 5}
    first, second = passage(version, 0), passage(version, 0, region="r2")
    trace = {"keyword": [first, second], "context": [first]}
    metrics = coverage([permission, scope], trace)
    assert metrics["stages"]["keyword"] == ["permission", "scope"]
    assert metrics["context_recall"] == 0.5


def test_format_specific_citations_keep_page_boxes_paragraphs_lines_and_cells():
    from app.modules.knowledge.citations import locate
    from app.modules.knowledge.structure import build_regions

    box = {"l": 1, "t": 2, "r": 20, "b": 12, "coord_origin": "TOPLEFT"}

    def position(filename, raw, text):
        row = build_regions(raw)[0]
        region = row | {"filename": filename, "source": row}
        start = row["text"].index(text)
        return locate([region], region, start, start + len(text))["location"]

    for name, kind in (("map.pdf", "text"), ("scan.pdf", "ocr"), ("scan.png", "ocr")):
        found = position(
            name,
            [
                {
                    "kind": kind,
                    "text": "允许查看汇总",
                    "pages": [3],
                    "bbox": [box],
                    "confidence": 0.99,
                }
            ],
            "查看汇总",
        )
        assert found["areas"] == [{"page": 3, "coordinates": box, "kind": kind}]
    assert position("notes.md", [{"kind": "text", "text": "说明\n\n仅限客户甲"}], "仅限客户") == {
        "kind": "text",
        "lines": [3, 3],
    }
    assert position(
        "rules.docx", [{"kind": "text", "text": "附件范围", "location": "第 8 段"}], "范围"
    ) == {"kind": "docx", "paragraphs": [8, 8]}
    assert (
        position(
            "list.csv",
            [{"kind": "table", "rows": [["", "客户甲"], ["客户乙", ""]], "location": "CSV"}],
            "客户甲\n客户乙",
        )["cells"]
        == "A1:B2"
    )
    assert position(
        "list.xlsx", [{"kind": "table", "rows": [["GR50000 客户甲"]], "location": "客户"}], "客户甲"
    ) == {"kind": "spreadsheet", "sheet": "客户", "cells": "GR50000:GR50000"}


def _published(editor, filename, text, process_next, **kwargs):
    upload_result = upload(editor, filename, text.encode(), **kwargs)
    assert upload_result.status_code == 201, upload_result.text
    version = upload_result.json()[0]
    assert process_next()
    url = f"{ADMIN}/versions/{version['id']}"
    detail = editor.get(url).json()
    regions = detail["regions"]
    revision = detail["revision"]
    for row in regions:
        check = editor.patch(f"{url}/regions/{row['id']}", json={"revision": revision})
        assert check.status_code == 200, check.text
        revision = check.json()["revision"]
    publication = editor.post(
        f"{url}/publish", json={"revision": revision, "region_ids": [row["id"] for row in regions]}
    )
    assert publication.status_code == 200, publication.text
    return version, regions, publication.json()["revision"]


def _stub_models(monkeypatch):
    from app.modules.knowledge import index, pipeline, search
    from app.modules.models.context_budget import SEPARATOR, choose

    def embeddings(texts):
        return [[1 / sqrt(2), 1 / sqrt(2)] + [0.0] * 1022 for _ in texts]

    def rerank(_query, passages):
        return [1 / (i + 1) for i in range(len(passages))], {"model": "stub"}

    def budget(fragments, segments, tokens):
        result = choose(fragments, len, segments, tokens)
        return result | {
            "tokenizer": "stub",
            "text": SEPARATOR.join(fragments[i] for i in result["indices"]),
        }

    monkeypatch.setattr(index, "embed", embeddings)
    monkeypatch.setattr(search, "embed", embeddings)
    monkeypatch.setattr(pipeline, "rerank", rerank)
    monkeypatch.setattr(pipeline, "budget", budget)


def test_retrieval_returns_a_versioned_clause_reader_and_rechecks_its_access(
    retrieval_workbench,  # noqa: F811
    monkeypatch,
):
    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next

    _stub_models(monkeypatch)
    actors, ids, _ = retrieval_workbench
    editor, reader, outsider = (actors[key] for key in ("operator", "member", "outsider"))
    version, regions, _ = _published(
        editor,
        "dashboard.md",
        "第一条 可以展示项目汇总进度，适用范围见附表二。\n附表二 仅限客户甲。",
        process_next,
    )
    run_pending()
    response = reader.post(f"{API}/knowledge/retrieve", json={"query": "汇总进度适用于哪个客户？"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["state"] == "ready" and len(result["context"]) == 2
    assert result["input_tokens"] == len(result["context_text"])
    assert result["trace"]["fused"][0]["rrf_score"] > 0
    evidence = next(
        row["citation"] for row in result["context"] if row["region_id"] == regions[0]["id"]
    )
    assert evidence["status"] == "verified" and evidence["version_id"] == version["id"]
    path = evidence["read_url"]
    read = reader.get(path)
    assert read.status_code == 200 and "项目汇总进度" in read.json()["text"]
    reference = read.json()["references"][0]["read_url"]
    assert "仅限客户甲" in reader.get(reference).json()["text"]
    assert outsider.get(path).status_code == 404
    assert reader.get(path.split("/clauses")[0] + "/download").status_code == 404

    _published(
        editor,
        "new.md",
        "第一条 修订：只提供批次对照。",
        process_next,
        document_id=version["document_id"],
    )
    assert "项目汇总进度" in reader.get(path).json()["text"]
    with session_scope() as session:
        admin.set_grant(session, None, ids["member"], "project", "rd1", False, "read", "test")
    assert reader.get(path).status_code == reader.get(reference).status_code == 404


@pytest.mark.skipif(
    not os.environ.get("CXO_TEST_M04_B3_REAL"), reason="requires the local GPU reranker"
)
def test_real_development_subset_compares_neighbors_on_and_off(
    retrieval_workbench,  # noqa: F811
):
    from sqlalchemy import func, select

    from app.database import session_scope
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.index_models import KnowledgeChunk
    from app.modules.knowledge.queue import process_next
    from tools.m04_b3 import compare

    actors, _, _ = retrieval_workbench
    editor, reader = actors["operator"], actors["member"]
    permission = "允许展示项目汇总进度。"
    scope = "适用对象仅限经登记的客户甲和客户乙。"
    review = "对外展示前须保留主管复核记录。"
    guide = (
        "# 跨项目进度看板\n## 操作规则\n"
        f"DASH-SUMMARY：{permission} DASH-SUMMARY 是经核实的展现口径。"
        + "按月汇总，保留导出时间和负责人。" * 32
        + "\n"
        + scope
        + "名录按企业编号登记，变更须经流程确认。" * 26
    )
    primary, primary_regions, _ = _published(editor, "reviewed-dashboard.md", guide, process_next)
    policy, policy_regions, _ = _published(
        editor,
        "reviewed-approval.md",
        "# 展示审批\nDASH-SUMMARY 项目汇总进度涉及客户范围。" + review,
        process_next,
    )
    decoys = "# 模拟资料复核事项\n" + "\n".join(
        f"## 场景 {i:02d}\nDASH-SUMMARY 汇总进度、客户范围和复核记录待确认。"
        f"第 {i:02d} 组仅记录改版提案，审批未生效，不作为授权依据。"
        for i in range(1, 36)
    )
    _published(editor, "draft-scenarios.md", decoys, process_next)

    for _ in range(10):
        run_pending()
        with session_scope() as session:
            pending = session.scalar(
                select(func.count())
                .select_from(KnowledgeChunk)
                .where(KnowledgeChunk.embedding.is_(None))
            )
        if not pending:
            break
    assert pending == 0, "real BGE-M3 did not fill the development index"

    def fact(key, version, regions, quote):
        region = next(row for row in regions if quote in row["text"])
        start = region["text"].index(quote)
        return {
            "id": key,
            "version_id": version["id"],
            "region_id": region["id"],
            "start": start,
            "end": start + len(quote),
            "quote": quote,
            "sha256": version["sha256"],
            "version_no": version["version_no"],
        }

    principal = fact("summary_allowed", primary, primary_regions, permission)
    limitation = fact("customer_scope", primary, primary_regions, scope)
    approval = fact("review_record", policy, policy_regions, review)
    cases = [
        {
            "id": "exact-identifier",
            "query": {
                "query": "DASH-SUMMARY 允许展示汇总进度吗？适用哪些客户？",
                "max_segments": 4,
                "max_tokens": 1400,
            },
            "facts": [principal, limitation],
        },
        {
            "id": "paraphrase",
            "query": {
                "query": "跨项目看板是否可以汇报整体进展？限定给谁使用？",
                "max_segments": 4,
                "max_tokens": 1400,
            },
            "facts": [principal, limitation],
        },
        {
            "id": "approval-budget",
            "query": {
                "query": "DASH-SUMMARY 汇总进度、客户范围和复核记录分别怎么规定？",
                "max_segments": 2,
                "max_tokens": 1400,
            },
            "facts": [principal, limitation, approval],
        },
    ]

    def retrieve(query):
        response = reader.post(f"{API}/knowledge/retrieve", json=query)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["reranker"]["device"] == "cuda:0"
        assert 0 < result["input_tokens"] <= query["max_tokens"]
        assert all(len(item["citation"]["excerpt"]) <= 300 for item in result["context"])
        for item in result["context"]:
            citation = reader.get(item["citation"]["read_url"])
            assert citation.status_code == 200
            stored = citation.json()["citation"]
            assert stored["excerpt"] in citation.json()["text"]
        return result

    measured = compare(retrieve, cases)
    assert len(measured) == 3 and all(row["off"]["metrics"]["required"] >= 2 for row in measured)
    path = Path(os.environ["CXO_RUN_DIR"]) / "results/m04-b3/development-comparison.json"
    path.write_text(json.dumps(measured, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
