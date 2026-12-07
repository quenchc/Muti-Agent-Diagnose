from datetime import UTC, datetime
from uuid import UUID, uuid4

import pypdfium2 as pdfium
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
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeRegion, KnowledgeVersion
from app.modules.reports.schemas import CORE_CHAPTER_DEFINITIONS
from app.modules.resources import service as resources
from app.modules.resources.models import (
    KNOWLEDGE_VISIBILITY,
    Document,
    DocumentVersion,
    FileBlob,
    ReportVersion,
    ReviewItem,
)


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    assert pdf_bytes.startswith(b"%PDF-")
    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        pages = []
        for index in range(len(doc)):
            page = doc[index]
            textpage = page.get_textpage()
            try:
                raw = textpage.get_text_range().replace("\ufffe", "-")
                pages.append(raw.replace("\r\n", "").replace("\n", ""))
            finally:
                textpage.close()
                page.close()
        return "\n".join(pages)
    finally:
        doc.close()


def _seed_partial_knowledge_doc(
    session,
    *,
    owner_id: UUID,
    project_code: str = "rd1",
    filename: str = "milestone-spec.pdf",
    published_text: str = (
        "第4页上半部：里程碑定义要求每个研发阶段明确计划完成日与实际交付日，权限细则见附表一。"
    ),
    unpublished_text: str = "UNPUBLISHED_P4_PERMISSION_TABLE_SECRET：待校正权限表（禁止泄露）",
    appendix_text: str = "附表一：项目经理仅可查看本人负责项目的汇总进度，不得查看跨项目个人明细。",
    document_id: UUID | None = None,
    version_no: int = 1,
    required_fields: list[str] | None = None,
) -> dict:
    blob_digest = uuid4().hex + uuid4().hex
    session.add(FileBlob(digest=blob_digest, byte_size=256))
    session.flush()
    if document_id is None:
        doc = Document(owner_id=owner_id, project_code=project_code)
        session.add(doc)
        session.flush()
        kd = KnowledgeDocument(id=doc.id, current_version_no=None)
        session.add(kd)
        session.flush()
        doc_id = doc.id
    else:
        doc_id = document_id
        kd = session.get(KnowledgeDocument, doc_id)
    doc_ver = DocumentVersion(
        document_id=doc_id,
        version_no=version_no,
        filename=filename,
        media_type="application/pdf",
        blob_digest=blob_digest,
        visibility=KNOWLEDGE_VISIBILITY,
        required_fields=list(required_fields or []),
    )
    session.add(doc_ver)
    session.flush()
    kd.current_version_no = version_no
    session.flush()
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
    regions = [
        KnowledgeRegion(
            version_id=doc_ver.id,
            id="r1",
            position=1,
            source={
                "id": "r1",
                "kind": "text",
                "label": "第4页上半部 · 里程碑定义",
                "text": published_text,
                "pages": [4],
                "bbox": [{"l": 10, "t": 700, "r": 500, "b": 420, "coord_origin": "BOTTOMLEFT"}],
                "box_pages": [4],
            },
            verification={
                "text": published_text,
                "dependencies": ["r3"],
                "targets": {},
                "source_origin": "policy",
            },
            published_at=now,
        ),
        KnowledgeRegion(
            version_id=doc_ver.id,
            id="r2",
            position=2,
            source={
                "id": "r2",
                "kind": "table",
                "label": "第4页下半部 · 待校正权限表",
                "text": unpublished_text,
                "pages": [4],
                "bbox": [{"l": 10, "t": 380, "r": 500, "b": 80, "coord_origin": "BOTTOMLEFT"}],
                "box_pages": [4],
            },
            verification=None,
            published_at=None,
        ),
        KnowledgeRegion(
            version_id=doc_ver.id,
            id="r3",
            position=3,
            source={
                "id": "r3",
                "kind": "table",
                "label": "附表一 · 项目经理权限范围",
                "text": appendix_text,
                "pages": [5],
                "bbox": [{"l": 10, "t": 700, "r": 500, "b": 500, "coord_origin": "BOTTOMLEFT"}],
                "box_pages": [5],
            },
            verification={
                "text": appendix_text,
                "dependencies": [],
                "targets": {},
                "source_origin": "policy",
            },
            published_at=now,
        ),
    ]
    session.add_all(regions)
    session.flush()
    return {
        "document_id": doc_id,
        "version_id": doc_ver.id,
        "version_no": version_no,
        "filename": filename,
        "published_text": published_text,
        "unpublished_text": unpublished_text,
        "appendix_text": appendix_text,
    }


