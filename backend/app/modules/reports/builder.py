import hashlib
import json
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.assets import batch_store, batch_tools
from app.modules.diagnosis import redrafting, versioning
from app.modules.governance.impact import report_basis_impacts
from app.modules.governance.impact_models import ReviewPauseReason
from app.modules.governance.schemas import ROLE_LABELS
from app.modules.identity.errors import not_found
from app.modules.identity.models import Account
from app.modules.knowledge.citations import DocumentCitations, link
from app.modules.knowledge.models import KnowledgeRegion
from app.modules.knowledge.service import published_scope
from app.modules.reports.schemas import (
    CHAPTER_STATUS_LABELS,
    CORE_CHAPTER_DEFINITIONS,
    DIAGNOSIS_STATUS_LABELS,
    ORIGIN_LABELS,
    REVIEW_STATUS_LABELS,
    SUPPLEMENT_TITLES,
    BlockOrigin,
    ChapterKey,
    ChapterStatus,
    ClauseReference,
    EvidenceEntry,
    HumanOpinionView,
    HumanReviewItemView,
    HumanReviewSummary,
    ReportBlock,
    ReportChapter,
    ReportSupplement,
    StructuredReportSnapshot,
)
from app.modules.resources import access
from app.modules.resources.models import (
    DocumentVersion,
    ReportVersion,
    RequirementVersion,
    ReviewItem,
    ReviewOpinion,
    ReviewTask,
)

ACTION_LABELS = {
    "approve": "通过",
    "return_for_info": "退回补充",
    "reject": "驳回",
}

GRAIN_LABELS = {
    "summary": "汇总",
    "project_detail": "项目明细",
    "record_detail": "记录明细",
}

CATEGORY_LABELS = {
    "milestone": "里程碑与交付",
    "research": "研发任务",
    "production": "生产批次",
    "quality": "质量状态",
    "catalog": "资产目录",
    "other": "其他",
}

OUTPUT_LABELS = {
    "reuse": "复用方案",
    "assets": "数据资产",
    "risks": "风险与审核",
    "preview": "样例预览",
    "design": "建设建议",
}

QUALITY_OP_LABELS = {
    "read_summary": "读取摘要",
    "copy_detail": "复制明细",
    "write_back": "拟写回原记录",
    "replace": "拟替代原记录",
    "other": "其他",
}

FIT_STATUS_LABELS = {
    "supported": "支持",
    "partial": "部分支持",
    "unsupported": "不支持",
    "unknown": "待确认",
}

ROUTE_LABELS = {
    "combine": "组合复用",
    "adapt": "局部改造",
    "build": "新建",
}

RISK_LEVEL_LABELS = {
    "high": "高风险",
    "medium": "中风险",
    "low": "低风险",
}


def _block(
    origin: BlockOrigin,
    title: str,
    summary: str = "",
    details: list[str] | None = None,
    evidence_codes: list[str] | None = None,
    metadata: dict | None = None,
) -> ReportBlock:
    return ReportBlock(
        origin=origin,
        origin_label=ORIGIN_LABELS[origin],
        title=title,
        summary=summary,
        details=[item for item in (details or []) if item],
        evidence_codes=list(dict.fromkeys(evidence_codes or [])),
        metadata=metadata or {},
    )


def _format_location(location: dict | None, pages: list[int] | None = None) -> str:
    parts: list[str] = []
    if isinstance(location, dict):
        kind = location.get("kind")
        if kind in {"pdf", "image"}:
            area_pages = sorted(
                {
                    int(area["page"])
                    for area in location.get("areas", [])
                    if isinstance(area, dict) and area.get("page") is not None
                }
            )
            if area_pages:
                parts.append(f"第 {'、'.join(map(str, area_pages))} 页")
        elif kind == "docx" and location.get("paragraphs"):
            a, b = location["paragraphs"]
            parts.append(f"第 {a} 段" if a == b else f"第 {a}–{b} 段")
        elif kind == "text" and location.get("lines"):
            a, b = location["lines"]
            parts.append(f"第 {a} 行" if a == b else f"第 {a}–{b} 行")
        elif kind == "spreadsheet" and location.get("cells"):
            sheet = location.get("sheet") or "工作表"
            parts.append(f"{sheet} {location['cells']}")
    if not parts and pages:
        unique_pages = sorted({int(p) for p in pages if isinstance(p, int)})
        if unique_pages:
            parts.append(f"第 {'、'.join(map(str, unique_pages))} 页")
    return " · ".join(parts)


class _EvidenceRegistry:
    """Deduplicates and numbers evidence entries (E-001, E-002, ...)."""

    def __init__(self) -> None:
        self._by_key: dict[tuple, EvidenceEntry] = {}
        self._order: list[tuple] = []

    def _register(
        self,
        dedup_key: tuple,
        chapter_key: ChapterKey | None,
        factory,
    ) -> str:
        entry = self._by_key.get(dedup_key)
        if entry is None:
            code = f"E-{len(self._order) + 1:03d}"
            entry = factory(code)
            self._by_key[dedup_key] = entry
            self._order.append(dedup_key)
        if chapter_key and chapter_key not in entry.referenced_by:
            entry.referenced_by.append(chapter_key)
        return entry.code

    def add_clause(
        self,
        *,
        chapter_key: ChapterKey | None = None,
        document_id: UUID | str | None = None,
        version_id: UUID | str | None = None,
        version_no: int | None = None,
        filename: str | None = None,
        region_id: str | None = None,
        start: int | None = None,
        end: int | None = None,
        excerpt: str = "",
        headings: list[str] | None = None,
        pages: list[int] | None = None,
        location_label: str = "",
        status: str = "verified",
        read_url: str | None = None,
    ) -> str | None:
        if not version_id or not region_id:
            return None
        try:
            vid = UUID(str(version_id))
        except ValueError:
            return None
        did: UUID | None = None
        if document_id:
            try:
                did = UUID(str(document_id))
            except ValueError:
                did = None
        key = ("knowledge_clause", str(vid), region_id, start, end)
        valid_status = "needs_verification" if status == "needs_verification" else "verified"
        return self._register(
            key,
            chapter_key,
            lambda code: EvidenceEntry(
                code=code,
                kind="knowledge_clause",
                title=filename or f"知识条款 {region_id}",
                version_label=f"v{version_no}" if version_no is not None else "已引用版本",
                location_label=location_label or region_id,
                excerpt=(excerpt or "")[:300],
                status=valid_status,
                document_id=did,
                version_id=vid,
                version_no=version_no,
                region_id=region_id,
                start=start,
                end=end,
                headings=list(headings or []),
                pages=list(pages or []),
                read_url=read_url,
            ),
        )

    def add_document(
        self,
        *,
        chapter_key: ChapterKey | None = None,
        document_id: UUID | None,
        version_id: UUID,
        version_no: int,
        filename: str,
        field_code: str | None = None,
    ) -> str:
        key = ("document", str(version_id), field_code or "")
        loc = f"字段 {field_code}" if field_code else "绑定资料"
        return self._register(
            key,
            chapter_key,
            lambda code: EvidenceEntry(
                code=code,
                kind="document",
                title=filename,
                version_label=f"v{version_no}",
                location_label=loc,
                excerpt="",
                status="verified",
                document_id=document_id,
                version_id=version_id,
                version_no=version_no,
            ),
        )

    def add_asset(
        self,
        *,
        chapter_key: ChapterKey | None = None,
        project_code: str,
        asset: str,
        asset_version: str,
        excerpt: str = "",
    ) -> str:
        key = ("asset", project_code, asset, asset_version)
        return self._register(
            key,
            chapter_key,
            lambda code: EvidenceEntry(
                code=code,
                kind="asset",
                title=f"数据资产 {asset}",
                version_label=asset_version,
                location_label=f"项目 {project_code}",
                excerpt=excerpt[:300],
                status="verified",
            ),
        )

    def add_quality_check(
        self,
        *,
        chapter_key: ChapterKey | None = None,
        check_id: str,
        asset: str,
        rule_id: str,
        rule_version: str,
        summary: str = "",
    ) -> str:
        key = ("quality_check", check_id)
        return self._register(
            key,
            chapter_key,
            lambda code: EvidenceEntry(
                code=code,
                kind="quality_check",
                title=f"质量检查 {asset} / {rule_id}",
                version_label=rule_version,
                location_label=f"检查编号 {check_id[:8]}",
                excerpt=summary[:300],
                status="verified",
            ),
        )

    def add_data_batch(
        self,
        *,
        chapter_key: ChapterKey | None = None,
        batch_id: str,
        title: str,
        business_as_of: str = "",
    ) -> str:
        key = ("data_batch", batch_id)
        return self._register(
            key,
            chapter_key,
            lambda code: EvidenceEntry(
                code=code,
                kind="data_batch",
                title=f"数据批次 {title or batch_id}",
                version_label=batch_id,
                location_label=f"业务时点 {business_as_of}" if business_as_of else "已绑定批次",
                excerpt="",
                status="verified",
            ),
        )

    def entries(self) -> list[EvidenceEntry]:
        return [self._by_key[key] for key in self._order]


