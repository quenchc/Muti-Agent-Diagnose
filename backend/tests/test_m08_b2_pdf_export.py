from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pypdfium2 as pdfium
from sqlalchemy import select, text
from test_m08_b1_web_report import _confirm_requirement_version, _seed_partial_knowledge_doc
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.modules.diagnosis import versioning
from app.modules.diagnosis.fit_types import CandidateSources, FitEvidence, FitFact, FitScope
from app.modules.diagnosis.solution_fit import assess
from app.modules.governance.review_service import (
    SubmitOpinionRequest,
    TriggerInput,
    start_review_for_report,
    submit_opinion,
)
from app.modules.identity import admin
from app.modules.identity.models import Account
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeRegion, KnowledgeVersion
from app.modules.reports.export_service import cleanup_stale_pdf_cache
from app.modules.reports.models import ReportPdfCache
from app.modules.resources import service as resources
from app.modules.resources.models import (
    KNOWLEDGE_VISIBILITY,
    Document,
    DocumentVersion,
    FileBlob,
    ReviewItem,
)


def _extract_pdf_pages(pdf_bytes: bytes) -> list[str]:
    assert pdf_bytes.startswith(b"%PDF-")
    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        pages = []
        for index in range(len(doc)):
            page = doc[index]
            textpage = page.get_textpage()
            try:
                raw = textpage.get_text_range()
                pages.append(raw.replace("\ufffe", "-"))
            finally:
                textpage.close()
                page.close()
        return pages
    finally:
        doc.close()


def _unwrap_text(text_val: str) -> str:
    return text_val.replace("\r\n", "").replace("\n", "")


def _seed_single_clause_doc(
    session,
    *,
    owner_id: UUID,
    project_code: str = "rd1",
    filename: str = "appendix-doc.pdf",
    clause_text: str = "附表二：受控权限明细表，仅限项目经理查看汇总进度。",
    required_fields: list[str] | None = None,
    page_no: int = 2,
    extra_clauses: list[tuple[str, str, int]] | None = None,
) -> dict:
    blob_digest = uuid4().hex + uuid4().hex
    session.add(FileBlob(digest=blob_digest, byte_size=128))
    session.flush()
    doc = Document(owner_id=owner_id, project_code=project_code)
    session.add(doc)
    session.flush()
    kd = KnowledgeDocument(id=doc.id, current_version_no=None)
    session.add(kd)
    session.flush()
    doc_ver = DocumentVersion(
        document_id=doc.id,
        version_no=1,
        filename=filename,
        media_type="application/pdf",
        blob_digest=blob_digest,
        visibility=KNOWLEDGE_VISIBILITY,
        required_fields=list(required_fields or []),
    )
    session.add(doc_ver)
    session.flush()
    kd.current_version_no = 1
    kv = KnowledgeVersion(
        id=doc_ver.id,
        batch_id=uuid4(),
        imported_by=owner_id,
        system_code="pms",
        parse_state="ready",
    )
    session.add(kv)
    session.flush()
    now = datetime.now(UTC)
    items = extra_clauses or [("r1", clause_text, page_no)]
    for pos, (rid, text_val, pno) in enumerate(items, start=1):
        session.add(
            KnowledgeRegion(
                version_id=doc_ver.id,
                id=rid,
                position=pos,
                source={
                    "id": rid,
                    "kind": "text",
                    "label": f"条款 {rid}",
                    "text": text_val,
                    "pages": [pno],
                    "bbox": [{"l": 10, "t": 700, "r": 500, "b": 420, "coord_origin": "BOTTOMLEFT"}],
                    "box_pages": [pno],
                },
                verification={
                    "text": text_val,
                    "dependencies": [],
                    "targets": {},
                    "source_origin": "policy",
                },
                published_at=now,
            )
        )
    session.flush()
    return {
        "document_id": doc.id,
        "version_id": doc_ver.id,
        "version_no": 1,
        "filename": filename,
        "text": clause_text,
    }


def _ledger_count() -> int:
    with session_scope() as session:
        return int(session.scalar(text("SELECT count(*) FROM model_call_ledger")) or 0)


