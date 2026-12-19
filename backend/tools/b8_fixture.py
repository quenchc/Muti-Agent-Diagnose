"""Synthetic DEV01-v1 tool responses. No oracle, model, network or database access."""

from app.modules.diagnosis.execution_types import AssetRef, ToolResult, ToolScope
from app.modules.diagnosis.lookup import PolicyFinding, SourceProof, policy_targets
from app.modules.diagnosis.progress import ClauseRef
from tools.b0 import sources, uid


def fixture(req, options):
    card = req.card
    projects = card.project_codes
    # Technical capability and actual join coverage have separate evidence (as in B5).
    candidate = sources(card, dict(mapped=None, conflict=options.get("conflict", False)))
    clauses = [
        ClauseRef(version_id=c["version_id"], region_id="r1") for c in candidate["citations"]
    ]
    policy = ClauseRef(version_id=uid(str(sorted(options.items()))), region_id="r1")
    assets = {
        p: AssetRef(asset="milestone", asset_version="DEV01-v1", project_code=p) for p in projects
    }
    mapping = [
        AssetRef(asset="source_project_mapping", asset_version="map-v1", project_code=p)
        for p in projects
    ]
    allowed = [r.model_dump(mode="json") for r in [*clauses, policy, *assets.values(), *mapping]]

    def observe(expert, call):
        scope = ToolScope(project_codes=projects, data_batch_id=card.batch_id)
        status = "ok"
        limits = []
        if expert == "solutions":
            data = {"candidate_sources": [candidate]}
            refs = clauses
        elif expert == "compliance":
            refs = [policy]
            data = dict(
                reviewer=options.get("reviewer", "reviewer"),
                policies=[
                    PolicyFinding(
                        key=t.key,
                        scope=t.scope,
                        status="verified",
                        value="按项目隔离，允许项目级聚合",
                        proofs=[SourceProof(document_id=uid("access"), ref=policy)],
                    ).model_dump(mode="json")
                    for t in policy_targets(card)
                ],
            )
        else:
            scope.asset = "milestone"
            scope.asset_version = "DEV01-v1"
            refs = list(assets.values())
            if call.tool == "catalog":
                data = dict(join_keys=["id", "code" if "mapped" in options else "id"])
            elif call.tool == "preview":
                scope.project_codes = [call.project_code]
                refs = [assets[call.project_code]]
                data = dict(authorized_summary=True)
            elif call.tool == "metadata":
                data = dict(restricted=not options.get("detail", True))
            elif call.tool == "mapping":
                matched = options.get("mapped", 25)
                data = dict(
                    required=25, matched=matched, missing=25 - matched, mapping_version="map-v1"
                )
                refs.extend(mapping)
                if matched < 25:
                    status = "insufficient"
                    limits = ["项目映射不足"]
            elif call.tool == "aggregate":
                data = dict(grain="project", metric="delivery", coverage_batch_id="delivery1")
                if not options.get("aggregate", True):
                    status, refs, data = "forbidden", [], {}
            elif call.tool == "statistics":
                data = dict(
                    coverage_batch_id="delivery1",
                    period=dict(start="2026-07-01", end="2026-09-30"),
                    projects={
                        p: dict(coverage_state="verified", full_period=dict(rate_percent=90))
                        for p in projects
                        if p != options.get("missing")
                    },
                )
                if "missing" in options:
                    status = "insufficient"
                    limits = [f"2026-Q3 项目 {options['missing']} 缺少交付记录"]
                    refs = [assets[p] for p in data["projects"]]
            else:
                raise ValueError("unregistered synthetic tool")
        return ToolResult(
            status=status, scope=scope, evidence_refs=refs, data=data, limitations=limits
        ).model_copy(deep=True)

    return observe, allowed