def _extract_card_dict(version: RequirementVersion) -> dict[str, Any]:
    try:
        card = versioning.card_for(version)
        return card.model_dump(mode="json")
    except (ValidationError, ValueError, TypeError):
        fields = version.fields if isinstance(version.fields, dict) else {}
        return {
            "goal": fields.get("goal", "") if isinstance(fields.get("goal"), str) else "",
            "audience_context": fields.get("audience_context", "")
            if isinstance(fields.get("audience_context"), str)
            else "",
            "project_codes": list(version.project_codes or []),
            "across_projects": fields.get("across_projects"),
            "scope_text": fields.get("scope_text", "")
            if isinstance(fields.get("scope_text"), str)
            else "",
            "data_categories": list(fields.get("data_categories", []))
            if isinstance(fields.get("data_categories"), list)
            else [],
            "expected_outputs": list(fields.get("expected_outputs", []))
            if isinstance(fields.get("expected_outputs"), list)
            else [],
            "audiences": list(fields.get("audiences", []))
            if isinstance(fields.get("audiences"), list)
            else [],
            "items": list(fields.get("items", [])) if isinstance(fields.get("items"), list) else [],
            "quality": fields.get("quality", {}) if isinstance(fields.get("quality"), dict) else {},
            "multiple_customers": bool(fields.get("multiple_customers", False)),
            "customer_codes": list(fields.get("customer_codes", []))
            if isinstance(fields.get("customer_codes"), list)
            else [],
            "period": fields.get("period", {}) if isinstance(fields.get("period"), dict) else {},
            "needs_quality_check": bool(fields.get("needs_quality_check", False)),
            "needs_delivery_rate": bool(fields.get("needs_delivery_rate", False)),
            "batch_id": version.data_batch_id,
        }


def _collect_clause_from_ref(
    registry: _EvidenceRegistry,
    ref: dict[str, Any],
    chapter_key: ChapterKey,
) -> str | None:
    if not isinstance(ref, dict):
        return None
    citation = ref.get("citation") if isinstance(ref.get("citation"), dict) else ref
    loc = ref.get("location") if isinstance(ref.get("location"), dict) else {}
    version_id = citation.get("version_id") or ref.get("version_id")
    region_id = citation.get("region_id") or ref.get("region_id") or loc.get("region_id")
    if not version_id or not region_id:
        return None
    return registry.add_clause(
        chapter_key=chapter_key,
        document_id=citation.get("document_id") or ref.get("document_id"),
        version_id=version_id,
        version_no=citation.get("version_no")
        or ref.get("version_no")
        or ref.get("document_version"),
        filename=citation.get("filename") or ref.get("filename"),
        region_id=region_id,
        start=citation.get("start") if citation.get("start") is not None else loc.get("start"),
        end=citation.get("end") if citation.get("end") is not None else loc.get("end"),
        excerpt=citation.get("excerpt") or loc.get("excerpt") or "",
        headings=citation.get("headings") or [],
        pages=citation.get("pages") or [],
        location_label=_format_location(citation.get("location"), citation.get("pages")),
        status=citation.get("status") or "verified",
        read_url=citation.get("read_url") or loc.get("read_url"),
    )


def revision_blocks(registry, story):
    blocks = []
    for plan in story["plans"]:
        codes = []
        for ref in plan["refs"]:
            if ref.get("asset"):
                code = registry.add_asset(
                    chapter_key="solution_reuse",
                    asset=ref["asset"],
                    asset_version=ref["asset_version"],
                    project_code=ref["project_code"],
                )
            else:
                code = _collect_clause_from_ref(registry, ref, "solution_reuse")
            if code:
                codes.append(code)
        blocks.append(
            _block(
                "ai_analysis",
                f"候选方案 V{plan['version']} · {plan['title']}",
                plan["reason"],
                plan["details"],
                codes,
                {"plan_version": plan["version"]},
            )
        )
    return blocks


