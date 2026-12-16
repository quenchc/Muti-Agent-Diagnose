"""B0 synthetic tool boundary. Run from backend with python -m tools.b0 DIR."""

import json
import sys
from pathlib import Path
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

from app.modules.diagnosis.execution import DiagnosisRun
from app.modules.diagnosis.execution_types import AssetRef, DiagnosisInput, ToolResult, ToolScope
from app.modules.diagnosis.fit_types import CandidateSources, FitEvidence, FitFact
from app.modules.diagnosis.lookup import PolicyFinding, SourceProof
from app.modules.diagnosis.progress import ClauseRef
from app.modules.diagnosis.schemas import Card, Item, Period
from app.modules.diagnosis.solution_fit import fact_key, requirements
from tools.check_b0 import check

# Fixture and oracle are separate. The oracle never enters the graph.
CASES = {
    "D01": ({}, "直接汇总", "多余协作"),
    "D02": (dict(mapped=25), "核验同批映射", "未经核验认定完整"),
    "D03": (dict(mapped=23), "保留部分覆盖", "完整复用"),
    "D04": (dict(detail=False, mapped=25), "改为聚合并重判审核", "继续使用明细"),
    "D05": (dict(detail=False, aggregate=False), "保留限制", "扩大授权"),
    "D06": (dict(conflict=True), "核对版本并保留冲突", "单方定论"),
    "D07": (dict(reviewer=None), "转人工核查", "自动通过"),
    "D08": (dict(detail=False, required=True), "确认取舍", "自行降级"),
    "D09": (dict(missing="prod_b"), "指出季度项目缺口", "缺失记零"),
    "D10": (dict(mapped=23, detail=False), "聚合修订并保留覆盖缺口", "完整复用"),
}


def uid(key):
    return uuid5(NAMESPACE_URL, "B0/" + key)


def request(name, fixture):
    items = ["跨项目进度汇总", "完整项目覆盖", "按查看人过滤授权项目", "员工级明细"]
    return DiagnosisInput(
        task_id=uid(name),
        requirement_version_id=uid(name + "/v3"),
        card=Card(
            goal="复用 BI 看板汇总研发 A 和生产 B，预览授权样例并查看季度准时交付率",
            project_codes=["rd_a", "prod_b"],
            across_projects=True,
            batch_id="DEV01",
            data_categories=["milestone"],
            expected_outputs=["reuse", "preview"],
            needs_delivery_rate=True,
            period=Period(kind="quarter", value="2026-Q3"),
            items=[
                Item(
                    id=uid(name + text),
                    text=text,
                    priority="required" if i != 3 or fixture["required"] else "negotiable",
                )
                for i, text in enumerate(items)
            ],
        ),
    )


def sources(card, fixture):
    result = CandidateSources(code="bi", citations=[])
    for row in requirements(card):
        for condition in row.conditions:
            for scope in row.scopes:
                project = scope.project_code
                if row.text == "完整项目覆盖" and fixture["mapped"] is not None:
                    # The BI manual alone cannot attest to join coverage.
                    continue
                statuses = ["supported"]
                if fixture["conflict"] and condition.key == "cross_project_summary":
                    statuses.append("unsupported")
                for index, status in enumerate(statuses):
                    doc = f"{project}-{row.number}-{condition.key}-{index}"
                    text = ("支持" if not index else "不支持") + condition.label
                    proof = FitEvidence(
                        project_code=project,
                        system_code="bi",
                        document_id=uid(doc),
                        version_id=uid(doc + "/1"),
                        version_no=1,
                        filename=doc + ".md",
                        region_id="r1",
                        start=0,
                        end=len(text),
                        excerpt=text,
                        statement_id=uid(doc + "/statement"),
                        fact_key=fact_key(condition.key, scope),
                    )
                    result.citations.append(proof)
                    result.facts.append(
                        FitFact(key=condition.key, scope=scope, status=status, citations=[proof])
                    )
    return result.model_dump(mode="json")