def _confirm_requirement_version(session, actor_id: UUID, project_codes: list[str], fields: dict):
    draft = resources.create_requirement(
        session,
        actor_id,
        project_codes,
        fields,
        [],
        requires_data_batch=False,
    )
    session.flush()
    return resources.confirm_requirement(session, actor_id, draft.requirement_id, draft.revision)


def test_ac_p8_01_eight_chapters_supplements_origins_and_empty_reasons(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner = actors["owner"]

    # 1) Full report triggering all 4 on-demand supplements + AI/Gap/Human distinction
    with session_scope() as session:
        spec = _seed_partial_knowledge_doc(session, owner_id=ids["operator"])
        req_ver = _confirm_requirement_version(
            session,
            ids["owner"],
            ["rd1"],
            {
                "goal": "核查项目里程碑与质量看板方案，评估风险与建设路线",
                "audience_context": "项目经理查看汇总进度，质量主管核对质量状态",
                "project_codes": ["rd1"],
                "across_projects": False,
                "data_categories": ["milestone", "quality"],
                "expected_outputs": ["reuse", "assets", "risks", "design"],
                "needs_quality_check": True,
                "needs_delivery_rate": True,
                "quality": {
                    "operations": ["read_summary"],
                    "authoritative_system": "QMS-核心质量系统",
                    "unknowns": "待确认异常批次复核口径",
                    "other": "",
                },
            },
        )
        card = versioning.card_for(req_ver)
        fit_evidence = FitEvidence(
            project_code="rd1",
            system_code="pms",
            document_id=spec["document_id"],
            version_id=spec["version_id"],
            version_no=1,
            filename=spec["filename"],
            region_id="r1",
            start=0,
            end=35,
            excerpt=spec["published_text"][:35],
        )
        fit_obj = assess(
            card,
            req_ver.id,
            [
                CandidateSources(
                    code="pms",
                    citations=[fit_evidence],
                    facts=[
                        FitFact(
                            key="data_categories",
                            scope=FitScope(project_code="rd1"),
                            status="partial",
                            citations=[fit_evidence],
                            conflict=True,
                        )
                    ],
                )
            ],
            ["仅覆盖当前授权项目 rd1"],
        )
        sections = {
            "summary": "AI 已完成方案与风险初筛，存在资料冲突与待核实口径，等待人工审核。",
            "solution_fit": fit_obj.model_dump(mode="json"),
            "asset_observations": [
                {
                    "tool": "statistics",
                    "title": "准时交付率统计",
                    "status": "insufficient",
                    "summary": "仅覆盖已授权且有基线记录的 8 条里程碑。",
                    "limitations": ["2 条延期记录缺少审批日期，未纳入分母。"],
                    "partial": True,
                    "evidence_refs": [
                        {
                            "kind": "asset",
                            "project_code": "rd1",
                            "asset": "milestone",
                            "asset_version": "v2026.12",
                        }
                    ],
                }
            ],
            "source_resolutions": [
                {
                    "topic": "policy",
                    "fact_key": "milestone_visibility",
                    "project_code": "rd1",
                    "state": "conflict",
                    "reason": "两份制度对项目经理可见范围说法冲突，待人工核实。",
                    "verification_target": "制度发布人",
                    "rule_versions": [],
                    "adopted": [],
                    "considered": [
                        {
                            "id": str(uuid4()),
                            "source_kind": "policy",
                            "value": "仅限本人负责项目汇总",
                            "citation": {
                                "document_id": str(spec["document_id"]),
                                "version_id": str(spec["version_id"]),
                                "version_no": 1,
                                "filename": spec["filename"],
                                "region_id": "r1",
                                "start": 0,
                                "end": 25,
                                "excerpt": spec["published_text"][:25],
                            },
                        }
                    ],
                }
            ],
            "expert_gaps": {"assets": ["quality：质量状态口径仍需数据负责人核实"]},
        }
        report_v1 = resources.publish_report(
            session,
            ids["owner"],
            req_ver.id,
            sections,
            [],
            diagnosis_status="complete",
        )
        # Verify structured_report was persisted on ReportVersion
        stored = session.get(ReportVersion, report_v1.id)
        assert "structured_report" in stored.sections
        assert len(stored.sections["structured_report"]["chapters"]) == 8

        # Trigger human review (security_compliance -> reviewer)
        admin.set_grant(
            session, None, ids["reviewer"], "role", "security_reviewer", True, None, "test"
        )
        task = start_review_for_report(
            session,
            ids["owner"],
            report_v1.id,
            triggers=[
                TriggerInput(
                    role="security_reviewer",
                    project_codes=["rd1"],
                    reasons=["涉及质量与里程碑汇总口径"],
                )
            ],
            system_initiated=True,
        )
        review_item = session.query(ReviewItem).filter(ReviewItem.task_id == task.id).one()
        submit_opinion(
            session,
            ids["reviewer"],
            task.id,
            review_item.id,
            SubmitOpinionRequest(
                action="return_for_info",
                comments="请补充 QMS 权威记录口径说明后再提交新版。",
                missing_materials=["QMS 质量口径确认单"],
            ),
        )
        report_id = report_v1.report_id
        req_id = req_ver.requirement_id

    resp = owner.get(f"{API}/reports/{report_id}/versions/1/web")
    assert resp.status_code == 200, resp.text
    web = resp.json()

    # Exact 8 core chapters in FR-10 order
    expected_keys = [key for key, _, _ in CORE_CHAPTER_DEFINITIONS]
    expected_titles = [title for _, _, title in CORE_CHAPTER_DEFINITIONS]
    assert [ch["key"] for ch in web["chapters"]] == expected_keys
    assert [ch["title"] for ch in web["chapters"]] == expected_titles

    # All 4 T-24 on-demand supplements triggered
    sup_keys = {sup["key"] for sup in web["supplements"]}
    assert sup_keys == {
        "quality_data_usage",
        "source_conflicts",
        "conceptual_design",
        "partial_statistics",
    }

    # Explicit distinction between AI analysis, gaps, and human review opinions
    all_origins = {b["origin"] for ch in web["chapters"] for b in ch["blocks"]}
    assert {"ai_analysis", "gap", "human_review", "system_record"} <= all_origins
    assert web["diagnosis_status"] == "complete"
    assert web["review_status"] == "returned"
    assert web["ai_completed_not_approved"] is True
    assert len(web["human_review"]["opinions"]) == 1
    assert web["human_review"]["opinions"][0]["author_name"] == "reviewer"
    assert "QMS 权威记录口径说明" in web["human_review"]["opinions"][0]["comments"]

    # New V2 report version must NOT inherit V1's human opinion; empty chapters explain why
    with session_scope() as session:
        req_v2 = resources.append_requirement_version(
            session,
            ids["owner"],
            req_id,
            ["rd1"],
            {"goal": "最小需求：仅核对基本范围", "expected_outputs": ["risks"]},
            [],
            None,
        )
        resources.publish_report(
            session,
            ids["owner"],
            req_v2.id,
            {"summary": "仅完成范围记录，未检索到外部方案或风险。"},
            [],
            report_id=report_id,
            diagnosis_status="complete",
        )

    v2_resp = owner.get(f"{API}/reports/{report_id}/versions/2/web")
    assert v2_resp.status_code == 200, v2_resp.text
    web_v2 = v2_resp.json()
    assert [ch["key"] for ch in web_v2["chapters"]] == expected_keys
    assert web_v2["review_status"] == "not_triggered"
    assert web_v2["human_review"]["opinions"] == []
    # Chapters without results must NOT be omitted and MUST explain the reason
    ch_by_key = {ch["key"]: ch for ch in web_v2["chapters"]}
    assert ch_by_key["solution_reuse"]["status"] == "not_applicable"
    assert ch_by_key["solution_reuse"]["empty_reason"]
    assert ch_by_key["data_assets"]["status"] == "not_applicable"
    assert ch_by_key["data_assets"]["empty_reason"]
    assert ch_by_key["risks_and_actions"]["status"] == "no_result"
    assert ch_by_key["risks_and_actions"]["empty_reason"]
    assert ch_by_key["evidence_and_versions"]["status"] == "no_result"
    assert ch_by_key["evidence_and_versions"]["empty_reason"]


def test_ac_p8_02_partial_publication_clause_reading_and_appendix_revocation(
    workbench,  # noqa: F811
):
    actors, ids, _ = workbench
    owner, member = actors["owner"], actors["member"]

    with session_scope() as session:
        # Seed v1: page 4 upper published (r1), lower unpublished (r2), appendix published (r3)
        v1 = _seed_partial_knowledge_doc(session, owner_id=ids["operator"], version_no=1)
        # Seed v2 of the same document to prove citation stays pinned to v1
        _seed_partial_knowledge_doc(
            session,
            owner_id=ids["operator"],
            document_id=v1["document_id"],
            version_no=2,
            published_text="V2_REVISED_MILESTONE_TEXT：新版已改为按周汇报。",
        )
        req_ver = _confirm_requirement_version(
            session,
            ids["owner"],
            ["rd1"],
            {"goal": "核对第4页里程碑定义及附表一权限要求"},
        )
        report = resources.publish_report(
            session,
            ids["owner"],
            req_ver.id,
            {
                "summary": "已引用规范 v1 第4页上半部已发布的里程碑定义。",
                "clause_citations": [
                    {
                        "document_id": str(v1["document_id"]),
                        "version_id": str(v1["version_id"]),
                        "version_no": 1,
                        "filename": v1["filename"],
                        "region_id": "r1",
                        "start": 0,
                        "end": 30,
                        "excerpt": v1["published_text"][:30],
                    },
                    # Unpublished region referenced directly MUST be stripped during hydration
                    {
                        "document_id": str(v1["document_id"]),
                        "version_id": str(v1["version_id"]),
                        "version_no": 1,
                        "filename": v1["filename"],
                        "region_id": "r2",
                        "start": 0,
                        "end": 20,
                        "excerpt": v1["unpublished_text"][:20],
                    },
                ],
            },
            [],
            diagnosis_status="complete",
        )
        report_id = report.report_id
        doc_id = v1["document_id"]
        ver_id = v1["version_id"]

    # Share report v1 read-only with member (rd1 read grant only, no publish_knowledge)
    share_resp = owner.post(
        f"{API}/reports/{report_id}/shares",
        json={"version_no": 1, "recipient_id": str(ids["member"])},
    )
    assert share_resp.status_code == 201, share_resp.text

    # Member sees the shared report in report-versions list and opens the web report
    listed = member.get(f"{API}/diagnosis/report-versions")
    assert listed.status_code == 200
    assert any(item["report_id"] == str(report_id) and item["shared"] for item in listed.json())

    web_resp = member.get(f"{API}/reports/{report_id}/versions/1/web")
    assert web_resp.status_code == 200, web_resp.text
    web = web_resp.json()
    raw_web = web_resp.text

    # Unpublished page 4 lower half must NOT appear in returned web report data
    assert "UNPUBLISHED_P4_PERMISSION_TABLE_SECRET" not in raw_web
    assert [item["region_id"] for item in web["evidence"]] == ["r1", "r3"]
    ev = web["evidence"][0]
    assert ev["region_id"] == "r1"
    assert ev["version_no"] == 1
    assert ev["pages"] == [4]
    assert ev["read_url"]

    # Click citation from report (same endpoint as QA citations) -> opens clause reading view
    read_resp = member.get(ev["read_url"])
    assert read_resp.status_code == 200, read_resp.text
    clause = read_resp.json()
    assert clause["citation"]["version_no"] == 1
    assert clause["pages"] == [4]
    assert "里程碑定义" in clause["text"]
    assert "V2_REVISED_MILESTONE_TEXT" not in read_resp.text
    assert "UNPUBLISHED_P4_PERMISSION_TABLE_SECRET" not in read_resp.text

    # Full-page original download and unpublished region direct read are both blocked (404)
    assert member.get(f"{API}/documents/{doc_id}/versions/1/download").status_code == 404
    assert member.get(f"{API}/admin/knowledge/versions/{ver_id}/original").status_code == 404
    assert member.get(f"{API}/documents/{doc_id}/versions/1/clauses/r2/read").status_code == 404

    # Readable published appendix (r3) is offered and can be opened independently
    assert len(clause["references"]) == 1
    appendix_ref = clause["references"][0]
    assert appendix_ref["region_id"] == "r3"
    appendix_resp = member.get(appendix_ref["read_url"])
    assert appendix_resp.status_code == 200, appendix_resp.text
    assert "项目经理仅可查看本人负责项目的汇总进度" in appendix_resp.json()["text"]
    assert "UNPUBLISHED_P4_PERMISSION_TABLE_SECRET" not in appendix_resp.text

    # Also verify QA citation read path uses the exact same version-pinned clause reader
    from app.modules.knowledge.citations import DocumentCitations

    with session_scope() as session:
        qa_cite = DocumentCitations(session, ids["member"], ver_id).cite("r1", 0, 20)
    qa_read = member.get(qa_cite["read_url"])
    assert qa_read.status_code == 200, qa_read.text
    assert qa_read.json()["citation"]["version_no"] == 1
    assert "UNPUBLISHED_P4_PERMISSION_TABLE_SECRET" not in qa_read.text
    assert qa_read.json()["references"][0]["read_url"] == appendix_ref["read_url"]

    # Disable appendix r3 independently -> reopening r3 fails (404) and r1 drops r3 reference
    with session_scope() as session:
        r3 = session.get(KnowledgeRegion, (ver_id, "r3"))
        r3.disabled_at = datetime.now(UTC)
    assert member.get(appendix_ref["read_url"]).status_code == 404
    rechecked = member.get(ev["read_url"])
    assert rechecked.status_code == 200
    assert rechecked.json()["references"] == []

    # Revoke member's rd1 grant -> re-opening appendix, clause & report MUST return 404
    with session_scope() as session:
        admin.set_grant(session, None, ids["member"], "project", "rd1", False, "read", "revoke")
    assert member.get(appendix_ref["read_url"]).status_code == 404
    assert member.get(ev["read_url"]).status_code == 404
    assert member.get(f"{API}/reports/{report_id}/versions/1/web").status_code == 404


def test_ac_p8_03_version_citation_permission_and_pdf_export(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner, member, outsider = actors["owner"], actors["member"], actors["outsider"]

    with session_scope() as session:
        spec = _seed_partial_knowledge_doc(session, owner_id=ids["operator"])
        req_ver = _confirm_requirement_version(
            session,
            ids["owner"],
            ["rd1"],
            {"goal": "校验报告版本、引用、权限及 PDF 导出"},
        )
        report = resources.publish_report(
            session,
            ids["owner"],
            req_ver.id,
            {
                "summary": "已核实里程碑定义，待人工审核。",
                "clause_citations": [
                    {
                        "document_id": str(spec["document_id"]),
                        "version_id": str(spec["version_id"]),
                        "version_no": 1,
                        "filename": spec["filename"],
                        "region_id": "r1",
                        "start": 0,
                        "end": 30,
                        "excerpt": spec["published_text"][:30],
                    }
                ],
            },
            [],
            diagnosis_status="complete",
        )
        report_id = report.report_id

    web_path = f"{API}/reports/{report_id}/versions/1/web"
    pdf_path = f"{API}/reports/{report_id}/versions/1/pdf"

    # Unshared member and outsider are denied on both web report and PDF
    assert member.get(web_path).status_code == 404
    assert member.get(pdf_path).status_code == 404
    assert outsider.get(web_path).status_code == 404
    assert outsider.get(pdf_path).status_code == 404

    # Share report v1 with member -> both web and PDF succeed
    share_resp = owner.post(
        f"{API}/reports/{report_id}/shares",
        json={"version_no": 1, "recipient_id": str(ids["member"])},
    )
    assert share_resp.status_code == 201
    share_id = share_resp.json()["id"]

    web = member.get(web_path).json()
    pdf_resp = member.get(pdf_path)
    assert pdf_resp.status_code == 200, pdf_resp.text
    assert pdf_resp.headers["content-type"] == "application/pdf"
    assert pdf_resp.headers["x-report-version"] == "1"
    assert pdf_resp.headers["x-requirement-version"] == "1"
    assert pdf_resp.headers["x-report-fingerprint"] == web["content_fingerprint"]

    pdf_text = _extract_pdf_text(pdf_resp.content)
    for _, _, chapter_title in CORE_CHAPTER_DEFINITIONS:
        assert chapter_title in pdf_text
    assert web["report_code"] in pdf_text
    assert "E-001" in pdf_text
    assert "里程碑定义" in pdf_text
    assert "UNPUBLISHED_P4_PERMISSION_TABLE_SECRET" not in pdf_text

    # Revoke share -> member immediately blocked on both web and PDF
    assert (
        owner.delete(
            f"{API}/reports/{report_id}/shares/{share_id}", params={"reason": "revoke read"}
        ).status_code
        == 204
    )
    assert member.get(web_path).status_code == 404
    assert member.get(pdf_path).status_code == 404


def test_ac_p8_09_web_and_pdf_version_consistency_and_old_pdf_snapshot(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner = actors["owner"]

    with session_scope() as session:
        req_v1 = _confirm_requirement_version(
            session,
            ids["owner"],
            ["rd1"],
            {"goal": "第一版诊断：核对项目进度"},
        )
        rep_v1 = resources.publish_report(
            session,
            ids["owner"],
            req_v1.id,
            {"summary": "V1 诊断结论：初步核实汇总进度。"},
            [],
            diagnosis_status="complete",
        )
        admin.set_grant(
            session, None, ids["reviewer"], "role", "security_reviewer", True, None, "test"
        )
        task = start_review_for_report(
            session,
            ids["owner"],
            rep_v1.id,
            triggers=[
                TriggerInput(
                    role="security_reviewer",
                    project_codes=["rd1"],
                    reasons=["核对首版口径"],
                )
            ],
            system_initiated=True,
        )
        item = session.query(ReviewItem).filter(ReviewItem.task_id == task.id).one()
        report_id = rep_v1.report_id
        req_id = req_v1.requirement_id
        task_id = task.id
        item_id = item.id

    # Step 1: Capture V1 Web Report and V1 PDF while review is still in_review
    web_v1_before = owner.get(f"{API}/reports/{report_id}/versions/1/web").json()
    pdf_v1_old_resp = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert pdf_v1_old_resp.status_code == 200
    assert pdf_v1_old_resp.headers["x-report-fingerprint"] == web_v1_before["content_fingerprint"]
    assert pdf_v1_old_resp.headers["x-snapshot-notice"] == "static-export-snapshot"
    old_pdf_text = _extract_pdf_text(pdf_v1_old_resp.content)

    assert web_v1_before["is_latest_version"] is True
    assert web_v1_before["review_status"] == "in_review"
    assert "人工审核中" in old_pdf_text
    assert "静态快照" in old_pdf_text
    assert "不自动反映后续状态" in old_pdf_text
    assert "最新状态" not in old_pdf_text
    assert web_v1_before["content_fingerprint"][:16] in old_pdf_text

    # Step 2: Approve V1 in human review AND publish a newer Report V2
    with session_scope() as session:
        submit_opinion(
            session,
            ids["reviewer"],
            task_id,
            item_id,
            SubmitOpinionRequest(
                action="approve",
                comments="V1 口径复核通过。",
            ),
        )
        req_v2 = resources.append_requirement_version(
            session,
            ids["owner"],
            req_id,
            ["rd1"],
            {"goal": "第二版诊断：扩展统计周期"},
            [],
            None,
        )
        resources.publish_report(
            session,
            ids["owner"],
            req_v2.id,
            {"summary": "V2 诊断结论：已更新统计周期。"},
            [],
            report_id=report_id,
            diagnosis_status="complete",
        )

    # Step 3: Verify old PDF stays static snapshot (never mutated/called latest),
    # while live V1 Web & new V1 PDF match each other and mark historical version,
    # and live V2 Web & V2 PDF match each other!
    assert "人工审核已通过" not in old_pdf_text

    web_v1_after = owner.get(f"{API}/reports/{report_id}/versions/1/web").json()
    assert web_v1_after["is_latest_version"] is False
    assert web_v1_after["latest_version_no"] == 2
    assert web_v1_after["review_status"] == "approved"
    assert web_v1_after["content_fingerprint"] != web_v1_before["content_fingerprint"]

    pdf_v1_new_resp = owner.get(f"{API}/reports/{report_id}/versions/1/pdf")
    assert pdf_v1_new_resp.status_code == 200
    assert pdf_v1_new_resp.headers["x-report-fingerprint"] == web_v1_after["content_fingerprint"]
    new_v1_pdf_text = _extract_pdf_text(pdf_v1_new_resp.content)
    assert "人工审核已通过" in new_v1_pdf_text
    assert "V1 口径复核通过" in new_v1_pdf_text
    assert "历史报告版本" in new_v1_pdf_text
    assert "已存在更新版本 V2" in new_v1_pdf_text

    web_v2 = owner.get(f"{API}/reports/{report_id}/versions/2/web").json()
    pdf_v2_resp = owner.get(f"{API}/reports/{report_id}/versions/2/pdf")
    assert pdf_v2_resp.status_code == 200
    assert web_v2["is_latest_version"] is True
    assert web_v2["version_no"] == 2
    assert web_v2["requirement_version_no"] == 2
    assert pdf_v2_resp.headers["x-report-version"] == "2"
    assert pdf_v2_resp.headers["x-requirement-version"] == "2"
    assert pdf_v2_resp.headers["x-report-fingerprint"] == web_v2["content_fingerprint"]
    v2_pdf_text = _extract_pdf_text(pdf_v2_resp.content)
    assert web_v2["report_code"] in v2_pdf_text
    assert "V2 诊断结论" in v2_pdf_text
    assert "V1 口径复核通过" not in v2_pdf_text