def build_structured_snapshot(
    session: Session,
    actor_id: UUID,
    requirement_version: RequirementVersion,
    sections: dict[str, Any],
    *,
    diagnosis_status: str,
    sources: list[tuple[UUID, str | None]] | None = None,
    data_batch_fields: dict[str, list[str]] | None = None,
    data_check_ids: list[UUID] | None = None,
    report_version_id: UUID | None = None,
    citation_capture: dict[str, dict | None] | None = None,
) -> StructuredReportSnapshot:
    """Build deterministic 8-chapter structured report (FR-10 / T-24)."""
    card = _extract_card_dict(requirement_version)
    registry = _EvidenceRegistry()
    supplements: list[ReportSupplement] = []
    chapters_by_key: dict[ChapterKey, ReportChapter] = {}

    # Pre-register any explicit clause citations supplied in sections
    explicit_clause_codes: list[str] = []
    for raw_clause in sections.get("clause_citations") or []:
        code = _collect_clause_from_ref(registry, raw_clause, "evidence_and_versions")
        if code:
            explicit_clause_codes.append(code)

    # Register bound ReportEvidence documents
    bound_sources = list(sources or [])
    if not bound_sources and report_version_id is not None:
        bound_sources = [
            (entry.document_version_id, entry.field_code)
            for entry in access.report_sources(session, report_version_id)
        ]
    for doc_ver_id, field_code in bound_sources:
        doc_ver = session.get(DocumentVersion, doc_ver_id)
        if doc_ver is not None:
            registry.add_document(
                chapter_key="evidence_and_versions",
                document_id=doc_ver.document_id,
                version_id=doc_ver.id,
                version_no=doc_ver.version_no,
                filename=doc_ver.filename,
                field_code=field_code,
            )

    # Fetch bound data batch manifest & check history if accessible
    batch_manifest = None
    if requirement_version.data_batch_id:
        try:
            batch_manifest = batch_store.read_manifest(
                session,
                actor_id,
                requirement_version.project_codes,
                requirement_version.data_batch_id,
            )
        except Exception:
            batch_manifest = None
        if batch_manifest:
            registry.add_data_batch(
                chapter_key="data_assets",
                batch_id=batch_manifest["batch_id"],
                title=batch_manifest.get("title", batch_manifest["batch_id"]),
                business_as_of=batch_manifest.get("business_as_of", ""),
            )

    check_history: list[dict[str, Any]] = []
    if report_version_id is not None and requirement_version.data_batch_id:
        try:
            check_history = batch_tools.check_history(session, report_version_id)
        except Exception:
            check_history = []
    elif data_check_ids:
        try:
            rows = session.execute(
                select(
                    batch_tools.checks.c.id,
                    batch_tools.checks.c.checked_at,
                    batch_tools.checks.c.evidence,
                ).where(batch_tools.checks.c.id.in_(list(data_check_ids)))
            )
            check_history = [
                {"id": row.id, "checked_at": row.checked_at, **row.evidence} for row in rows
            ]
        except Exception:
            check_history = []
    for chk in check_history:
        registry.add_quality_check(
            chapter_key="data_assets",
            check_id=str(chk.get("check_id") or chk.get("id") or ""),
            asset=str(chk.get("asset") or "数据资产"),
            rule_id=str(chk.get("rule_id") or ""),
            rule_version=str(chk.get("rule_version") or "v1"),
            summary=str(chk.get("summary") or ""),
        )

    solution_fit = (
        sections.get("solution_fit") if isinstance(sections.get("solution_fit"), dict) else None
    )
    targeted_lookup = (
        sections.get("targeted_lookup")
        if isinstance(sections.get("targeted_lookup"), dict)
        else None
    )
    governance = (
        sections.get("governance") if isinstance(sections.get("governance"), dict) else None
    )
    source_resolutions = (
        sections.get("source_resolutions")
        if isinstance(sections.get("source_resolutions"), list)
        else []
    )
    audience_findings = (
        sections.get("audience_findings")
        if isinstance(sections.get("audience_findings"), list)
        else []
    )
    expert_gaps = (
        sections.get("expert_gaps") if isinstance(sections.get("expert_gaps"), dict) else {}
    )
    asset_observations = (
        sections.get("asset_observations")
        if isinstance(sections.get("asset_observations"), list)
        else []
    )
    summary_text = sections.get("summary") if isinstance(sections.get("summary"), str) else ""

    # ------------------------------------------------------------------
    # Chapter 2: 已确认需求 (confirmed_requirement)
    # ------------------------------------------------------------------
    req_details: list[str] = []
    if card.get("goal"):
        req_details.append(f"问题与目标：{card['goal']}")
    if card.get("audience_context"):
        req_details.append(f"使用者与业务场景：{card['audience_context']}")
    if card.get("project_codes"):
        scope_kind = "单项目"
        if card.get("across_projects"):
            scope_kind = "跨项目"
        elif len(card["project_codes"]) > 1:
            scope_kind = "分项目，未确认合并授权"
        req_details.append(f"项目范围（{scope_kind}）：{'、'.join(card['project_codes'])}")
    if card.get("scope_text"):
        req_details.append(f"范围原话：{card['scope_text']}")
    if card.get("data_categories"):
        cats = [CATEGORY_LABELS.get(c, c) for c in card["data_categories"]]
        req_details.append(f"数据类别：{'、'.join(cats)}")
    if card.get("expected_outputs"):
        outs = [OUTPUT_LABELS.get(o, o) for o in card["expected_outputs"]]
        req_details.append(f"预期诊断输出：{'、'.join(outs)}")
    if card.get("customer_codes"):
        req_details.append(f"客户范围：{'、'.join(card['customer_codes'])}")
    period = card.get("period") or {}
    if period.get("value"):
        req_details.append(f"统计期间：{period['value']}")
    if period.get("start") or period.get("end"):
        req_details.append(
            f"统计期间：{period.get('start') or '未指定'} 至 {period.get('end') or '未指定'}"
        )
    if requirement_version.data_batch_id:
        req_details.append(f"绑定数据批次：{requirement_version.data_batch_id}")

    ch2_blocks: list[ReportBlock] = [
        _block(
            "system_record",
            f"需求版本 V{requirement_version.version_no} 基本信息",
            summary=card.get("goal") or "已确认需求版本记录",
            details=req_details,
            metadata={
                "requirement_version_no": requirement_version.version_no,
                "project_codes": card.get("project_codes", []),
                "data_batch_id": requirement_version.data_batch_id,
            },
        )
    ]
    if card.get("audiences"):
        aud_lines = []
        for row in card["audiences"]:
            if not isinstance(row, dict):
                continue
            grain_text = GRAIN_LABELS.get(row.get("grain") or "", row.get("grain") or "未指定粒度")
            prio = "必须满足" if row.get("priority") == "required" else "可协商"
            projects = "、".join(row.get("project_codes") or [])
            aud_lines.append(
                f"{row.get('audience') or '未命名人群'} · {row.get('scope') or grain_text}"
                + (
                    f" · 客户范围：{'、'.join(row['customer_codes'])}"
                    if row.get("customer_codes")
                    else ""
                )
                + f"（{projects} · {grain_text} · {prio}）"
            )
        if aud_lines:
            ch2_blocks.append(
                _block(
                    "system_record",
                    "查看人群与数据粒度要求",
                    summary=f"共 {len(aud_lines)} 条已确认查看人群要求。",
                    details=aud_lines,
                )
            )
    if card.get("items"):
        item_lines = [
            f"{item.get('text', '')}"
            f"（{'必须满足' if item.get('priority') == 'required' else '可协商'}）"
            for item in card["items"]
            if isinstance(item, dict) and item.get("text")
        ]
        if item_lines:
            ch2_blocks.append(
                _block(
                    "system_record",
                    "需求条目与优先级",
                    summary=f"共 {len(item_lines)} 项已确认需求条目。",
                    details=item_lines,
                )
            )
    chapters_by_key["confirmed_requirement"] = ReportChapter(
        key="confirmed_requirement",
        order=2,
        title="已确认需求",
        status="populated",
        status_label=CHAPTER_STATUS_LABELS["populated"],
        blocks=ch2_blocks,
    )

    # ------------------------------------------------------------------
    # Chapter 3: 现有方案与复用建议 (solution_reuse) + 建设建议（待验证）
    # ------------------------------------------------------------------
    ch3_blocks: list[ReportBlock] = []
    ch3_supplements: list[ReportSupplement] = []
    fit_evidence_code_map: dict[str, str] = {}
    has_fit_conflict = False

    if story := sections.get("revision_comparison"):
        ch3_blocks.extend(revision_blocks(registry, story))
    if solution_fit:
        raw_evidence = solution_fit.get("evidence") or {}
        if isinstance(raw_evidence, dict):
            for ev_id, ev_obj in raw_evidence.items():
                code = _collect_clause_from_ref(registry, ev_obj, "solution_reuse")
                if code:
                    fit_evidence_code_map[ev_id] = code

        recs = solution_fit.get("recommendations") or []
        if recs:
            direct = diagnosis_status == "complete" and not solution_fit.get("pending_checks")
            rec_details = []
            rec_codes: list[str] = []
            for rec in recs:
                if not isinstance(rec, dict):
                    continue
                cand = rec.get("candidate", "候选方案")
                reason = rec.get("reason", "")
                rec_details.append(f"{cand}：{reason}")
                # Required conditions also need citations when there are no optional advantages.
                candidate = (solution_fit.get("candidates") or {}).get(cand) or {}
                for adv in candidate.get("strengths") or rec.get("advantages") or []:
                    if isinstance(adv, dict):
                        for ev_id in adv.get("evidence") or []:
                            if ev_id in fit_evidence_code_map:
                                rec_codes.append(fit_evidence_code_map[ev_id])
            if solution_fit.get("pending_checks"):
                rec_details.append("落地前仍需核实：" + "、".join(solution_fit["pending_checks"]))
            ch3_blocks.append(
                _block(
                    "ai_analysis",
                    "可直接复用方案推荐" if direct else "技术能力匹配建议（待核实）",
                    summary=f"已基于核实依据识别 {len(recs)} 个推荐复用候选方案。"
                    + ("" if direct else "仅限已核实的需求范围，不代表实施批准或数据授权。"),
                    details=rec_details,
                    evidence_codes=list(dict.fromkeys(rec_codes)),
                )
            )
        else:
            candidates = solution_fit.get("candidates") or {}
            if candidates:
                cand_lines = []
                cand_codes: list[str] = []
                for code_name, info in candidates.items():
                    if not isinstance(info, dict):
                        continue
                    strengths = [
                        s.get("label", "")
                        for s in (info.get("strengths") or [])
                        if isinstance(s, dict) and s.get("label")
                    ]
                    text = (
                        f"{code_name}：已核实支持 {'、'.join(dict.fromkeys(strengths))}"
                        if strengths
                        else f"{code_name}：当前依据不足以确认直接复用"
                    )
                    cand_lines.append(text)
                    for ev_id in info.get("sources") or []:
                        if ev_id in fit_evidence_code_map:
                            cand_codes.append(fit_evidence_code_map[ev_id])
                pending_checks = solution_fit.get("pending_checks") or []
                if pending_checks:
                    cand_lines.append("直接复用仍需核实：" + "、".join(pending_checks))
                ch3_blocks.append(
                    _block(
                        "ai_analysis",
                        "候选方案适配评估",
                        summary="当前依据尚未核实完全可直接复用的单一方案，已列出各候选能力与缺口。",
                        details=cand_lines,
                        evidence_codes=cand_codes,
                    )
                )

        # Check for conflicts inside solution_fit rows
        for fit_row in solution_fit.get("rows") or []:
            if not isinstance(fit_row, dict):
                continue
            for cell in (fit_row.get("cells") or {}).values():
                if not isinstance(cell, dict):
                    continue
                for cond in cell.get("conditions") or []:
                    if not isinstance(cond, dict):
                        continue
                    for scope_entry in cond.get("scopes") or []:
                        if isinstance(scope_entry, dict) and scope_entry.get("conflict"):
                            has_fit_conflict = True

        fit_gaps = solution_fit.get("gaps") or []
        if fit_gaps:
            gap_lines = []
            gap_codes: list[str] = []
            for gap in fit_gaps:
                if not isinstance(gap, dict):
                    continue
                cands = "、".join(gap.get("candidates") or []) or "尚无已核实候选"
                st = FIT_STATUS_LABELS.get(gap.get("status", ""), gap.get("status", ""))
                gap_lines.append(f"{cands} · {gap.get('label', '')}：{st}")
                for ev_id in gap.get("evidence") or []:
                    if ev_id in fit_evidence_code_map:
                        gap_codes.append(fit_evidence_code_map[ev_id])
            ch3_blocks.append(
                _block(
                    "gap",
                    "方案适配缺口与待核实条件",
                    summary=f"发现 {len(gap_lines)} 项必需条件缺口或待确认项。",
                    details=gap_lines,
                    evidence_codes=gap_codes,
                )
            )

        # T-24 On-demand supplement: 建设建议（待验证）
        concepts = solution_fit.get("concepts") or []
        if concepts:
            concept_blocks = []
            for concept in concepts:
                if not isinstance(concept, dict):
                    continue
                route = ROUTE_LABELS.get(concept.get("kind", ""), concept.get("kind", "建设方案"))
                details = []
                if concept.get("assumptions"):
                    details.append(f"前提假设：{'；'.join(concept['assumptions'])}")
                if concept.get("verifications"):
                    details.append(f"待验证事项：{'；'.join(concept['verifications'])}")
                if concept.get("reviews"):
                    details.append(f"需人工评审角色：{'、'.join(concept['reviews'])}")
                concept_blocks.append(
                    _block(
                        "ai_analysis",
                        f"概念性路线：{route}（待验证）",
                        summary=(
                            "当前为 AI 概念性建设建议，未经人工评审或实施验证，不构成最终实施决策。"
                        ),
                        details=details,
                    )
                )
            sup = ReportSupplement(
                key="conceptual_design",
                title=SUPPLEMENT_TITLES["conceptual_design"][0],
                chapter_key="solution_reuse",
                trigger_reason="存在概念性建设路线建议（当前无直接复用方案或需局部改造/组合复用）",
                blocks=concept_blocks,
            )
            ch3_supplements.append(sup)
            supplements.append(sup)

    if not ch3_supplements and "design" in (card.get("expected_outputs") or []):
        sup = ReportSupplement(
            key="conceptual_design",
            title=SUPPLEMENT_TITLES["conceptual_design"][0],
            chapter_key="solution_reuse",
            trigger_reason="已确认需求的预期输出包含“建设建议”",
            blocks=[
                _block(
                    "gap",
                    "建设建议尚待补充核实",
                    summary="当前已确认需求要求输出建设建议，但尚未生成经依据支撑的概念性路线，需补齐方案边界后人工评审。",
                )
            ],
        )
        ch3_supplements.append(sup)
        supplements.append(sup)

    if ch3_blocks or ch3_supplements:
        ch3_status: ChapterStatus = "populated"
        ch3_empty = None
    elif (
        card.get("expected_outputs")
        and "reuse" not in card["expected_outputs"]
        and "design" not in card["expected_outputs"]
    ):
        ch3_status = "not_applicable"
        ch3_empty = "不适用：本次已确认需求未包含“复用方案”或“建设建议”诊断输出。"
    elif diagnosis_status != "complete":
        ch3_status = "incomplete"
        ch3_empty = "未完成：诊断尚未完成，暂未形成完整的现有方案适配与复用结论。"
    else:
        ch3_status = "no_result"
        ch3_empty = "未检索到：当前授权范围内未检索到可核实的现有系统能力说明或可复用方案。"

    chapters_by_key["solution_reuse"] = ReportChapter(
        key="solution_reuse",
        order=3,
        title="现有方案与复用建议",
        status=ch3_status,
        status_label=CHAPTER_STATUS_LABELS[ch3_status],
        empty_reason=ch3_empty,
        blocks=ch3_blocks,
        supplements=ch3_supplements,
    )

    # ------------------------------------------------------------------
    # Chapter 4: 数据资产与可用性 (data_assets) + 质量数据用途 + 统计口径与覆盖
    # ------------------------------------------------------------------
    ch4_blocks: list[ReportBlock] = []
    ch4_supplements: list[ReportSupplement] = []
    batch_codes: list[str] = []

    if batch_manifest:
        b_code = registry.add_data_batch(
            chapter_key="data_assets",
            batch_id=batch_manifest["batch_id"],
            title=batch_manifest.get("title", batch_manifest["batch_id"]),
            business_as_of=batch_manifest.get("business_as_of", ""),
        )
        batch_codes.append(b_code)
        b_title = batch_manifest.get("title", batch_manifest["batch_id"])
        asset_lines = [
            f"数据批次：{b_title}（{batch_manifest['batch_id']}）",
            f"业务时点：{batch_manifest.get('business_as_of', '未标注')}",
        ]
        raw_assets = batch_manifest.get("assets")
        if isinstance(raw_assets, dict):
            for asset_name, asset_item in sorted(raw_assets.items()):
                if isinstance(asset_item, dict):
                    a_ver = asset_item.get("version", asset_item.get("asset_version", ""))
                    asset_lines.append(f"资产 {asset_name} · 版本 {a_ver}")
        elif isinstance(raw_assets, list):
            for asset_item in raw_assets:
                if isinstance(asset_item, dict):
                    a_type = asset_item.get("asset_type", "")
                    a_ver = asset_item.get("asset_version", "")
                    asset_lines.append(f"资产 {a_type} · 版本 {a_ver}")
        ch4_blocks.append(
            _block(
                "system_record",
                "已绑定数据批次与资产版本",
                summary=f"报告绑定固定数据批次 {batch_manifest['batch_id']}。",
                details=asset_lines,
                evidence_codes=batch_codes,
            )
        )

    if data_batch_fields:
        field_lines = [
            f"{asset_name}：{'、'.join(fields)}"
            for asset_name, fields in sorted(data_batch_fields.items())
            if fields
        ]
        if field_lines:
            ch4_blocks.append(
                _block(
                    "system_record",
                    "报告引用的受控资产字段",
                    summary="以下字段均已按当前账号及项目授权范围校验。",
                    details=field_lines,
                    evidence_codes=batch_codes,
                )
            )

    partial_stats_details: list[str] = []
    for obs in asset_observations:
        if not isinstance(obs, dict):
            continue
        tool_name = str(obs.get("tool") or "assets")
        status_val = str(obs.get("status") or "ok")
        obs_codes: list[str] = []
        for ref in obs.get("evidence_refs") or []:
            if not isinstance(ref, dict):
                continue
            if ref.get("kind") == "asset":
                obs_codes.append(
                    registry.add_asset(
                        chapter_key="data_assets",
                        project_code=str(ref.get("project_code") or ""),
                        asset=str(ref.get("asset") or ""),
                        asset_version=str(ref.get("asset_version") or ""),
                    )
                )
            elif ref.get("kind") == "quality_check":
                obs_codes.append(
                    registry.add_quality_check(
                        chapter_key="data_assets",
                        check_id=str(ref.get("check_id") or ""),
                        asset=str(ref.get("asset") or ""),
                        rule_id=str(ref.get("rule_id") or ""),
                        rule_version=str(ref.get("rule_version") or "v1"),
                    )
                )
        limitations = [str(item) for item in (obs.get("limitations") or []) if item]
        if tool_name == "statistics" and (limitations or status_val != "ok" or obs.get("partial")):
            partial_stats_details.extend(
                limitations or [str(obs.get("summary") or "统计结果仅覆盖部分可读项目或记录")]
            )
        ch4_blocks.append(
            _block(
                "ai_analysis" if status_val == "ok" else "gap",
                str(obs.get("title") or f"数据资产核验（{tool_name}）"),
                summary=str(obs.get("summary") or ""),
                details=limitations,
                evidence_codes=obs_codes,
            )
        )

    if check_history:
        chk_lines = [
            f"{chk.get('asset', '资产')} · 规则 {chk.get('rule_id', '')}"
            f"（{chk.get('rule_version', '')}）：{chk.get('status', '')}"
            for chk in check_history
        ]
        ch4_blocks.append(
            _block(
                "ai_analysis",
                "数据质量检查结果",
                summary=f"共绑定 {len(check_history)} 项数据质量检查记录。",
                details=chk_lines,
            )
        )

    # T-24 On-demand supplement: 质量数据用途与规范适用性
    quality_card = card.get("quality") if isinstance(card.get("quality"), dict) else {}
    involves_quality = (
        "quality" in (card.get("data_categories") or [])
        or bool(card.get("needs_quality_check"))
        or bool(quality_card.get("operations"))
        or bool(quality_card.get("authoritative_system"))
        or bool(quality_card.get("unknowns"))
        or bool(check_history)
    )
    if involves_quality:
        q_ops = [QUALITY_OP_LABELS.get(op, op) for op in (quality_card.get("operations") or [])]
        q_details = [
            f"质量数据操作方式：{'、'.join(q_ops) if q_ops else '未明确（待核实）'}",
            f"权威记录系统：{quality_card.get('authoritative_system') or '未明确（待核实）'}",
        ]
        if quality_card.get("other"):
            q_details.append(f"其他质量操作说明：{quality_card['other']}")
        if quality_card.get("unknowns"):
            q_details.append(f"质量用途待确认事项：{quality_card['unknowns']}")
        q_blocks = [
            _block(
                "ai_analysis",
                "质量数据用途与权威记录核对",
                summary="需求涉及质量状态数据或质量规则检查，须结合权威记录系统及现行质量管理规范判定适用性。",
                details=q_details,
            )
        ]
        if (
            not q_ops
            or quality_card.get("unknowns")
            or not quality_card.get("authoritative_system")
        ):
            q_blocks.append(
                _block(
                    "gap",
                    "质量数据规范适用性待核实",
                    summary="质量操作方式或权威记录系统仍存在未明确项，结论保持待核实并需对应负责人复核。",
                )
            )
        sup = ReportSupplement(
            key="quality_data_usage",
            title=SUPPLEMENT_TITLES["quality_data_usage"][0],
            chapter_key="data_assets",
            trigger_reason="已确认需求涉及质量数据类别、质量操作用途或质量检查",
            blocks=q_blocks,
        )
        ch4_supplements.append(sup)
        supplements.append(sup)

    # T-24 On-demand supplement: 统计口径与覆盖说明
    coverage_notes: list[str] = []
    if batch_manifest and isinstance(batch_manifest.get("coverage_notes"), list):
        coverage_notes.extend(str(n) for n in batch_manifest["coverage_notes"] if n)
    if isinstance(sections.get("statistics_coverage"), dict):
        cov = sections["statistics_coverage"]
        if cov.get("summary"):
            partial_stats_details.append(str(cov["summary"]))
        for note in cov.get("notes") or []:
            if note:
                coverage_notes.append(str(note))
    if coverage_notes or partial_stats_details:
        stat_details = list(dict.fromkeys([*partial_stats_details, *coverage_notes]))
        sup = ReportSupplement(
            key="partial_statistics",
            title=SUPPLEMENT_TITLES["partial_statistics"][0],
            chapter_key="data_assets",
            trigger_reason="存在部分统计、批次覆盖说明或统计口径限制",
            blocks=[
                _block(
                    "gap" if partial_stats_details else "ai_analysis",
                    "统计范围与口径说明",
                    summary="统计结论仅反映已授权且在当前批次覆盖范围内的数据记录，未覆盖项不推算为全量结果。",
                    details=stat_details,
                    evidence_codes=batch_codes,
                )
            ],
        )
        ch4_supplements.append(sup)
        supplements.append(sup)

    if ch4_blocks or ch4_supplements:
        ch4_status: ChapterStatus = "populated"
        ch4_empty = None
    elif (
        card.get("expected_outputs")
        and "assets" not in card["expected_outputs"]
        and "preview" not in card["expected_outputs"]
        and not card.get("needs_quality_check")
        and not card.get("needs_delivery_rate")
        and not requirement_version.data_batch_id
    ):
        ch4_status = "not_applicable"
        ch4_empty = (
            "不适用：本次已确认需求未绑定数据批次，且未要求数据资产、样例预览或质量/统计核验。"
        )
    elif diagnosis_status != "complete":
        ch4_status = "incomplete"
        ch4_empty = "未完成：数据资产核验尚未完成，已保留当前已知状态。"
    else:
        ch4_status = "no_result"
        ch4_empty = "未检索到：当前授权项目范围内未检索到可用的数据资产或批次记录。"

    chapters_by_key["data_assets"] = ReportChapter(
        key="data_assets",
        order=4,
        title="数据资产与可用性",
        status=ch4_status,
        status_label=CHAPTER_STATUS_LABELS[ch4_status],
        empty_reason=ch4_empty,
        blocks=ch4_blocks,
        supplements=ch4_supplements,
    )

    # ------------------------------------------------------------------
    # Chapter 5: 风险与处理建议 (risks_and_actions) + 资料冲突与采用理由
    # ------------------------------------------------------------------
    ch5_blocks: list[ReportBlock] = []
    ch5_supplements: list[ReportSupplement] = []
    conflict_blocks: list[ReportBlock] = []

    if governance:
        risk = governance.get("risk") if isinstance(governance.get("risk"), dict) else {}
        risk_items = risk.get("items") or []
        if risk_items:
            level_label = RISK_LEVEL_LABELS.get(risk.get("level", ""), risk.get("level", "待评估"))
            r_details = []
            r_codes: list[str] = []
            for item in risk_items:
                if not isinstance(item, dict):
                    continue
                item_level = RISK_LEVEL_LABELS.get(item.get("level", ""), item.get("level", ""))
                item_title = item.get("title") or item.get("category") or "风险项"
                r_details.append(f"[{item_level}] {item_title}：{item.get('reason', '')}")
                for ref in item.get("evidence_refs") or []:
                    code = _collect_clause_from_ref(registry, ref, "risks_and_actions")
                    if code:
                        r_codes.append(code)
            ch5_blocks.append(
                _block(
                    "ai_analysis",
                    f"风险定级与处理建议（整体：{level_label}）",
                    summary=risk.get("summary") or f"共识别 {len(risk_items)} 项治理与合规风险。",
                    details=r_details,
                    evidence_codes=r_codes,
                    metadata={"risk_level": risk.get("level")},
                )
            )
        review_eval = governance.get("review") if isinstance(governance.get("review"), dict) else {}
        triggered_roles = review_eval.get("triggered_roles") or []
        if triggered_roles:
            role_details = []
            role_codes: list[str] = []
            for trig in triggered_roles:
                if not isinstance(trig, dict):
                    continue
                r_label = trig.get("role_label") or ROLE_LABELS.get(
                    trig.get("role", ""), trig.get("role", "")
                )
                reasons = "；".join(trig.get("reasons") or [])
                role_details.append(f"{r_label}：{reasons}")
                for ref in trig.get("evidence_refs") or []:
                    code = _collect_clause_from_ref(registry, ref, "risks_and_actions")
                    if code:
                        role_codes.append(code)
            ch5_blocks.append(
                _block(
                    "ai_analysis",
                    "风险规则触发的必需人工审核要求",
                    summary=f"按当前生效规则，本报告触发 {len(triggered_roles)} 项必需审核角色。",
                    details=role_details,
                    evidence_codes=role_codes,
                )
            )

    missing_aud = [
        f
        for f in audience_findings
        if isinstance(f, dict) and f.get("status") == "authorization_missing"
    ]
    if missing_aud:
        ch5_blocks.append(
            _block(
                "gap",
                "查看人群授权依据缺口",
                summary=(
                    f"共有 {len(missing_aud)} 条查看人群要求缺少授权依据，"
                    "建议按已核实的汇总范围调整或补充授权依据。"
                ),
                details=[
                    f"需求行 {f.get('row_id')}：缺少授权依据"
                    for f in missing_aud
                    if f.get("row_id")
                ],
            )
        )

    for res in source_resolutions:
        if not isinstance(res, dict):
            continue
        state = res.get("state")
        res_codes: list[str] = []
        for adopted in res.get("adopted") or []:
            code = _collect_clause_from_ref(registry, adopted, "risks_and_actions")
            if code:
                res_codes.append(code)
        for considered in res.get("considered") or []:
            code = _collect_clause_from_ref(registry, considered, "risks_and_actions")
            if code:
                res_codes.append(code)
        unverified = res.get("unverified_claim")
        if isinstance(unverified, dict):
            code = _collect_clause_from_ref(registry, unverified, "risks_and_actions")
            if code:
                res_codes.append(code)
        if state == "conflict":
            p_code = res.get("project_code", "")
            conflict_details = [
                f"事项与项目：{p_code} · {res.get('topic', '')} / {res.get('fact_key', '')}",
                f"冲突说明：{res.get('reason', '存在不同来源说法，尚未按规则消解')}",
            ]
            for item in res.get("considered") or []:
                if isinstance(item, dict):
                    conflict_details.append(
                        f"候选说法（{item.get('source_kind', '')}）：{item.get('value', '')}"
                    )
            conflict_blocks.append(
                _block(
                    "gap",
                    f"来源冲突：{res.get('topic', '')} / {res.get('fact_key', '')}",
                    summary="已并列保留各方说法，待人工核实确认，相关结论保持待确认。",
                    details=conflict_details,
                    evidence_codes=res_codes,
                )
            )
        elif state == "confirmed":
            adopted_vals = [
                f"{item.get('source_kind', '')}：{item.get('value', '')}"
                for item in (res.get("adopted") or [])
                if isinstance(item, dict)
            ]
            ch5_blocks.append(
                _block(
                    "ai_analysis",
                    f"来源规则采用依据：{res.get('topic', '')} / {res.get('fact_key', '')}",
                    summary=res.get("reason") or "已按生效来源优先级规则采用依据。",
                    details=adopted_vals,
                    evidence_codes=res_codes,
                )
            )
        elif state == "needs_verification":
            ch5_blocks.append(
                _block(
                    "gap",
                    f"单一来源待核实：{res.get('topic', '')} / {res.get('fact_key', '')}",
                    summary=(
                        unverified.get("presentation")
                        if isinstance(unverified, dict) and unverified.get("presentation")
                        else res.get("reason") or "尚无适用来源规则，该依据标记为待核实。"
                    ),
                    evidence_codes=res_codes,
                )
            )

    if has_fit_conflict and not conflict_blocks:
        conflict_blocks.append(
            _block(
                "gap",
                "方案能力说明存在资料冲突",
                summary="方案适配矩阵中存在未消解的来源冲突条件，相关判断已标为待核实。",
            )
        )
    if targeted_lookup:
        for step in targeted_lookup.get("history") or []:
            if isinstance(step, dict):
                after = step.get("after") or {}
                if isinstance(after, dict) and after.get("status") == "conflict":
                    target = step.get("target") or {}
                    conflict_blocks.append(
                        _block(
                            "gap",
                            f"补查冲突：{target.get('label', '未知项')}",
                            summary="定向补查仍存在未消解冲突，需人工核实。",
                        )
                    )

    # T-24 On-demand supplement: 资料冲突与采用理由
    if conflict_blocks:
        sup = ReportSupplement(
            key="source_conflicts",
            title=SUPPLEMENT_TITLES["source_conflicts"][0],
            chapter_key="risks_and_actions",
            trigger_reason="检索或规则判定中存在资料冲突，须并列记录不同说法、来源与采用/待核实理由",
            blocks=conflict_blocks,
        )
        ch5_supplements.append(sup)
        supplements.append(sup)

    if ch5_blocks or ch5_supplements:
        ch5_status: ChapterStatus = "populated"
        ch5_empty = None
    elif diagnosis_status != "complete":
        ch5_status = "incomplete"
        ch5_empty = "未完成：诊断尚未完成，风险评估与处理建议可能不完整。"
    else:
        ch5_status = "no_result"
        ch5_empty = "未检索到：当前规则与授权依据范围内未识别出需特别提示的风险项。"

    chapters_by_key["risks_and_actions"] = ReportChapter(
        key="risks_and_actions",
        order=5,
        title="风险与处理建议",
        status=ch5_status,
        status_label=CHAPTER_STATUS_LABELS[ch5_status],
        empty_reason=ch5_empty,
        blocks=ch5_blocks,
        supplements=ch5_supplements,
    )

    # ------------------------------------------------------------------
    # Chapter 6: 待确认事项与诊断局限 (open_items_and_limitations)
    # ------------------------------------------------------------------
    ch6_blocks: list[ReportBlock] = []
    if diagnosis_status != "complete":
        ch6_blocks.append(
            _block(
                "gap",
                "诊断状态局限（未完成 / 草稿）",
                summary="本次诊断尚未全部完成，报告仅反映截至生成时已获取的授权依据，不完整诊断不能整体通过人工审核。",
            )
        )
    if targeted_lookup:
        for vp in targeted_lookup.get("verified_policies") or []:
            if isinstance(vp, dict):
                finding = vp.get("finding") or {}
                for ev in finding.get("evidence") or []:
                    if isinstance(ev, dict) and ev.get("kind") == "clause":
                        _collect_clause_from_ref(registry, ev, "open_items_and_limitations")
        for step in targeted_lookup.get("history") or []:
            if not isinstance(step, dict):
                continue
            for ev in (
                (step.get("before") or {}).get("evidence", [])
                + (step.get("after") or {}).get("evidence", [])
                + (step.get("inspected") or [])
            ):
                if isinstance(ev, dict) and ev.get("kind") == "clause":
                    _collect_clause_from_ref(registry, ev, "open_items_and_limitations")
        unresolved = targeted_lookup.get("unresolved") or []
        if unresolved:
            ch6_blocks.append(
                _block(
                    "gap",
                    "定向补查未闭环缺口",
                    summary=f"定向补查结束后仍有 {len(unresolved)} 项未核实缺口。",
                    details=[
                        f"{g.get('label', '未知缺口')}（专家：{g.get('expert', '')}）"
                        for g in unresolved
                        if isinstance(g, dict)
                    ],
                )
            )
        if targeted_lookup.get("clarification"):
            ch6_blocks.append(
                _block(
                    "gap",
                    "待用户澄清事项",
                    summary=str(targeted_lookup["clarification"]),
                )
            )
    if expert_gaps:
        exp_lines = [
            f"{expert}：{'；'.join(gaps)}"
            for expert, gaps in expert_gaps.items()
            if isinstance(gaps, list) and gaps
        ]
        if exp_lines:
            ch6_blocks.append(
                _block(
                    "gap",
                    "专家执行过程缺口与局限",
                    summary="部分专家在检索或核验过程中遇到无结果、权限边界或执行受限。",
                    details=exp_lines,
                )
            )
    if solution_fit and solution_fit.get("limitations"):
        ch6_blocks.append(
            _block(
                "gap",
                "方案适配核验局限",
                summary="以下局限会影响复用建议的完备性：",
                details=[str(msg) for msg in solution_fit["limitations"] if msg],
            )
        )
    if missing_aud:
        ch6_blocks.append(
            _block(
                "gap",
                "待确认的查看人群授权边界",
                summary="存在缺少授权依据的明细查看需求行，需补充授权或改按汇总范围重拟新版。",
            )
        )

    if ch6_blocks:
        ch6_status: ChapterStatus = "populated"
        ch6_empty = None
    else:
        ch6_status = "no_result"
        ch6_empty = "无未闭环事项：本版本诊断已完成，当前未识别出额外的待确认事项或诊断局限。"

    chapters_by_key["open_items_and_limitations"] = ReportChapter(
        key="open_items_and_limitations",
        order=6,
        title="待确认事项与诊断局限",
        status=ch6_status,
        status_label=CHAPTER_STATUS_LABELS[ch6_status],
        empty_reason=ch6_empty,
        blocks=ch6_blocks,
    )

    # ------------------------------------------------------------------
    # Chapter 7: 后续行动与人工审核 (next_steps_and_review)
    # Note: Human review status & opinions are hydrated live in assemble_web_report()!
    # ------------------------------------------------------------------
    ch7_blocks: list[ReportBlock] = []
    ai_actions: list[str] = []
    if missing_aud:
        ai_actions.append(
            "对缺少授权依据的明细查看行，可按已核实的汇总范围起草新版需求并重新诊断。"
        )
    if governance and (governance.get("review") or {}).get("triggered_roles"):
        roles = [
            trig.get("role_label") or ROLE_LABELS.get(trig.get("role", ""), trig.get("role", ""))
            for trig in governance["review"]["triggered_roles"]
            if isinstance(trig, dict)
        ]
        ai_actions.append(f"提交并完成必需人工审核：{'、'.join(dict.fromkeys(roles))}。")
    if diagnosis_status != "complete":
        ai_actions.append(
            "补齐缺失证据或澄清待确认事项后发起新版诊断，不完整版本不可整体审核通过。"
        )
    if ai_actions:
        ch7_blocks.append(
            _block(
                "ai_analysis",
                "AI 建议的后续行动",
                summary="以下行动项由 AI 依据当前诊断结果整理，最终决策以人工审核结论为准。",
                details=ai_actions,
            )
        )

    chapters_by_key["next_steps_and_review"] = ReportChapter(
        key="next_steps_and_review",
        order=7,
        title="后续行动与人工审核",
        status="populated" if ch7_blocks else "no_result",
        status_label=CHAPTER_STATUS_LABELS["populated" if ch7_blocks else "no_result"],
        empty_reason=None
        if ch7_blocks
        else "暂无 AI 行动建议；人工审核状态与意见以本报告版本实时审核记录为准。",
        blocks=ch7_blocks,
    )

    # ------------------------------------------------------------------
    # Chapter 1: 诊断摘要 (diagnosis_summary)
    # ------------------------------------------------------------------
    diag_label = DIAGNOSIS_STATUS_LABELS.get(diagnosis_status, diagnosis_status)
    ch1_blocks: list[ReportBlock] = [
        _block(
            "ai_analysis",
            "AI 诊断核心摘要",
            summary=summary_text
            or (
                f"针对需求 V{requirement_version.version_no}"
                f"（{card.get('goal') or '业务诊断'}）的 AI 诊断状态为“{diag_label}”。"
                "AI 诊断完成与人工审核完成分开，本摘要不代表人工审核结论。"
            ),
            details=[
                f"AI 诊断状态：{diag_label}",
                f"项目范围：{'、'.join(card.get('project_codes') or []) or '未指定'}",
                f"已触发按需补充小节：{'、'.join(s.title for s in supplements) or '无'}",
            ],
            evidence_codes=explicit_clause_codes,
        )
    ]
    if ch6_blocks:
        ch1_blocks.append(
            _block(
                "gap",
                "关键缺口与风险提示",
                summary=f"本版本存在 {len(ch6_blocks)} 类待确认事项或局限，详见第 6 章。",
            )
        )
    chapters_by_key["diagnosis_summary"] = ReportChapter(
        key="diagnosis_summary",
        order=1,
        title="诊断摘要",
        status="populated",
        status_label=CHAPTER_STATUS_LABELS["populated"],
        blocks=ch1_blocks,
    )

    # ------------------------------------------------------------------
    # Chapter 8: 证据与版本记录 (evidence_and_versions)
    # ------------------------------------------------------------------
    # Hydrate and deduplicate published knowledge clauses + dependent appendices at snapshot time
    evidence_entries, code_remap = _hydrate_clause_evidence(
        session, actor_id, registry.entries(), citation_capture=citation_capture
    )
    for ch_key, ch_obj in list(chapters_by_key.items()):
        remapped_blocks = [
            b.model_copy(update={"evidence_codes": _remap_codes(b.evidence_codes, code_remap)})
            for b in ch_obj.blocks
        ]
        remapped_sups = [
            sup.model_copy(
                update={
                    "blocks": [
                        b.model_copy(
                            update={"evidence_codes": _remap_codes(b.evidence_codes, code_remap)}
                        )
                        for b in sup.blocks
                    ]
                }
            )
            for sup in ch_obj.supplements
        ]
        chapters_by_key[ch_key] = ch_obj.model_copy(
            update={"blocks": remapped_blocks, "supplements": remapped_sups}
        )
    supplements = [sup for ch in chapters_by_key.values() for sup in ch.supplements]

    ch8_blocks: list[ReportBlock] = []
    if evidence_entries:
        ch8_blocks.append(
            _block(
                "system_record",
                "已引用证据清单",
                summary=(
                    f"共收录 {len(evidence_entries)} 条去重后的版本化证据记录"
                    f"（E-001 至 E-{len(evidence_entries):03d}）。"
                ),
                evidence_codes=[entry.code for entry in evidence_entries],
            )
        )
        ch8_status: ChapterStatus = "populated"
        ch8_empty = None
    else:
        ch8_status = "no_result"
        ch8_empty = "未检索到：本报告版本生成过程未引用外部知识条款、附件或数据批次证据。"
    chapters_by_key["evidence_and_versions"] = ReportChapter(
        key="evidence_and_versions",
        order=8,
        title="证据与版本记录",
        status=ch8_status,
        status_label=CHAPTER_STATUS_LABELS[ch8_status],
        empty_reason=ch8_empty,
        blocks=ch8_blocks,
    )

    ordered_chapters = [chapters_by_key[key] for key, _, _ in CORE_CHAPTER_DEFINITIONS]
    return StructuredReportSnapshot(
        chapters=ordered_chapters,
        supplements=supplements,
        evidence=evidence_entries,
        requirement_summary={
            "requirement_version_no": requirement_version.version_no,
            "goal": card.get("goal", ""),
            "project_codes": card.get("project_codes", []),
            "data_batch_id": requirement_version.data_batch_id,
        },
    )