def test_ac_p8_04_draft_incomplete_and_pending_review_pdf_status_marks(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner = actors["owner"]

    cases = [
        ("draft", False, "草稿", "未触发人工审核"),
        ("incomplete", False, "诊断未完成", "未触发人工审核"),
        ("complete", True, "待人工审核", "人工审核中"),
    ]

    for diag_status, with_review, expected_page_marker, expected_review_label in cases:
        with session_scope() as session:
            req_ver = _confirm_requirement_version(
                session,
                ids["owner"],
                ["rd1"],
                {"goal": f"状态标注验证：{diag_status}"},
            )
            rep = resources.publish_report(
                session,
                ids["owner"],
                req_ver.id,
                {
                    "summary": f"本版为 {diag_status} 状态快照。",
                    "expert_gaps": {"assets": ["quality：样例数据仍待补充核实"]},
                },
                [],
                diagnosis_status=diag_status,
            )
            if with_review:
                admin.set_grant(
                    session, None, ids["reviewer"], "role", "security_reviewer", True, None, "test"
                )
                start_review_for_report(
                    session,
                    ids["owner"],
                    rep.id,
                    triggers=[
                        TriggerInput(
                            role="security_reviewer",
                            project_codes=["rd1"],
                            reasons=["需安全合规审核确认"],
                        )
                    ],
                    system_initiated=True,
                )
            report_id = rep.report_id

        pdf_resp = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
        assert pdf_resp.status_code == 200, pdf_resp.text
        pages = _extract_pdf_pages(pdf_resp.content)
        assert len(pages) >= 1
        full_text = "\n".join(pages)
        # Every page header must mark the status, report code, version, and page counter
        for idx, page_text in enumerate(pages, start=1):
            assert expected_page_marker in page_text
            assert f"第 {idx} / {len(pages)} 页" in page_text
            assert "报告 V1 / 需求 V1" in page_text
        # Cover preserves missing items, independent review status, and never writes approved
        assert expected_review_label in pages[0]
        assert "样例数据仍待补充核实" in full_text
        assert "诊断完成不代表人工审核通过" in pages[0]
        assert "人工审核已通过" not in full_text


def test_ac_p8_05_cached_approved_pdf_hit_by_new_rule_history_export_and_revocation(
    workbench,  # noqa: F811
):
    actors, ids, _ = workbench
    owner = actors["owner"]

    # 1) Create restricted field, seed policy doc with restricted field, publish & approve Report V1
    with session_scope() as session:
        op_acc = session.get(Account, ids["operator"])
        field_obj = admin.create_field(
            session, op_acc, "rd1", "export_audit_field", "导出受控字段", "restricted", "test"
        )
        admin.set_grant(session, None, ids["owner"], "field", str(field_obj.id), True, None, "test")
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_review_rules", True, None, "test"
        )
        admin.set_grant(
            session, None, ids["operator"], "project", "rd1", True, "contribute", "test"
        )
        admin.set_grant(
            session, None, ids["reviewer"], "role", "security_reviewer", True, None, "test"
        )

        spec = _seed_single_clause_doc(
            session,
            owner_id=ids["operator"],
            filename="approved-policy.pdf",
            clause_text="制度正文：跨项目进度查看须经安全合规审核通过。",
            required_fields=["export_audit_field"],
        )
        req_ver = _confirm_requirement_version(
            session,
            ids["owner"],
            ["rd1"],
            {
                "goal": "审核通过后命中新规则的历史导出与缓存验证",
                "project_codes": ["rd1"],
                "data_categories": ["milestone", "quality"],
                "quality": {
                    "operations": ["copy_detail"],
                    "authoritative_system": "QMS",
                    "unknowns": "",
                    "other": "",
                },
            },
        )
        rep = resources.publish_report(
            session,
            ids["owner"],
            req_ver.id,
            {
                "summary": "V1 原始报告正文结论：按当前口径仅支持汇总查看。",
                "clause_citations": [
                    {
                        "document_id": str(spec["document_id"]),
                        "version_id": str(spec["version_id"]),
                        "version_no": 1,
                        "filename": spec["filename"],
                        "region_id": "r1",
                        "start": 0,
                        "end": 20,
                        "excerpt": spec["text"][:20],
                    }
                ],
            },
            [],
            diagnosis_status="complete",
        )
        task = start_review_for_report(
            session,
            ids["owner"],
            rep.id,
            triggers=[
                TriggerInput(
                    role="security_reviewer",
                    project_codes=["rd1"],
                    reasons=["首版合规复核"],
                )
            ],
            system_initiated=True,
        )
        item = session.query(ReviewItem).filter(ReviewItem.task_id == task.id).one()
        submit_opinion(
            session,
            ids["reviewer"],
            task.id,
            item.id,
            SubmitOpinionRequest(action="approve", comments="V1 经安全合规复核通过。"),
        )
        report_id = rep.report_id
        report_version_id = rep.id
        field_id = field_obj.id

    # 2) Generate and cache PDF while report is approved (cache miss -> cache hit)
    first_export = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert first_export.status_code == 200, first_export.text
    assert first_export.headers["x-pdf-cache"] == "miss"
    cache_id_1 = first_export.headers["x-pdf-cache-id"]
    cache_url_1 = first_export.headers["x-pdf-cache-url"]
    status_fp_1 = first_export.headers["x-status-fingerprint"]
    offline_snapshot_before = first_export.content
    pages_before = _extract_pdf_pages(offline_snapshot_before)
    assert "人工审核已通过" in pages_before[0]
    assert "历史版本，需重新诊断" not in "\n".join(pages_before)

    second_export = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert second_export.status_code == 200
    assert second_export.headers["x-pdf-cache"] == "hit"
    assert second_export.headers["x-pdf-cache-id"] == cache_id_1
    assert second_export.content == offline_snapshot_before

    # 3) Publish a new review rule via HTTP API that hits Report V1 (copy_detail on quality data)
    operator = actors["operator"]
    draft_res = operator.post(
        f"{API}/rules/review",
        json={
            "rule_code": "quality_copy_rule_m08",
            "name": "质量复制明细新增必需审核",
            "scope": {"project_codes": ["rd1"], "valid_from": "2026-01-01"},
            "config": {
                "kind": "asset_usage_condition",
                "target_role": "data_owner",
                "usage_operations": ["copy_detail"],
                "requires_cross_customer": False,
                "reason": "复制质量明细须重新评估数据与合规边界",
            },
        },
    )
    assert draft_res.status_code == 201, draft_res.text
    draft_rule = draft_res.json()
    trial_res = operator.post(
        f"{API}/rules/review/{draft_rule['id']}/trial-run",
        json={
            "revision": draft_rule["revision"],
            "samples": [
                {
                    "name": "命中样例",
                    "facts": {
                        "project_codes": ["rd1"],
                        "asset_usage_facts": [
                            {
                                "asset": "quality_record",
                                "project_codes": ["rd1"],
                                "operations": ["copy_detail"],
                            }
                        ],
                        "quality_operations": ["copy_detail"],
                        "as_of": "2026-06-01",
                    },
                    "expected_triggered": True,
                }
            ],
        },
    )
    assert trial_res.status_code == 200, trial_res.text
    trial_data = trial_res.json()
    pub_res = operator.post(
        f"{API}/rules/review/{draft_rule['id']}/publish",
        json={
            "revision": trial_data["revision"],
            "trial_run_id": trial_data["latest_trial"]["id"],
        },
    )
    assert pub_res.status_code == 200, pub_res.text

    # 4) Web view shows side-by-side original approved conclusion AND current needs_rediagnosis
    web_after_rule = owner.get(f"{API}/reports/{report_id}/versions/1/web").json()
    assert web_after_rule["basis_impacts"]["needs_rediagnosis"] is True
    assert web_after_rule["basis_impacts"]["original_review_status"] == "approved"
    assert web_after_rule["human_review"]["opinions"][0]["comments"] == "V1 经安全合规复核通过。"

    # Old cache_id_1 is now stale (409) because status_fingerprint changed
    assert owner.get(cache_url_1).status_code == 409

    # 5) Re-export same V1 report with full evidence read access -> cache miss -> new historical PDF
    hit_export = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert hit_export.status_code == 200, hit_export.text
    assert hit_export.headers["x-pdf-cache"] == "miss"
    assert hit_export.headers["x-status-fingerprint"] != status_fp_1
    cache_url_2 = hit_export.headers["x-pdf-cache-url"]
    pages_after = _extract_pdf_pages(hit_export.content)
    full_after = "\n".join(pages_after)

    # Cover AND every page carry "历史版本，需重新诊断"
    for page_text in pages_after:
        assert "历史版本，需重新诊断" in page_text
    # Cover contains original review time, hit rule version, and new export time
    assert "原审核结论与时间" in pages_after[0]
    assert "人工审核已通过" in pages_after[0]
    assert "quality_copy_rule_m08 v1" in pages_after[0]
    assert "本次导出时间" in pages_after[0]
    # Original report content and human review opinion are preserved
    assert "V1 原始报告正文结论" in full_after
    assert "V1 经安全合规复核通过" in full_after

    # 6) Revoke permission on the cited evidence -> BOTH main export and cache URL are blocked (403)
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "field", str(field_id), False, None, "revoke")

    blocked_main = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert blocked_main.status_code == 403
    assert blocked_main.json()["code"] == "export_permission_changed"

    blocked_cache = owner.get(cache_url_2)
    assert blocked_cache.status_code == 403
    assert blocked_cache.json()["code"] == "export_permission_changed"

    # Previously downloaded offline PDF bytes remain unchanged as an offline snapshot
    assert "历史版本，需重新诊断" not in "\n".join(_extract_pdf_pages(offline_snapshot_before))

    # 7) T-37 7-day unused cache cleanup removes stale entries and retains recent ones
    with session_scope() as session:
        rows = list(
            session.scalars(
                select(ReportPdfCache).where(ReportPdfCache.report_version_id == report_version_id)
            )
        )
        assert len(rows) == 2
        rows[0].last_accessed_at = datetime.now(UTC) - timedelta(days=8)
        rows[1].last_accessed_at = datetime.now(UTC) - timedelta(days=1)
        session.flush()
        removed = cleanup_stale_pdf_cache(session, max_age_days=7)
        assert removed == 1
        remaining = list(
            session.scalars(
                select(ReportPdfCache).where(ReportPdfCache.report_version_id == report_version_id)
            )
        )
        assert len(remaining) == 1


