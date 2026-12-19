"""Project completed candidate revisions into the shared Web/PDF snapshot."""

from app.modules.assets import batch_store, batch_tools
from app.modules.diagnosis.domain_tools import mapping_fields
from app.modules.governance.schemas import ROLE_LABELS


def report_fields(session, actor, version, board):
    manifest = batch_store.read_manifest(
        session, actor, version.project_codes, version.data_batch_id
    )
    uses = batch_tools.statistics_fields(manifest)
    for check in board.domain.checks:
        if check["tool"] == "mapping" and check["facts"].get("required"):
            for asset, fields in mapping_fields(check["scope"]["asset"]).items():
                uses[asset] = sorted(set(uses.get(asset, [])) | set(fields))
    return uses


def public_checks(plan):
    """Keep raw tool labels, arguments and failure messages out of report prose."""
    labels = {
        "mapping": "项目映射仍需核实",
        "statistics": "交付统计仍需核实",
        "metadata": "字段授权仍需核实",
        "aggregate": "聚合使用条件仍需核实",
        "catalog": "资产目录仍需核实",
        "quality": "质量检查仍需核实",
        "preview": "样例预览条件仍需核实",
    }
    checks = []
    for gap in plan.fit.pending_checks:
        tool = gap.partition("/")[0].partition("：")[0]
        if tool in labels:
            gap = labels[tool]
        elif gap.startswith("未执行："):
            gap = "部分资产检查尚未执行"
        elif gap.startswith("方案依据不足"):
            gap = "方案能力依据不足"
        elif gap.startswith("制度依据："):
            gap = "适用制度仍需核实"
        elif gap.startswith("转人工核查："):
            role = gap.partition("：")[2]
            gap = "待分派" + ROLE_LABELS[role] if role in ROLE_LABELS else "需人工核查审核条件"
        checks.append(gap)
    return list(dict.fromkeys(checks))


def comparison(board):
    first, current = board.plans
    timeline = []
    if any(t.request.subject == "coverage" for t in board.tickets.values()):
        timeline.append("方案专家请求核查项目映射")
    else:
        timeline.append("方案专家提出候选方案 V1")
    timeline.extend(
        [
            "资产专家核查结果 · " + first.coverage,
            "V1 员工明细使用受限，暂停推荐",
            "V2 改用项目级交付聚合，重新核验权限和审核条件",
        ]
    )
    verified = [board.evidence[k] for k in current.references]
    gaps = []
    rates = []
    for check in board.domain.checks:
        if check["tool"] == "statistics" and check["status"] == "ok":
            period = check["period"]
            for project, stat in sorted(check["projects"].items()):
                if stat["coverage"] == "verified" and stat["rate_percent"] is not None:
                    rates.append(
                        f"{project} 准时交付率 {stat['rate_percent']}%"
                        f"（{period['start']} 至 {period['end']}）"
                    )
        if check["tool"] != "mapping":
            continue
        facts = check["facts"]
        if (
            not facts.get("required")
            or not check["refs"]
            or not all(r in verified for r in check["refs"])
        ):
            continue
        gap = facts["required"] - facts["matched"]
        if gap:
            reasons = [
                f"{label} {facts[key]} 个"
                for key, label in (("missing", "缺失"), ("duplicates", "重复"), ("invalid", "无效"))
                if facts.get(key)
            ]
            detail = "（" + "、".join(reasons) + "）" if reasons else ""
            gaps.append(
                f"{check['scope']['asset']} 仍缺 {gap} 个有效映射{detail}，不能确认完整复用"
            )
    timeline.extend(gaps or ["V2 映射复核 · " + current.coverage])

    plans = []
    for plan in board.plans:
        roles = [ROLE_LABELS[r] for r in plan.review_roles]
        review = "、".join(roles) or "当前规则未触发必审角色"
        if plan.manual_review:
            review += "（需人工核查或分派）"
        technical = []
        for name in plan.fit.candidates:
            supported = sum(row.cells[name].status == "supported" for row in plan.fit.rows)
            technical.append(f"{name} 支持 {supported}/{len(plan.fit.rows)} 项")
        plans.append(
            dict(
                version=plan.version,
                title="员工明细（停止推荐）" if plan.version == 1 else "项目级聚合（当前候选）",
                reason=plan.reason,
                details=[
                    "技术适配 · " + ("、".join(technical) or "能力待核实"),
                    "数据可用性 · " + plan.coverage,
                    "使用条件 · " + "、".join(plan.prerequisites),
                    "审核责任 · " + review,
                    *([*gaps, *rates] if plan.version == 2 else []),
                    "未解决项 · " + ("；".join(public_checks(plan)) or "暂无已知缺口"),
                ],
                refs=[r.model_dump(mode="json") for r in plan.fit.evidence.values()]
                + [board.evidence[key] for key in plan.references],
            )
        )
    return dict(timeline=timeline, plans=plans)
