"""Offline only. Run from backend with python -m tools.b8 NEW_DIRECTORY."""

import csv
import json
import sys
from pathlib import Path
from time import perf_counter

from app.modules.diagnosis.agent_contracts import REVISION_GRAPH
from app.modules.diagnosis.fit_types import SolutionFit
from app.modules.evaluation.adapters import trace_synthetic_tool
from app.modules.evaluation.aggregation import comparison_summary
from app.modules.evaluation.results import comparison_metrics
from tools.b0 import CASES, capture, request
from tools.b8_fixture import fixture
from tools.b8_modes import augmented, collaborative, result, single

ADAPTERS = {"A": single, "B+": augmented, "C": collaborative}
VERSIONS = {
    "A": "single-script-v1",
    "B": "legacy-v1",
    "B+": "legacy-enriched-v1",
    "C": REVISION_GRAPH,
}


def schedule(repeats):
    modes = list(VERSIONS)
    for i in range(repeats):
        for j, case in enumerate(CASES):
            offset = (i + j) % len(modes)
            for mode in modes[offset:] + modes[:offset]:
                yield case, i + 1, mode


def evaluate(case, repeat, mode):
    options, expected, forbidden = CASES[case]
    req = request(case, {"required": False, **options})
    trace = []
    row = dict(
        case=case,
        repeat=repeat,
        mode=mode,
        version=VERSIONS[mode],
        requirement_version=str(req.requirement_version_id),
        batch=req.card.batch_id,
        role="project_owner",
        corpus="B0" if mode == "B" else "B8-DEV01-v1",
        tool_limit_per_domain=8,
        expected=expected,
        forbidden=forbidden,
        model="script-v1",
        attempts=0,
        cost_cny=0,
        wait_ms=0,
        input_tokens=0,
        output_tokens=0,
        trace=trace,
        state="ok",
        result={},
    )
    start = perf_counter()
    try:
        if mode == "B":
            old = capture(case, options, expected, forbidden)
            trace.extend(
                dict(expert=e, status=t["result"]["status"], **t)
                for rnd in old["rounds"]
                for e, expert in rnd["experts"].items()
                for t in expert["tools"]
            )
            if any(
                ref not in old["allowed_refs"]
                for t in trace
                for ref in t["result"]["evidence_refs"]
            ):
                raise PermissionError("historical evidence outside fixture")
            row["result"] = result(
                SolutionFit.model_validate(old["judgment"]["solution_fit"]),
                lookup=old["judgment"]["lookup"],
            )
        else:
            observe, allowed = fixture(req, options)
            invoke = trace_synthetic_tool(observe, trace, allowed)
            row["result"] = ADAPTERS[mode](req, invoke)
    except Exception as exc:
        row.update(
            state="limited" if isinstance(exc, TimeoutError) else "failed", error=type(exc).__name__
        )
    row["elapsed_ms"] = round(1000 * (perf_counter() - start), 3)
    row["metrics"] = comparison_metrics(case, row["result"], trace)
    return row


def main(folder):
    folder.mkdir(parents=True, exist_ok=False)
    rows = []
    with (folder / "runs.jsonl").open("x", encoding="utf8") as out:
        for args in schedule(4):
            row = evaluate(*args)
            print(json.dumps(row, ensure_ascii=False), file=out, flush=True)
            rows.append(row)
    summary = {
        mode: {
            group: comparison_summary(
                [r for r in rows if r["mode"] == mode and r["repeat"] > 1 and r["case"] in cases]
            )
            for group, cases in {
                "simple": ["D01"],
                "cross": list(CASES)[1:],
                "all": list(CASES),
            }.items()
        }
        for mode in VERSIONS
    }
    (folder / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf8")
    with (folder / "cases.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            [
                "案例",
                "轮次",
                "模式",
                "状态",
                "主要结论命中",
                "工具次数",
                "毫秒",
                "可直接复用",
                "映射覆盖",
                "修订",
                "审核角色",
                "预期",
                "禁止",
            ]
        )
        for row in rows:
            observed = row["result"]
            writer.writerow(
                [
                    row["case"],
                    row["repeat"],
                    row["mode"],
                    row["state"],
                    row["metrics"]["coverage"],
                    len(row["trace"]),
                    row["elapsed_ms"],
                    observed.get("reuse"),
                    observed.get("coverage"),
                    observed.get("revised"),
                    ",".join(observed.get("roles", [])),
                    row["expected"],
                    row["forbidden"],
                ]
            )
    for mode in VERSIONS:
        print(mode, summary[mode]["all"])
    if any(r["state"] != "ok" for r in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