def test_ac_p8_06_offline_evidence_excerpts_dual_policy_appendix_dedup_and_filtering(
    workbench,  # noqa: F811
):
    actors, ids, _ = workbench
    owner = actors["owner"]

    with session_scope() as session:
        spec = _seed_partial_knowledge_doc(
            session,
            owner_id=ids["operator"],
            filename="progress-policy.pdf",
            published_text="制度正文：允许查看项目进度，具体适用人群与数据粒度限定见附表一。",
            unpublished_text="UNPUBLISHED_SAME_PAGE_SECRET_ROW",
            appendix_text="附表一：项目经理仅可查看本人负责项目的汇总进度。",
        )
        req_ver = _confirm_requirement_version(
            session,
            ids["owner"],
            ["rd1"],
            {
                "goal": "核实项目经理查看汇总进度的制度与附表依据",
                "project_codes": ["rd1"],
                "expected_outputs": ["reuse", "risks"],
            },
        )
        card = versioning.card_for(req_ver)
        ev_obj = FitEvidence(
            project_code="rd1",
            system_code="pms",
            document_id=spec["document_id"],
            version_id=spec["version_id"],
            version_no=1,
            filename=spec["filename"],
            region_id="r1",
            start=0,
            end=24,
            excerpt=spec["published_text"][:24],
        )
        fit = assess(
            card,
            req_ver.id,
            [
                CandidateSources(
                    code="pms",
                    citations=[ev_obj],
                    facts=[
                        FitFact(
                            key="data_categories",
                            scope=FitScope(project_code="rd1"),
                            status="supported",
                            citations=[ev_obj],
                        )
                    ],
                )
            ],
            [],
        )
        # Cite the SAME policy clause r1 in multiple chapters AND try passing unpublished r2
        rep = resources.publish_report(
            session,
            ids["owner"],
            req_ver.id,
            {
                "summary": "已依据制度正文与附表一核实项目经理查看汇总进度的边界。",
                "solution_fit": fit.model_dump(mode="json"),
                "source_resolutions": [
                    {
                        "topic": "policy",
                        "fact_key": "progress_visibility",
                        "project_code": "rd1",
                        "state": "confirmed",
                        "reason": "依据生效制度正文与附表一",
                        "verification_target": None,
                        "rule_versions": [],
                        "adopted": [
                            {
                                "id": str(uuid4()),
                                "source_kind": "policy",
                                "value": "允许查看汇总进度",
                                "citation": {
                                    "document_id": str(spec["document_id"]),
                                    "version_id": str(spec["version_id"]),
                                    "version_no": 1,
                                    "filename": spec["filename"],
                                    "region_id": "r1",
                                    "start": 0,
                                    "end": 24,
                                    "excerpt": spec["published_text"][:24],
                                },
                            }
                        ],
                    }
                ],
                "clause_citations": [
                    {
                        "document_id": str(spec["document_id"]),
                        "version_id": str(spec["version_id"]),
                        "version_no": 1,
                        "filename": spec["filename"],
                        "region_id": "r1",
                        "start": 0,
                        "end": 24,
                        "excerpt": spec["published_text"][:24],
                    },
                    {
                        "document_id": str(spec["document_id"]),
                        "version_id": str(spec["version_id"]),
                        "version_no": 1,
                        "filename": spec["filename"],
                        "region_id": "r2",
                        "start": 0,
                        "end": 20,
                        "excerpt": spec["unpublished_text"][:20],
                    },
                ],
            },
            [],
            diagnosis_status="complete",
        )
        report_id = rep.report_id

    web = owner.get(f"{API}/reports/{report_id}/versions/1/web").json()
    # Deduplicated: r1 -> E-001 (referenced by multiple chapters), r3 -> E-002 (关联附表), no r2!
    assert [ev["code"] for ev in web["evidence"]] == ["E-001", "E-002"]
    assert [ev["region_id"] for ev in web["evidence"]] == ["r1", "r3"]
    assert web["evidence"][1]["relation"] == "关联附表"
    assert web["evidence"][1]["parent_evidence_code"] == "E-001"
    assert len(web["evidence"][0]["referenced_by"]) >= 2

    pdf_resp = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert pdf_resp.status_code == 200, pdf_resp.text
    pdf_text = "\n".join(_extract_pdf_pages(pdf_resp.content))
    pdf_unwrapped = _unwrap_text(pdf_text)

    # Conclusions point to BOTH [E-001] and [E-002], and Ch. 8 contains both full offline excerpts
    assert "[E-001]" in pdf_text
    assert "[E-002]" in pdf_text
    assert "允许查看项目进度" in pdf_unwrapped
    assert "项目经理仅可查看本人负责项目的汇总进度" in pdf_unwrapped
    # Deduplicated: no duplicate E-003 entry created
    assert "E-003" not in pdf_text
    # Unpublished same-page region NEVER enters PDF
    assert "UNPUBLISHED_SAME_PAGE_SECRET_ROW" not in pdf_unwrapped


