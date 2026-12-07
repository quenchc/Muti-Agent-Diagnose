import os
import subprocess
import tempfile
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")

DEFAULT_WIN_FONT = Path("C:/Windows/Fonts/NotoSansSC-VF.ttf")
DEFAULT_LINUX_FONT = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")

ORIG_REVIEW_LABELS = {
    "approved": "人工审核已通过",
    "rejected": "人工审核驳回",
    "in_review": "人工审核中",
    "returned": "已退回补充",
    "paused": "审核已暂停",
    "withdrawn": "审核已撤回",
    "closed": "审核已关闭",
}


def _detect_font_css() -> str:
    rules: list[str] = []
    regular = os.environ.get("CXO_BENCH_FONT") or os.environ.get("CXO_PDF_FONT")
    if regular and Path(regular).is_file():
        rules.append(
            "@font-face { font-family: 'Noto Sans CJK SC'; font-weight: 400; "
            f"src: url('{Path(regular).resolve().as_uri()}'); }}"
        )
    elif DEFAULT_WIN_FONT.is_file():
        rules.append(
            "@font-face { font-family: 'Noto Sans CJK SC'; font-weight: 400; "
            f"src: url('{DEFAULT_WIN_FONT.resolve().as_uri()}'); }}"
        )
    elif DEFAULT_LINUX_FONT.is_file():
        rules.append(
            "@font-face { font-family: 'Noto Sans CJK SC'; font-weight: 400; "
            f"src: url('{DEFAULT_LINUX_FONT.resolve().as_uri()}'); }}"
        )
    bold = os.environ.get("CXO_BENCH_BOLD_FONT") or os.environ.get("CXO_PDF_BOLD_FONT")
    if bold and Path(bold).is_file():
        rules.append(
            "@font-face { font-family: 'Noto Sans CJK SC'; font-weight: 700; "
            f"src: url('{Path(bold).resolve().as_uri()}'); }}"
        )
    return "\n".join(rules)


def _locate_weasyprint_exe() -> str | None:
    configured = os.environ.get("CXO_WEASYPRINT_EXE")
    if configured and Path(configured).is_file():
        return configured
    parents = Path(__file__).resolve().parents
    if len(parents) > 4:
        candidate = parents[4] / ".runtime/tools/weasyprint-70/onedir/weasyprint/weasyprint.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _fmt_time(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    else:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")


def _css_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", " ")