def _load_human_review(session: Session, report_version_id: UUID) -> HumanReviewSummary:
    task = session.scalar(
        select(ReviewTask).where(ReviewTask.report_version_id == report_version_id)
    )
    if task is None:
        return HumanReviewSummary(
            task_id=None,
            status="not_triggered",
            status_label=REVIEW_STATUS_LABELS["not_triggered"],
        )

    items = list(
        session.scalars(
            select(ReviewItem).where(ReviewItem.task_id == task.id).order_by(ReviewItem.id)
        )
    )
    item_ids = [item.id for item in items]
    opinions_rows: list[ReviewOpinion] = []
    if item_ids:
        opinions_rows = list(
            session.scalars(
                select(ReviewOpinion)
                .where(ReviewOpinion.review_item_id.in_(item_ids))
                .order_by(ReviewOpinion.created_at, ReviewOpinion.id)
            )
        )
    pause_rows = list(
        session.scalars(
            select(ReviewPauseReason)
            .where(ReviewPauseReason.review_task_id == task.id)
            .order_by(ReviewPauseReason.paused_at)
        )
    )

    account_ids = {item.assignee_id for item in items if item.assignee_id is not None} | {
        op.author_id for op in opinions_rows
    }
    usernames: dict[UUID, str] = {}
    if account_ids:
        usernames = {
            acc.id: acc.username
            for acc in session.scalars(select(Account).where(Account.id.in_(account_ids)))
        }

    item_by_id = {item.id: item for item in items}
    item_views = [
        HumanReviewItemView(
            id=item.id,
            role=item.role,
            role_label=ROLE_LABELS.get(item.role, item.role),
            assignee_id=item.assignee_id,
            assignee_name=usernames.get(item.assignee_id) if item.assignee_id else None,
            project_codes=list(item.project_codes or []),
            status=item.status,
            unassigned_reason=item.unassigned_reason,
            reasons=list(item.reasons or []),
            due_at=item.due_at,
            closed_at=item.closed_at,
        )
        for item in items
    ]
    opinion_views = [
        HumanOpinionView(
            id=op.id,
            role=item_by_id[op.review_item_id].role,
            role_label=ROLE_LABELS.get(
                item_by_id[op.review_item_id].role, item_by_id[op.review_item_id].role
            ),
            asset_code=op.asset_code,
            author_id=op.author_id,
            author_name=usernames.get(op.author_id, str(op.author_id)),
            action=op.action,
            action_label=ACTION_LABELS.get(op.action, op.action),
            comments=op.comments,
            missing_materials=list(op.missing_materials or []),
            required_conditions=list(op.required_conditions or []),
            evidence_basis=list(op.evidence_basis or []),
            created_at=op.created_at,
        )
        for op in opinions_rows
    ]

    effective_status = task.status
    if effective_status == "in_review" and items and all(i.status == "unassigned" for i in items):
        effective_status = "pending_assignment"

    return HumanReviewSummary(
        task_id=task.id,
        status=effective_status,
        status_label=REVIEW_STATUS_LABELS.get(effective_status, effective_status),
        closed_at=task.closed_at,
        withdraw_reason=task.withdraw_reason,
        close_reason=task.close_reason,
        items=item_views,
        opinions=opinion_views,
        pause_reasons=[
            {
                "id": str(pr.id),
                "source_kind": pr.source_kind,
                "reason_summary": pr.reason,
                "active": pr.active,
                "resumed_at": pr.resolved_at.isoformat() if pr.resolved_at else None,
            }
            for pr in pause_rows
        ],
    )