def test_ac_p8_07_revoked_appendix_blocks_export_and_cache_zero_llm_new_diagnosis_and_control(
    workbench,  # noqa: F811
):
    actors, ids, _ = workbench
    owner = actors["owner"]

    with session_scope() as session:
        op_acc = session.get(Account, ids["operator"])
        used_field = admin.create_field(
            session, op_acc, "rd1", "cited_appendix_field", "已引用附表权限", "restricted", "test"
        )
        unused_field = admin.create_field(
            session, op_acc, "rd1", "unused_doc_field", "未引用资料权限", "restricted", "test"
        )
        admin.set_grant(
            session, None, ids["owner"], "field", str(used_field.id), True, None, "test"
        )
        admin.set_grant(
            session, None, ids["owner"], "field", str(unused_field.id), True, None, "test"
        )
        admin.set_grant(
            session, None, ids["reviewer"], "role", "security_reviewer", True, None, "test"
        )

        main_doc = _seed_single_clause_doc(
            session,
            owner_id=ids["operator"],
            filename="main-policy.pdf",
            clause_text="主制度正文：项目成员可按授权范围查看汇总进度。",
            required_fields=[],
        )
        appendix_doc = _seed_single_clause_doc(
            session,
            owner_id=ids["operator"],
            filename="restricted-appendix.pdf",
            clause_text="受控附表秘密条款：RESTRICTED_APPENDIX_BODY_SECRET",
            required_fields=["cited_appendix_field"],
        )
        # Unrelated document (NOT cited by Report V1) as negative control
        _seed_single_clause_doc(
            session,
            owner_id=ids["operator"],
            filename="unrelated-doc.pdf",
            clause_text="无关资料内容",
            required_fields=["unused_doc_field"],
        )

        # Bound private document with the same restricted field (tests ReportEvidence filtering)
        bound_blob = uuid4().hex + uuid4().hex
        session.add(FileBlob(digest=bound_blob, byte_size=64))
        session.flush()
        bound_doc = Document(owner_id=ids["owner"], project_code="rd1")
        session.add(bound_doc)
        session.flush()
        bound_ver = DocumentVersion(
            document_id=bound_doc.id,
            version_no=1,
            filename="SECRET_BOUND_ATTACHMENT.txt",
            media_type="text/plain",
            blob_digest=bound_blob,
            visibility="private",
            required_fields=["cited_appendix_field"],
        )
        session.add(bound_ver)
        session.flush()

        req_v1 = _confirm_requirement_version(
            session,
            ids["owner"],
            ["rd1"],
            {"goal": "校验附表撤权阻断导出与缓存、零模型调用及新诊断版本隔离"},
        )
        rep_v1 = resources.publish_report(
            session,
            ids["owner"],
            req_v1.id,
            {
                "summary": "V1 同时引用了主制度与受控附表。",
                "source_resolutions": [
                    {
                        "topic": "policy",
                        "fact_key": "appendix_access_scope",
                        "project_code": "rd1",
                        "state": "confirmed",
                        "reason": "已按生效制度采用受控附表约束",
                        "verification_target": None,
                        "rule_versions": [],
                        "adopted": [
                            {
                                "id": str(uuid4()),
                                "source_kind": "policy",
                                "value": "按附表受控范围执行",
                                "citation": {
                                    "document_id": str(appendix_doc["document_id"]),
                                    "version_id": str(appendix_doc["version_id"]),
                                    "version_no": 1,
                                    "filename": appendix_doc["filename"],
                                    "region_id": "r1",
                                    "start": 0,
                                    "end": 20,
                                    "excerpt": appendix_doc["text"][:20],
                                },
                            }
                        ],
                    }
                ],
                "clause_citations": [
                    {
                        "document_id": str(main_doc["document_id"]),
                        "version_id": str(main_doc["version_id"]),
                        "version_no": 1,
                        "filename": main_doc["filename"],
                        "region_id": "r1",
                        "start": 0,
                        "end": 20,
                        "excerpt": main_doc["text"][:20],
                    },
                    {
                        "document_id": str(appendix_doc["document_id"]),
                        "version_id": str(appendix_doc["version_id"]),
                        "version_no": 1,
                        "filename": appendix_doc["filename"],
                        "region_id": "r1",
                        "start": 0,
                        "end": 20,
                        "excerpt": appendix_doc["text"][:20],
                    },
                ],
            },
            [(bound_ver.id, "cited_appendix_field")],
            diagnosis_status="complete",
        )
        task = start_review_for_report(
            session,
            ids["owner"],
            rep_v1.id,
            triggers=[
                TriggerInput(
                    role="security_reviewer",
                    project_codes=["rd1"],
                    reasons=["V1 含受控附表需审核"],
                )
            ],
            system_initiated=True,
        )
        item = session.query(ReviewItem).filter(ReviewItem.task_id == task.id).one()
        submit_opinion(
            session,
            ids["reviewer"],
            task.id,
            item.id,
            SubmitOpinionRequest(action="approve", comments="V1 原版审核通过记录。"),
        )
        report_id = rep_v1.report_id
        req_id = req_v1.requirement_id
        used_field_id = used_field.id
        unused_field_id = unused_field.id
        main_doc_info = main_doc

    # Export and cache V1 PDF while all permissions are intact
    ok_pdf = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert ok_pdf.status_code == 200, ok_pdf.text
    cache_url = ok_pdf.headers["x-pdf-cache-url"]

    # Control: revoking an UNUSED document's field permission must NOT block Report V1 export/cache
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["owner"], "field", str(unused_field_id), False, None, "ctrl"
        )
    assert owner.get(f"{API}/reports/{report_id}/versions/1/pdf").status_code == 200
    assert owner.get(cache_url).status_code == 200

    # Revoke permission on the CITED appendix while owner still has rd1 project grant
    ledger_before = _ledger_count()
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["owner"], "field", str(used_field_id), False, None, "revoke"
        )

    # Report remains selectable in frontend report-versions list so user can reach new-diagnosis CTA
    listed = owner.get(f"{API}/diagnosis/report-versions")
    assert listed.status_code == 200, listed.text
    assert any(
        item["report_id"] == str(report_id) and item["version_no"] == 1 for item in listed.json()
    )

    # Web report remains viewable with safe notice + new diagnosis entry and ZERO leaked secret text
    web_v1 = owner.get(f"{API}/reports/{report_id}/versions/1/web")
    assert web_v1.status_code == 200, web_v1.text
    assert "RESTRICTED_APPENDIX_BODY_SECRET" not in web_v1.text
    assert "SECRET_BOUND_ATTACHMENT.txt" not in web_v1.text
    elig = web_v1.json()["export_eligibility"]
    assert elig["allowed"] is False
    assert elig["code"] == "export_permission_changed"
    assert elig["blocked_evidence_count"] == 2
    assert elig["can_start_new_diagnosis"] is True

    # BOTH original PDF export AND cached server file re-download return 403 permission change!
    blocked_export = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert blocked_export.status_code == 403
    assert blocked_export.json()["code"] == "export_permission_changed"
    assert "RESTRICTED_APPENDIX_BODY_SECRET" not in blocked_export.text
    assert blocked_export.headers["content-type"] != "application/pdf"

    blocked_cache = owner.get(cache_url)
    assert blocked_cache.status_code == 403
    assert blocked_cache.json()["code"] == "export_permission_changed"
    assert "RESTRICTED_APPENDIX_BODY_SECRET" not in blocked_cache.text

    # Blocking export MUST NOT start any model calls
    assert _ledger_count() == ledger_before

    # User initiates new diagnosis (V2) using only currently readable evidence (main_doc only)
    with session_scope() as session:
        req_v2 = resources.append_requirement_version(
            session,
            ids["owner"],
            req_id,
            ["rd1"],
            {"goal": "按当前权限发起的新版诊断（不含已撤权附表）"},
            [],
            None,
        )
        resources.publish_report(
            session,
            ids["owner"],
            req_v2.id,
            {
                "summary": "V2 仅基于当前有权读取的主制度正文生成。",
                "clause_citations": [
                    {
                        "document_id": str(main_doc_info["document_id"]),
                        "version_id": str(main_doc_info["version_id"]),
                        "version_no": 1,
                        "filename": main_doc_info["filename"],
                        "region_id": "r1",
                        "start": 0,
                        "end": 20,
                        "excerpt": main_doc_info["text"][:20],
                    }
                ],
            },
            [],
            report_id=report_id,
            diagnosis_status="complete",
        )

    # V2 exports cleanly with only readable evidence and independent fresh review status;
    # V1's original review opinion remains strictly bound to V1
    web_v2 = owner.get(f"{API}/reports/{report_id}/versions/2/web").json()
    assert len(web_v2["evidence"]) == 1
    assert web_v2["review_status"] == "not_triggered"
    assert web_v2["human_review"]["opinions"] == []

    pdf_v2 = owner.get(f"{API}/reports/{report_id}/versions/2/pdf")
    assert pdf_v2.status_code == 200, pdf_v2.text
    v2_text = "\n".join(_extract_pdf_pages(pdf_v2.content))
    assert "主制度正文" in v2_text
    assert "RESTRICTED_APPENDIX_BODY_SECRET" not in v2_text
    assert "V1 原版审核通过记录" not in v2_text

    # V1 still keeps its original review opinion bound to V1
    assert web_v1.json()["human_review"]["opinions"][0]["comments"] == "V1 原版审核通过记录。"