def _hit_rule_descriptions(basis_impacts: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    for item in basis_impacts.get("current") or []:
        if not isinstance(item, dict):
            continue
        verdict = item.get("verdict")
        if verdict not in {"hit", "needs_rediagnosis", "needs_verification", "needs_check"}:
            continue
        if item.get("source_kind") == "governance_rule" and item.get("rule_code"):
            labels.append(f"规则 {item['rule_code']} v{item.get('rule_version') or 1}")
        elif item.get("mapping_revision_no"):
            labels.append(f"条款对照修订 v{item['mapping_revision_no']}")
        elif item.get("summary"):
            labels.append(str(item["summary"])[:40])
    return list(dict.fromkeys(labels))


def _status_banner_info(report_view: dict[str, Any]) -> tuple[str, str, str]:
    """Return (page_header_status, cover_banner_title, cover_banner_css_class)."""
    diag_status = str(report_view.get("diagnosis_status", ""))
    diag_label = str(report_view.get("diagnosis_status_label", diag_status))
    review_status = str(report_view.get("review_status", "not_triggered"))
    review_label = str(report_view.get("review_status_label", review_status))
    is_latest = bool(report_view.get("is_latest_version", True))
    latest_no = report_view.get("latest_version_no", report_view.get("version_no"))
    basis_impacts = report_view.get("basis_impacts") or {}
    needs_rediagnosis = bool(basis_impacts.get("needs_rediagnosis"))

    if needs_rediagnosis:
        return (
            f"历史版本，需重新诊断 ｜ {diag_label} · {review_label}",
            "历史版本，需重新诊断",
            "status-banner-danger",
        )
    if diag_status == "draft":
        return (
            f"草稿 ｜ {review_label}",
            f"草稿版本（{diag_label} · 人工审核：{review_label}）",
            "status-banner-warn",
        )
    if diag_status == "incomplete":
        return (
            f"诊断未完成 ｜ {review_label}",
            f"诊断未完成版本（保留缺失项与局限 · 人工审核：{review_label}）",
            "status-banner-warn",
        )
    if review_status != "approved":
        prefix = "待人工审核"
        hist = f" · 历史版本（已存在 V{latest_no}）" if not is_latest else ""
        return (
            f"{prefix} ｜ {diag_label} · {review_label}{hist}",
            f"{prefix}（AI 诊断完成不代表人工审核通过 · 当前审核状态：{review_label}）",
            "status-banner-pending",
        )
    if not is_latest:
        return (
            f"{diag_label} ｜ {review_label} · 历史版本（已存在 V{latest_no}）",
            f"历史报告版本：当前导出为报告 V{report_view['version_no']}，"
            f"系统中已存在更新版本 V{latest_no}。",
            "status-banner-warn",
        )
    return (
        f"{diag_label} ｜ {review_label}",
        f"{diag_label} · {review_label}",
        "status-banner-ok",
    )


def render_report_html(report_view: dict[str, Any], *, exported_at: datetime) -> str:
    """Render HTML for WeasyPrint PDF export from structured 8-chapter report data (T-24/T-25)."""
    report_code = str(report_view["report_code"])
    version_no = report_view["version_no"]
    req_version_no = report_view["requirement_version_no"]
    diag_label = str(report_view["diagnosis_status_label"])
    review_label = str(report_view["review_status_label"])
    basis_impacts = report_view.get("basis_impacts") or {}
    needs_rediagnosis = bool(basis_impacts.get("needs_rediagnosis"))
    human_review = report_view.get("human_review") or {}
    exported_text = _fmt_time(exported_at)
    created_text = _fmt_time(report_view.get("created_at"))
    fingerprint_short = str(report_view.get("content_fingerprint", ""))[:16]

    header_right, cover_banner_title, cover_banner_cls = _status_banner_info(report_view)
    footer_left = (
        f"{report_code} · 报告 V{version_no} / 需求 V{req_version_no} · 导出快照 {exported_text}"
    )

    font_css = _detect_font_css()
    css = f"""
{font_css}
@page {{
  size: A4 portrait;
  margin: 23mm 15mm 20mm;
  font-family: 'Noto Sans CJK SC', 'Noto Sans', 'Microsoft YaHei', sans-serif;
  @top-left {{
    content: 'CXO 诊断报告 · {_css_string(report_code)}';
    color: #315064;
    font-size: 8.2pt;
  }}
  @top-right {{
    content: '{_css_string(header_right)}';
    color: #991b1b;
    font-size: 8.2pt;
    font-weight: 700;
  }}
  @bottom-left {{
    content: '{_css_string(footer_left)}';
    color: #4b5563;
    font-size: 7.8pt;
  }}
  @bottom-right {{
    content: '第 ' counter(page) ' / ' counter(pages) ' 页';
    color: #315064;
    font-size: 8.2pt;
  }}
}}
body {{
  font-family: 'Noto Sans CJK SC', 'Noto Sans', 'Microsoft YaHei', sans-serif;
  font-size: 9.5pt;
  line-height: 1.55;
  color: #183042;
  margin: 0;
  overflow-wrap: anywhere;
}}
.cover {{
  border: 1px solid #cbd5e1;
  border-top: 4px solid #1e3a5f;
  padding: 14px 16px;
  margin-bottom: 14px;
  background: #f8fafc;
}}
.cover h1 {{
  margin: 0 0 8px;
  font-size: 17pt;
  color: #0f172a;
}}
.status-banner {{
  padding: 7px 10px;
  margin: 8px 0;
  border-radius: 3px;
  font-size: 9.5pt;
  font-weight: 700;
}}
.status-banner-danger {{
  background: #fef2f2;
  border-left: 4px solid #b91c1c;
  color: #991b1b;
}}
.status-banner-warn {{
  background: #fff7ed;
  border-left: 4px solid #c2410c;
  color: #9a3412;
}}
.status-banner-pending {{
  background: #eff6ff;
  border-left: 4px solid #1d4ed8;
  color: #1e3a8a;
}}
.status-banner-ok {{
  background: #f0fdf4;
  border-left: 4px solid #15803d;
  color: #166534;
}}
.meta-grid {{
  width: 100%;
  border-collapse: collapse;
  margin-top: 8px;
  font-size: 8.8pt;
  table-layout: fixed;
}}
.meta-grid th, .meta-grid td {{
  border: 1px solid #dbe4ec;
  padding: 5px 7px;
  text-align: left;
  vertical-align: top;
  word-wrap: break-word;
  overflow-wrap: anywhere;
}}
.meta-grid th {{
  width: 18%;
  background: #eef3f7;
  color: #334155;
  font-weight: 600;
}}
.cover-gaps {{
  margin-top: 9px;
  padding: 7px 10px;
  background: #fffbeb;
  border: 1px solid #fde68a;
  font-size: 8.8pt;
}}
.cover-gaps ul {{
  margin: 4px 0 0 16px;
  padding: 0;
}}
.snapshot-notice {{
  margin-top: 10px;
  padding: 7px 10px;
  background: #fff7ed;
  border-left: 3px solid #c2410c;
  color: #7c2d12;
  font-size: 8.6pt;
}}
.chapter {{
  margin-top: 14px;
  page-break-inside: auto;
}}
.chapter-header {{
  border-bottom: 1.5px solid #315064;
  padding-bottom: 4px;
  margin-bottom: 8px;
  break-after: avoid;
}}
.chapter-header h2 {{
  margin: 0;
  font-size: 12.8pt;
  color: #1e3a5f;
  display: inline;
}}
.badge {{
  display: inline-block;
  padding: 1px 6px;
  border-radius: 3px;
  font-size: 7.8pt;
  font-weight: 600;
  margin-left: 6px;
  vertical-align: middle;
}}
.badge-ai {{ background: #e0f2fe; color: #075985; }}
.badge-gap {{ background: #fef3c7; color: #92400e; }}
.badge-human {{ background: #ede9fe; color: #5b21b6; }}
.badge-system {{ background: #f1f5f9; color: #334155; }}
.badge-status {{ background: #e2e8f0; color: #334155; }}
.badge-sup {{ background: #dcfce7; color: #166534; }}
.block {{
  border: 1px solid #e2e8f0;
  padding: 8px 10px;
  margin-bottom: 8px;
  break-inside: avoid;
}}
.block h3 {{
  margin: 0 0 4px;
  font-size: 10pt;
  color: #0f172a;
}}
.block p {{ margin: 0 0 4px; }}
.block ul {{ margin: 4px 0 0 16px; padding: 0; }}
.block li {{ margin-bottom: 2px; }}
.empty-reason {{
  padding: 8px 10px;
  background: #f8fafc;
  border-left: 3px solid #94a3b8;
  color: #475569;
  font-size: 9pt;
}}
.supplement {{
  margin-top: 8px;
  padding: 8px 10px;
  background: #f8fafc;
  border: 1px dashed #64748b;
}}
.supplement-title {{
  font-size: 10.2pt;
  font-weight: 700;
  color: #14532d;
  margin: 0 0 4px;
}}
.data-table {{
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
  margin-top: 8px;
  font-size: 8.3pt;
}}
.data-table thead {{ display: table-header-group; }}
.data-table tr {{ break-inside: avoid; page-break-inside: avoid; }}
.data-table th, .data-table td {{
  border: 1px solid #cbd5e1;
  padding: 5px 6px;
  text-align: left;
  vertical-align: top;
  word-wrap: break-word;
  overflow-wrap: anywhere;
}}
.data-table th {{
  background: #315064;
  color: #ffffff;
}}
.data-table tbody tr:nth-child(even) {{
  background: #f8fafc;
}}
.ev-refs {{
  color: #1d4ed8;
  font-size: 8.5pt;
  margin-top: 4px;
}}
a.ev-link {{
  color: #1d4ed8;
  text-decoration: underline;
  font-weight: 600;
  margin-right: 4px;
}}
.ev-relation {{
  display: inline-block;
  margin-top: 2px;
  padding: 0 4px;
  font-size: 7.4pt;
  background: #ecfeff;
  color: #155e75;
  border: 1px solid #a5f3fc;
  border-radius: 2px;
}}
"""

    origin_css = {
        "ai_analysis": "badge-ai",
        "gap": "badge-gap",
        "human_review": "badge-human",
        "system_record": "badge-system",
    }

    def render_block(block: dict[str, Any]) -> str:
        origin = str(block.get("origin", "ai_analysis"))
        label = escape(str(block.get("origin_label", origin)))
        cls = origin_css.get(origin, "badge-system")
        block_title = escape(str(block.get("title", "")))
        parts = [
            '<div class="block">',
            f'<h3>{block_title}<span class="badge {cls}">{label}</span></h3>',
        ]
        if block.get("summary"):
            parts.append(f"<p>{escape(str(block['summary']))}</p>")
        details = block.get("details") or []
        if details:
            items = "".join(f"<li>{escape(str(d))}</li>" for d in details)
            parts.append(f"<ul>{items}</ul>")
        ev_codes = block.get("evidence_codes") or []
        if ev_codes:
            links = " ".join(
                f'<a class="ev-link" href="#ev-{escape(str(c))}">[{escape(str(c))}]</a>'
                for c in ev_codes
            )
            parts.append(f'<div class="ev-refs">引用证据：{links}</div>')
        parts.append("</div>")
        return "".join(parts)

    chapters_html: list[str] = []
    evidence_list = report_view.get("evidence") or []
    fit = report_view.get("solution_fit")

    for chapter in report_view.get("chapters") or []:
        order = chapter.get("order")
        title = escape(str(chapter.get("title", "")))
        status_label = escape(str(chapter.get("status_label", "")))
        sec_parts = [
            f'<section class="chapter" id="chapter-{escape(str(chapter.get("key", "")))}">',
            f'<div class="chapter-header"><h2>{order}. {title}</h2>'
            f'<span class="badge badge-status">{status_label}</span></div>',
        ]
        blocks = chapter.get("blocks") or []
        if blocks:
            sec_parts.extend(render_block(b) for b in blocks)
        if chapter.get("empty_reason"):
            sec_parts.append(
                f'<div class="empty-reason">{escape(str(chapter["empty_reason"]))}</div>'
            )
        for sup in chapter.get("supplements") or []:
            sup_reason = escape(str(sup.get("trigger_reason", "")))
            sup_parts = [
                '<div class="supplement">',
                f'<div class="supplement-title">{escape(str(sup.get("title", "")))}'
                '<span class="badge badge-sup">按需补充</span></div>',
                '<p style="margin:0 0 6px;color:#475569;font-size:8.5pt;">'
                f"触发条件：{sup_reason}</p>",
            ]
            sup_parts.extend(render_block(b) for b in (sup.get("blocks") or []))
            sup_parts.append("</div>")
            sec_parts.append("".join(sup_parts))

        # Chapter 3 optional solution_fit comparison table (supports long bilingual tables!)
        if chapter.get("key") == "solution_reuse" and isinstance(fit, dict):
            fit_rows = fit.get("rows") or []
            cand_names = sorted((fit.get("candidates") or {}).keys())
            if fit_rows and cand_names:
                fit_trs = []
                for row in fit_rows:
                    if not isinstance(row, dict):
                        continue
                    num = escape(str(row.get("number", "")))
                    dim = escape(str(row.get("dimension", "")))
                    txt = escape(str(row.get("text", "")))
                    prio = "必须满足" if row.get("priority") == "required" else "可协商"
                    cells = row.get("cells") or {}
                    cand_summary = "；".join(
                        f"{escape(c)}: {escape(str((cells.get(c) or {}).get('status', 'unknown')))}"
                        for c in cand_names
                    )
                    fit_trs.append(
                        f"<tr><td>{num}</td><td>{dim}</td><td>{txt}</td>"
                        f"<td>{prio}</td><td>{cand_summary}</td></tr>"
                    )
                if fit_trs:
                    sec_parts.append(
                        '<table class="data-table">'
                        "<thead><tr>"
                        '<th style="width:10%;">编号</th>'
                        '<th style="width:16%;">维度</th>'
                        '<th style="width:36%;">需求项说明</th>'
                        '<th style="width:12%;">优先级</th>'
                        '<th style="width:26%;">候选方案适配状态</th>'
                        f"</tr></thead><tbody>{''.join(fit_trs)}</tbody></table>"
                    )

        # Chapter 8 full offline evidence & version record table with cross-page anchors
        if chapter.get("key") == "evidence_and_versions" and evidence_list:
            rows_html = []
            for ev in evidence_list:
                code = str(ev.get("code", ""))
                ev_status = "待核实" if ev.get("status") == "needs_verification" else "已核实"
                loc_parts = [
                    " / ".join(ev.get("headings") or []),
                    str(ev.get("location_label") or ""),
                ]
                loc_str = " · ".join(p for p in loc_parts if p) or "—"
                rel_html = ""
                if ev.get("relation"):
                    parent = ev.get("parent_evidence_code")
                    parent_txt = f"（配套 {escape(str(parent))}）" if parent else ""
                    rel_html = (
                        f'<br><span class="ev-relation">'
                        f"{escape(str(ev['relation']))}{parent_txt}</span>"
                    )
                rows_html.append(
                    f'<tr id="ev-{escape(code)}">'
                    f"<td><strong>{escape(code)}</strong>{rel_html}</td>"
                    f"<td>{escape(str(ev.get('title', '')))}</td>"
                    f"<td>{escape(str(ev.get('version_label', '')))}</td>"
                    f"<td>{escape(loc_str)}</td>"
                    f"<td>{escape(ev_status)}</td>"
                    f"<td>{escape(str(ev.get('excerpt') or '—'))}</td>"
                    "</tr>"
                )
            sec_parts.append(
                '<table class="data-table">'
                "<thead><tr>"
                '<th style="width:11%;">编号</th>'
                '<th style="width:19%;">文档 / 来源</th>'
                '<th style="width:9%;">版本</th>'
                '<th style="width:18%;">定位</th>'
                '<th style="width:8%;">状态</th>'
                '<th style="width:35%;">已发布原文摘录</th>'
                "</tr></thead>"
                f"<tbody>{''.join(rows_html)}</tbody></table>"
            )
        sec_parts.append("</section>")
        chapters_html.append("".join(sec_parts))

    projects_str = "、".join(report_view.get("project_codes") or []) or "—"
    report_id_text = escape(str(report_view["report_id"]))

    # Extra cover rows when hit by a new rule (AC-P8-05 / 74A)
    history_meta_rows = ""
    if needs_rediagnosis:
        orig_status_code = basis_impacts.get("original_review_status") or report_view.get(
            "review_status"
        )
        orig_status_label = ORIG_REVIEW_LABELS.get(str(orig_status_code), str(orig_status_code))
        orig_review_time = _fmt_time(
            basis_impacts.get("original_review_closed_at") or human_review.get("closed_at")
        )
        hit_rules = _hit_rule_descriptions(basis_impacts)
        hit_rules_text = "、".join(hit_rules) if hit_rules else "命中新发布规则或条款修订"
        history_meta_rows = (
            "<tr>"
            f"<th>原审核结论与时间</th>"
            f"<td>{escape(orig_status_label)} · {escape(orig_review_time)}</td>"
            f"<th>命中的新规则版本</th>"
            f"<td>{escape(hit_rules_text)}</td>"
            "</tr>"
        )

    # Preserve cover-level summary of missing items / gaps for draft, incomplete, or gapped reports
    gap_summaries = [
        f"{b.get('title', '缺失项')}：{b.get('summary', '')}"
        for ch in (report_view.get("chapters") or [])
        if ch.get("key") == "open_items_and_limitations"
        for b in (ch.get("blocks") or [])
        if b.get("origin") == "gap"
    ]
    cover_gaps_html = ""
    if gap_summaries:
        gap_lis = "".join(f"<li>{escape(g)}</li>" for g in gap_summaries[:8])
        cover_gaps_html = (
            '<div class="cover-gaps">'
            "<strong>缺失项与诊断局限摘要（详见第 6 章）：</strong>"
            f"<ul>{gap_lis}</ul>"
            "</div>"
        )

    cover_html = f"""
    <div class="cover">
      <h1>CXO 企业 AI 诊断报告 · {escape(report_code)}</h1>
      <div class="status-banner {cover_banner_cls}">{escape(cover_banner_title)}</div>
      <table class="meta-grid">
        <tr>
          <th>报告编号</th><td>{escape(report_code)}（ID: {report_id_text}）</td>
          <th>报告版本</th><td>V{version_no}（需求版本 V{req_version_no}）</td>
        </tr>
        <tr>
          <th>AI 诊断状态</th><td>{escape(diag_label)}</td>
          <th>人工审核状态</th><td>{escape(review_label)}</td>
        </tr>
        <tr>
          <th>项目范围</th><td>{escape(projects_str)}</td>
          <th>报告生成时间</th><td>{escape(created_text)}</td>
        </tr>
        <tr>
          <th>本次导出时间</th><td>{escape(exported_text)}</td>
          <th>内容一致性指纹</th><td>{escape(fingerprint_short)}</td>
        </tr>
        {history_meta_rows}
      </table>
      {cover_gaps_html}
      <div class="snapshot-notice">
        本 PDF 为导出时静态快照（导出时间：{escape(exported_text)}），
        仅反映报告 V{version_no} 在导出时刻的内容与审核状态，不自动反映后续状态变更或新版本结论。
        AI 诊断完成与人工审核完成分开，诊断完成不代表人工审核通过。
      </div>
    </div>
    """

    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"<title>{escape(report_code)} 诊断报告</title>"
        f"<style>{css}</style></head><body>"
        f"{cover_html}{''.join(chapters_html)}"
        "</body></html>"
    )


def html_to_pdf(html: str) -> bytes:
    """Convert HTML to PDF bytes via WeasyPrint (portable exe or Python package)."""
    exe = _locate_weasyprint_exe()
    if exe:
        with tempfile.TemporaryDirectory(prefix="cxo-pdf-") as tmp:
            out_path = Path(tmp) / "report.pdf"
            subprocess.run(
                [exe, "-", str(out_path)],
                input=html.encode("utf-8"),
                check=True,
                capture_output=True,
            )
            return out_path.read_bytes()
    from weasyprint import HTML

    return HTML(string=html).write_pdf()


def render_report_pdf(
    report_view: dict[str, Any], *, exported_at: datetime | None = None
) -> tuple[bytes, datetime]:
    moment = exported_at or datetime.now(UTC)
    html = render_report_html(report_view, exported_at=moment)
    return html_to_pdf(html), moment