def _remap_codes(codes: list[str], code_remap: dict[str, list[str]]) -> list[str]:
    result: list[str] = []
    for code in codes:
        for mapped in code_remap.get(code, []):
            if mapped not in result:
                result.append(mapped)
    return result


def _sufficient_excerpt(text: str, start: int, end: int, cited_excerpt: str) -> str:
    """Preserve clause/appendix qualifiers (role, grain, scope, exceptions) up to 300 chars."""
    clean = (text or "").strip()
    if clean and len(clean) <= 300:
        return clean
    candidate = (cited_excerpt or text[start:end] or clean).strip()
    return candidate[:300]


def _hydrate_clause_evidence(
    session: Session,
    actor_id: UUID,
    evidence_entries: list[EvidenceEntry],
    *,
    enforce_non_clause_access: bool = False,
    readable_document_keys: frozenset[tuple[UUID, str]] | None = None,
    data_batch_readable: bool = True,
    citation_capture: dict[str, dict | None] | None = None,
) -> tuple[list[EvidenceEntry], dict[str, list[str]]]:
    """Verify clauses against published_scope, expand published appendices, and deduplicate."""
    clause_version_ids = {
        entry.version_id
        for entry in evidence_entries
        if entry.kind == "knowledge_clause" and entry.version_id is not None
    }
    visible_by_key: dict[tuple[UUID, str], dict[str, Any]] = {}
    if clause_version_ids:
        rows = (
            session.execute(
                published_scope(actor_id, current=False).where(
                    KnowledgeRegion.version_id.in_(clause_version_ids)
                )
            )
            .mappings()
            .all()
        )
        visible_by_key = {(row["version_id"], row["id"]): dict(row) for row in rows}
    doc_citations_cache: dict[UUID, DocumentCitations | None] = {}

    def _citations_for(vid: UUID) -> DocumentCitations | None:
        if vid not in doc_citations_cache:
            try:
                doc_citations_cache[vid] = DocumentCitations(session, actor_id, vid)
            except Exception:
                doc_citations_cache[vid] = None
        return doc_citations_cache[vid]

    def _build_clause_fields(
        region: dict[str, Any],
        *,
        version_id: UUID,
        region_id: str,
        start: int | None,
        end: int | None,
        fallback_excerpt: str,
        fallback_headings: list[str],
        fallback_pages: list[int],
        fallback_location: str,
        fallback_status: str,
    ) -> tuple[dict[str, Any], list[ClauseReference], dict | None]:
        text = region["text"] or ""
        s = start if start is not None else 0
        e = end if end is not None else min(s + 300, len(text))
        if not (0 <= s < e <= len(text)) or not text[s:e].strip():
            s = 0
            e = min(300, len(text))
        dc = _citations_for(version_id)
        citation_data = None
        if dc is not None and e > s:
            try:
                citation_data = dc.cite(region_id, s, e)
            except Exception:
                citation_data = None

        pages = list(region.get("pages") or fallback_pages or [])
        headings = (
            list(citation_data.get("headings") or [])
            if citation_data is not None
            else list(fallback_headings or [])
        )
        location_label = (
            _format_location(citation_data.get("location"), pages)
            if citation_data is not None
            else _format_location(None, pages) or fallback_location or region_id
        )
        if not location_label:
            location_label = region.get("label") or region_id
        if region.get("label") and region["label"] not in location_label:
            location_label = f"{region['label']}（{location_label}）"
        read_url = (
            citation_data["read_url"]
            if citation_data is not None
            else link(region, s, e if e > s else None)
        )
        cited_excerpt = citation_data["excerpt"] if citation_data is not None else fallback_excerpt
        excerpt = _sufficient_excerpt(text, s, e, cited_excerpt)

        deps = region.get("dependencies") or ()
        refs: list[ClauseReference] = []
        for dep_id in deps:
            dep_region = visible_by_key.get((version_id, dep_id))
            if dep_region is not None:
                refs.append(
                    ClauseReference(
                        region_id=dep_region["id"],
                        label=dep_region.get("label") or dep_region["id"],
                        kind=dep_region.get("kind") or "table",
                        read_url=link(dep_region),
                    )
                )
        fields = {
            "title": region["filename"],
            "document_id": region["document_id"],
            "version_id": version_id,
            "version_no": region["version_no"],
            "version_label": f"v{region['version_no']}",
            "region_id": region_id,
            "start": s,
            "end": e,
            "headings": headings,
            "pages": pages,
            "location_label": location_label,
            "excerpt": excerpt,
            "status": citation_data["status"] if citation_data is not None else fallback_status,
            "read_url": read_url,
            "references": refs,
        }
        return fields, refs, citation_data

    hydrated: list[EvidenceEntry] = []
    dedup_index: dict[tuple, int] = {}
    code_remap: dict[str, list[str]] = {}

    def _upsert(dedup_key: tuple, factory, cited_chapters: list[ChapterKey]) -> str:
        idx = dedup_index.get(dedup_key)
        if idx is not None:
            existing = hydrated[idx]
            merged_chapters = list(dict.fromkeys([*existing.referenced_by, *cited_chapters]))
            hydrated[idx] = existing.model_copy(update={"referenced_by": merged_chapters})
            return existing.code
        new_code = f"E-{len(hydrated) + 1:03d}"
        dedup_index[dedup_key] = len(hydrated)
        hydrated.append(factory(new_code))
        return new_code

    for entry in evidence_entries:
        if entry.kind != "knowledge_clause":
            if enforce_non_clause_access:
                if entry.kind == "document":
                    field_code = (
                        entry.location_label[3:] if entry.location_label.startswith("字段 ") else ""
                    )
                    if (
                        entry.version_id is None
                        or readable_document_keys is None
                        or (entry.version_id, field_code) not in readable_document_keys
                    ):
                        code_remap[entry.code] = []
                        continue
                elif (
                    entry.kind in {"data_batch", "asset", "quality_check"}
                    and not data_batch_readable
                ):
                    code_remap[entry.code] = []
                    continue
            dedup_key = (
                entry.kind,
                str(entry.version_id or ""),
                entry.title,
                entry.version_label,
                entry.location_label,
            )
            mapped = _upsert(
                dedup_key,
                lambda code, e=entry: e.model_copy(update={"code": code}),
                entry.referenced_by,
            )
            code_remap[entry.code] = [mapped]
            continue

        if entry.version_id is None or not entry.region_id:
            code_remap[entry.code] = []
            continue
        region = visible_by_key.get((entry.version_id, entry.region_id))
        if region is None:
            # Unpublished / 待校正 / revoked clause is strictly excluded.
            code_remap[entry.code] = []
            continue

        fields, refs, citation_data = _build_clause_fields(
            region,
            version_id=entry.version_id,
            region_id=entry.region_id,
            start=entry.start,
            end=entry.end,
            fallback_excerpt=entry.excerpt,
            fallback_headings=entry.headings,
            fallback_pages=entry.pages,
            fallback_location=entry.location_label,
            fallback_status=entry.status,
        )
        clause_key = ("knowledge_clause", str(entry.version_id), entry.region_id, fields["excerpt"])
        main_code = _upsert(
            clause_key,
            lambda code, e=entry, f=fields: e.model_copy(update={"code": code, **f}),
            entry.referenced_by,
        )
        if citation_capture is not None:
            citation_capture.setdefault(main_code, citation_data)
        mapped_codes = [main_code]

        # Expand published & readable dependent appendices as deduplicated entries (AC-P8-06)
        for dep_ref in refs:
            dep_region = visible_by_key.get((entry.version_id, dep_ref.region_id))
            if dep_region is None:
                continue
            dep_fields, _, dep_citation = _build_clause_fields(
                dep_region,
                version_id=entry.version_id,
                region_id=dep_ref.region_id,
                start=0,
                end=min(300, len(dep_region.get("text") or "")),
                fallback_excerpt=(dep_region.get("text") or "")[:300],
                fallback_headings=[],
                fallback_pages=list(dep_region.get("pages") or []),
                fallback_location=dep_ref.label,
                fallback_status="verified",
            )
            dep_key = (
                "knowledge_clause",
                str(entry.version_id),
                dep_ref.region_id,
                dep_fields["excerpt"],
            )
            dep_code = _upsert(
                dep_key,
                lambda code, f=dep_fields, parent=main_code, chs=entry.referenced_by: EvidenceEntry(
                    code=code,
                    kind="knowledge_clause",
                    referenced_by=list(chs),
                    relation="关联附表",
                    parent_evidence_code=parent,
                    **f,
                ),
                entry.referenced_by,
            )
            if citation_capture is not None:
                citation_capture.setdefault(dep_code, dep_citation)
            if dep_code not in mapped_codes:
                mapped_codes.append(dep_code)

        code_remap[entry.code] = mapped_codes

    return hydrated, code_remap