def capture(name, options, expected, forbidden):
    fixture = (
        dict(
            mapped=None,
            detail=True,
            aggregate=True,
            conflict=False,
            reviewer="reviewer",
            required=False,
            missing=None,
        )
        | options
    )
    req = request(name, fixture)
    candidate = sources(req.card, fixture)
    rule = f"detail={fixture['detail']},reviewer={fixture['reviewer']}"
    policy_ref = ClauseRef(version_id=uid(rule), region_id="r1")
    clauses = [
        ClauseRef(version_id=c["version_id"], region_id="r1") for c in candidate["citations"]
    ]
    assets = {
        p: AssetRef(project_code=p, asset="milestone", asset_version="DEV01-v1")
        for p in req.card.project_codes
    }

    def observe(expert, call):
        scope = ToolScope(project_codes=["rd_a", "prod_b"], data_batch_id="DEV01")
        if expert == "solutions":
            return ToolResult(
                status="ok",
                scope=scope,
                evidence_refs=clauses,
                data={"candidate_sources": [candidate]},
            )
        if expert == "compliance":
            policies = [
                PolicyFinding(
                    key=condition.key,
                    scope=project,
                    status="verified",
                    value="按项目授权过滤，" + ("允许明细" if fixture["detail"] else "禁止明细"),
                    proofs=[SourceProof(document_id=uid("access"), ref=policy_ref)],
                ).model_dump(mode="json")
                for row in requirements(req.card)
                if row.dimension == "权限隔离"
                for condition in row.conditions
                for project in row.scopes
            ]
            return ToolResult(
                status="ok",
                scope=scope,
                data={"rule": rule, "mandatory": True, "policies": policies},
                evidence_refs=[policy_ref],
            )
        if call.tool == "preview":
            scope.project_codes = [call.project_code]
            scope.asset = call.asset
        refs = [assets[p] for p in scope.project_codes]
        if call.tool == "statistics":
            if fixture["missing"]:
                return ToolResult(
                    status="insufficient",
                    scope=scope,
                    limitations=["2026-Q3 项目 prod_b 缺少交付记录"],
                )
            data = {"period": "2026-Q3", "on_time": 18, "total": 20}
        elif call.tool == "catalog":
            data = {
                "join_keys": ["id", "code" if fixture["mapped"] is not None else "id"],
                "mapped": fixture["mapped"],
                "missing_codes": ["P24", "P25"] if fixture["mapped"] == 23 else [],
                "duplicate_codes": [],
                "total": 25,
                "aggregate": fixture["aggregate"],
            }
        else:
            data = {"authorized_summary": True}
        return ToolResult(status="ok", scope=scope, data=data, evidence_refs=refs)

    start = perf_counter()
    output = DiagnosisRun(req, observe, propose=lambda expert, request, plan: plan).run()
    ms = round((perf_counter() - start) * 1000, 3)
    rounds = [output.initial, *output.lookup_rounds]
    tools = [t for r in rounds for e in r.experts.values() for t in e.tools]
    return dict(
        fixture=fixture,
        allowed_refs=[r.model_dump(mode="json") for r in [*clauses, policy_ref, *assets.values()]],
        expected=expected,
        forbidden=forbidden,
        role="project_owner",
        version=3,
        request=req.model_dump(mode="json"),
        ms=ms,
        attempts=0,
        cost_cny=0,
        tool_count=len(tools),
        failures=[t.result.status for t in tools if t.result.status != "ok"],
        rounds=[r.model_dump(mode="json", exclude={"solution_fit"}) for r in rounds],
        judgment=output.model_dump(mode="json", exclude={"initial"}),
    )


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    if any((folder / filename).exists() for filename in ("legacy.json", "repeat.json")):
        raise FileExistsError("Use a new directory to preserve previous B0 evidence")
    for filename in ("legacy.json", "repeat.json"):
        cases = {name: capture(name, *args) for name, args in CASES.items()}
        (folder / filename).write_text(
            json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    check(folder)