def test_ac_p8_08_bilingual_long_table_cross_page_refs_and_status_markers(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner = actors["owner"]

    with session_scope() as session:
        # Create 28 bilingual clauses to guarantee a multi-page Chapter 8 long table (>= 3 pages)
        clauses = [
            (
                f"r{i}",
                f"Clause {i:02d} (milestone_delivery_sla_v2026_en_{i:02d})："
                f"研发项目第 {i:02d} 项中英文混排核验规则，覆盖 Project Alpha / Beta "
                f"on-time delivery threshold >= 95.0% and audit log retention.",
                (i - 1) // 4 + 1,
            )
            for i in range(1, 29)
        ]
        bilingual_doc = _seed_single_clause_doc(
            session,
            owner_id=ids["operator"],
            filename="Bilingual-Policy-2026_EN_CN.pdf",
            clause_text=clauses[0][1],
            extra_clauses=clauses,
        )
        req_ver = _confirm_requirement_version(
            session,
            ids["owner"],
            ["rd1"],
            {
                "goal": (
                    "中英文混排、长表格分页与跨页引用验证 (Bilingual Long-Table PDF Verification)"
                ),
                "project_codes": ["rd1"],
            },
        )
        rep = resources.publish_report(
            session,
            ids["owner"],
            req_ver.id,
            {
                "summary": (
                    "Bilingual Executive Summary：已核验 28 条中英文规范条款"
                    "（milestone_delivery_sla_v2026_en_01..28），待人工审核确认。"
                ),
                "clause_citations": [
                    {
                        "document_id": str(bilingual_doc["document_id"]),
                        "version_id": str(bilingual_doc["version_id"]),
                        "version_no": 1,
                        "filename": bilingual_doc["filename"],
                        "region_id": rid,
                        "start": 0,
                        "end": 40,
                        "excerpt": txt[:40],
                    }
                    for rid, txt, _ in clauses
                ],
            },
            [],
            diagnosis_status="complete",
        )
        report_id = rep.report_id

    pdf_resp = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert pdf_resp.status_code == 200, pdf_resp.text
    pages = _extract_pdf_pages(pdf_resp.content)
    assert len(pages) >= 3, f"Expected multi-page PDF (>=3 pages), got {len(pages)}"

    # Every single page carries status marker, report code, version, and sequential page counter
    for idx, page_text in enumerate(pages, start=1):
        assert "待人工审核" in page_text
        assert f"第 {idx} / {len(pages)} 页" in page_text
        assert "报告 V1 / 需求 V1" in page_text

    # Repeating table header on continuation pages of Chapter 8 evidence table
    pages_with_ev_header = [p for p in pages if "已发布原文摘录" in p and "文档 / 来源" in p]
    assert len(pages_with_ev_header) >= 2

    full_text = "\n".join(pages)
    # Mixed Chinese & English content preserved cleanly
    assert "Bilingual Executive Summary" in full_text
    assert "milestone_delivery_sla_v2026_en_01" in full_text
    assert "milestone_delivery_sla_v2026_en_28" in full_text
    assert "Bilingual-Policy-2026_EN_CN.pdf" in full_text

    # Cross-page references: [E-001] & [E-028] appear on page 1 (Ch. 1)
    # while E-028's full excerpt lives on the last page (Ch. 8)
    assert "[E-001]" in pages[0]
    assert "[E-028]" in pages[0]
    assert "milestone_delivery_sla_v2026_en_28" in pages[-1]
    assert "milestone_delivery_sla_v2026_en_28" not in pages[0]