def _compute_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def assemble_web_report(
    session: Session,
    actor_id: UUID,
    report_id: UUID,
    version_no: int,
) -> dict[str, Any]:
    """Assemble the complete, permission-checked 8-chapter Web Report view."""
    from app.modules.reports.export_service import (
        build_export_eligibility,
        inspect_report_evidence_access,
    )

    scope = access.find_version(session, "reports", report_id, version_no)
    if not access._base_read_allowed(session, actor_id, scope):
        raise not_found()
    report = scope.version
    assert isinstance(report, ReportVersion)
    requirement_version = session.get(RequirementVersion, report.requirement_version_id)
    if requirement_version is None:
        raise not_found()

    audit = inspect_report_evidence_access(session, actor_id, report, requirement_version, scope)
    export_eligibility = build_export_eligibility(
        session, actor_id, scope, requirement_version, audit
    )
    sections = report.sections if isinstance(report.sections, dict) else {}

    if "revision_comparison" in sections and not audit.all_readable:
        # A comparison can reveal restricted coverage even without its citations.
        raise not_found()
    snapshot: StructuredReportSnapshot | None = None
    raw_structured = sections.get("structured_report")
    if isinstance(raw_structured, dict):
        try:
            snapshot = StructuredReportSnapshot.model_validate(raw_structured)
        except ValidationError:
            snapshot = None
    if snapshot is None:
        snapshot = build_structured_snapshot(
            session,
            actor_id,
            requirement_version,
            sections,
            diagnosis_status=report.diagnosis_status,
            data_batch_fields=report.data_batch_fields or None,
            report_version_id=report.id,
        )

    # Re-verify knowledge clauses, appendices, bound documents & data batch against live permissions
    live_evidence, code_remap = _hydrate_clause_evidence(
        session,
        actor_id,
        snapshot.evidence,
        enforce_non_clause_access=True,
        readable_document_keys=audit.readable_document_keys,
        data_batch_readable=audit.data_batch_readable,
    )

    # Load live human review & basis impacts bound strictly to THIS report_version_id
    human_review = _load_human_review(session, report.id)
    basis_impacts = report_basis_impacts(session, report.id)

    # Latest version check (AC-P8-09)
    latest_version_no = (
        session.scalar(
            select(func.max(ReportVersion.version_no)).where(
                ReportVersion.report_id == report.report_id
            )
        )
        or report.version_no
    )
    is_latest_version = report.version_no == latest_version_no

    # Hydrate chapters: remap/filter evidence codes & inject live human review into Ch. 7
    hydrated_chapters: list[ReportChapter] = []
    for chapter in snapshot.chapters:
        cleaned_blocks = [
            b.model_copy(update={"evidence_codes": _remap_codes(b.evidence_codes, code_remap)})
            for b in chapter.blocks
        ]
        cleaned_supplements = [
            sup.model_copy(
                update={
                    "blocks": [
                        b.model_copy(
                            update={"evidence_codes": _remap_codes(b.evidence_codes, code_remap)}
                        )
                        for b in sup.blocks
                    ]
                }
            )
            for sup in chapter.supplements
        ]

        if chapter.key == "next_steps_and_review":
            # Explicitly separate Human Review Status & Opinions from AI Analysis
            review_details = [
                f"当前人工审核状态：{human_review.status_label}",
                "说明：AI 诊断完成与人工审核完成严格分开，AI 诊断结论不构成人工审核通过。",
            ]
            if human_review.withdraw_reason:
                review_details.append(f"撤回原因：{human_review.withdraw_reason}")
            if human_review.close_reason:
                review_details.append(f"关闭原因：{human_review.close_reason}")
            for item in human_review.items:
                assignee_text = (
                    item.assignee_name or f"待分派（{item.unassigned_reason or '暂无合适人选'}）"
                )
                review_details.append(
                    f"审核项 · {item.role_label}：审核人 {assignee_text} · 状态 {item.status}"
                )
            cleaned_blocks.append(
                _block(
                    "human_review",
                    f"人工审核状态：{human_review.status_label}",
                    summary=(
                        f"本报告版本（V{report.version_no}）已记录 "
                        f"{len(human_review.opinions)} 条人工审核意见。"
                        if human_review.opinions
                        else (
                            f"本报告版本（V{report.version_no}）暂无人工审核意见"
                            f"（状态：{human_review.status_label}）。"
                        )
                    ),
                    details=review_details,
                    metadata={"review_status": human_review.status},
                )
            )
            for op in human_review.opinions:
                op_details = [
                    f"审核人：{op.author_name}（{op.role_label}）",
                    f"审核动作：{op.action_label}",
                    f"意见内容：{op.comments}",
                ]
                if op.asset_code:
                    op_details.append(f"涉及资产：{op.asset_code}")
                if op.missing_materials:
                    op_details.append(f"待补充材料：{'、'.join(op.missing_materials)}")
                if op.required_conditions:
                    op_details.append(f"必需条件：{'、'.join(op.required_conditions)}")
                if op.evidence_basis:
                    op_details.append(f"审核依据：{'、'.join(op.evidence_basis)}")
                cleaned_blocks.append(
                    _block(
                        "human_review",
                        f"人工审核意见 · {op.role_label}（{op.action_label}）",
                        summary=op.comments,
                        details=op_details,
                        metadata={
                            "opinion_id": str(op.id),
                            "author_name": op.author_name,
                            "action": op.action,
                            "created_at": op.created_at.isoformat(),
                        },
                    )
                )
            status_val: ChapterStatus = "populated"
            chapter = chapter.model_copy(
                update={
                    "status": status_val,
                    "status_label": CHAPTER_STATUS_LABELS[status_val],
                    "empty_reason": None,
                    "blocks": cleaned_blocks,
                    "supplements": cleaned_supplements,
                }
            )
        elif chapter.key == "evidence_and_versions":
            ev_blocks = (
                [
                    _block(
                        "system_record",
                        "证据与版本清单",
                        summary=(
                            f"当前权限范围内共可核验 {len(live_evidence)} 条证据"
                            f"（报告 V{report.version_no}，"
                            f"需求 V{requirement_version.version_no}）。"
                        ),
                        evidence_codes=[ev.code for ev in live_evidence],
                    )
                ]
                if live_evidence
                else []
            )
            ev_status: ChapterStatus = "populated" if live_evidence else "no_result"
            chapter = chapter.model_copy(
                update={
                    "status": ev_status,
                    "status_label": CHAPTER_STATUS_LABELS[ev_status],
                    "empty_reason": None
                    if live_evidence
                    else "未检索到：当前授权范围内未包含可展示的外部证据条目。",
                    "blocks": ev_blocks,
                    "supplements": cleaned_supplements,
                }
            )
        else:
            chapter = chapter.model_copy(
                update={"blocks": cleaned_blocks, "supplements": cleaned_supplements}
            )
        hydrated_chapters.append(chapter)

    hydrated_supplements = [sup for ch in hydrated_chapters for sup in ch.supplements]

    # Include redrafting & raw structured fields only when all bound evidence is readable
    rows_payload: dict[str, Any] = {"summary": sections.get("summary"), "rows": []}
    if audit.all_readable:
        rows_payload = redrafting.read_report_rows(session, actor_id, report_id, version_no)

    diag_label = DIAGNOSIS_STATUS_LABELS.get(report.diagnosis_status, report.diagnosis_status)
    report_code = f"RPT-{str(report.report_id).split('-')[0].upper()}-V{report.version_no}"

    chapters_json = [ch.model_dump(mode="json") for ch in hydrated_chapters]
    supplements_json = [sup.model_dump(mode="json") for sup in hydrated_supplements]
    evidence_json = [ev.model_dump(mode="json") for ev in live_evidence]
    human_review_json = human_review.model_dump(mode="json")

    fingerprint_input = {
        "report_id": str(report.report_id),
        "report_version_id": str(report.id),
        "version_no": report.version_no,
        "requirement_version_no": requirement_version.version_no,
        "diagnosis_status": report.diagnosis_status,
        "review_status": human_review.status,
        "opinion_ids": [str(op.id) for op in human_review.opinions],
        "basis_needs_rediagnosis": bool(basis_impacts.get("needs_rediagnosis")),
        "basis_needs_check": bool(basis_impacts.get("needs_check")),
        "chapters": chapters_json,
        "evidence_codes": [
            (ev["code"], ev["title"], ev["version_label"], ev["excerpt"]) for ev in evidence_json
        ],
    }
    content_fingerprint = _compute_fingerprint(fingerprint_input)

    return {
        "id": report.id,
        "report_id": report.report_id,
        "report_code": report_code,
        "version_no": report.version_no,
        "latest_version_no": latest_version_no,
        "is_latest_version": is_latest_version,
        "requirement_id": requirement_version.requirement_id,
        "requirement_version_id": requirement_version.id,
        "requirement_version_no": requirement_version.version_no,
        "project_codes": list(requirement_version.project_codes or []),
        "data_batch_id": requirement_version.data_batch_id,
        "created_at": report.created_at,
        "diagnosis_status": report.diagnosis_status,
        "diagnosis_status_label": diag_label,
        "review_status": human_review.status,
        "review_status_label": human_review.status_label,
        "ai_completed_not_approved": human_review.status != "approved",
        "status_separation_notice": (
            "AI 诊断完成与人工审核完成严格分开，诊断完成不代表人工审核通过。"
        ),
        "human_review": human_review_json,
        "basis_impacts": basis_impacts,
        "chapters": chapters_json,
        "supplements": supplements_json,
        "evidence": evidence_json,
        "content_fingerprint": content_fingerprint,
        "export_eligibility": export_eligibility,
        "pdf_url": f"/api/v1/reports/{report.report_id}/versions/{report.version_no}/pdf",
        "summary": rows_payload.get("summary"),
        "rows": rows_payload.get("rows", []),
        **{
            key: rows_payload[key]
            for key in (
                "solution_fit",
                "targeted_lookup",
                "lookup_sources",
                "governance",
                "source_resolutions",
            )
            if key in rows_payload
        },
    }
