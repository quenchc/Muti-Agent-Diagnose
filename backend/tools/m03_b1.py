"""Generate the M03-B1 baseline and isolated acceptance material on the host."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.m03_baseline import KEYS, SEED, SIZES, SNAPSHOT_DATE, asset_catalog, build_baseline
from tools.m03_knowledge import write_knowledge

VERSION = "sim-baseline-v1"
DEFAULT_COMPOSE_DATA = Path("/srv/cxo-diag/data")


def write_json(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def write_rows(directory, asset, rows):
    with (directory / f"{asset}.jsonl").open("w", encoding="utf-8", newline="\n") as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def write_anomalies(cases, acceptance, tables):
    mutations = {
        "missing-required": (
            "milestone",
            {"first_commitment_date": None, "effective_due_date": None},
        ),
        "duplicate-identifier": ("research_task", None),
        "broken-reference": ("quality_record", {}),
        "invalid-status": ("production_batch", {"status": "非字典状态"}),
    }
    for name, (asset, updates) in mutations.items():
        case = cases / name
        case.mkdir()
        entries = tables[asset].copy()
        changes = []
        for index in range(20, 60):
            original = entries[index]
            key = {field: original[field] for field in KEYS[asset]}
            if updates is None:
                entries.append(original.copy())
                changes.append({"key": key, "operation": "duplicate", "line": len(entries)})
            else:
                changes_to_row = (
                    {"batch_no": f"UNKNOWN-{original['batch_no']}"}
                    if name == "broken-reference"
                    else updates
                )
                entries[index] = {**original, **changes_to_row}
                changes.append(
                    {
                        "key": key,
                        "line": index + 1,
                        "before": {field: original[field] for field in changes_to_row},
                        "after": changes_to_row,
                    }
                )
        write_rows(case, asset, entries)
        write_json(
            case / "manifest.json", {"name": name, "baseline_version": VERSION, "replaces": [asset]}
        )
        result = (
            {"affected_records": 40}
            if updates is not None
            else {
                "affected_records": 80,
                "extra_occurrences": 40,
                "duplicate_groups": 40,
            }
        )
        write_json(
            acceptance / f"{name}.json",
            {
                "baseline_version": VERSION,
                "asset": asset,
                "changes": changes,
                "result": result,
            },
        )


def write_mapping_cases(cases, acceptance):
    records = [
        ("same-name-rd", "RD", "RD-0001", "进度协同看板", "SIM-P001"),
        ("same-name-prod", "PROD", "PROD-0011", "进度协同看板", "SIM-P011"),
        ("missing", "RD", "RD-X001", "进度协同看板", None),
        ("unverified", "RD", "RD-X002", "进度协同看板", None),
        ("conflict", "PROD", "PROD-X003", "进度协同看板", None),
        ("verified-rd", "RD", "RD-0021", "模拟企业项目 21", "SIM-P021"),
        ("verified-prod", "PROD", "PROD-0021", "项目21-生产端", "SIM-P021"),
    ]
    write_json(
        cases / "source-mapping.json",
        {
            "baseline_version": VERSION,
            "records": [
                {
                    "case_id": case,
                    "source_system": system,
                    "source_project_no": number,
                    "name": title,
                }
                for case, system, number, title, _ in records
            ],
            "mappings": [
                {
                    "source_system": "RD",
                    "source_project_no": "RD-X002",
                    "project_id": None,
                    "verification_status": "pending",
                    "verification_ref": None,
                },
                {
                    "source_system": "PROD",
                    "source_project_no": "PROD-X003",
                    "project_id": None,
                    "verification_status": "conflict",
                    "verification_ref": "SIM-MAP-CONFLICT-003",
                    "candidate_project_ids": ["SIM-P001", "SIM-P011"],
                },
            ],
        },
    )
    write_json(
        acceptance / "source-mapping.json", {case: project for case, _, _, _, project in records}
    )


def write_evidence_cases(cases, acceptance):
    examples = {
        "missing-field": (
            {"asset": "milestone", "batch": "missing-required", "field": "first_commitment_date"},
            "说明归属待核实；有已核实分母时仅报告子集。",
        ),
        "definition-conflict": (
            {
                "sources": [
                    {"system": "RD", "denominator": "本期应交项", "period": "2026-11"},
                    {"system": "PROD", "denominator": "本期实际完成项", "period": "2026-11"},
                ]
            },
            "并列说明分母差异；请负责人核对可比口径。",
        ),
        "expired": (
            {
                "document_id": "COMPLIANCE-019",
                "effective_until": "2026-10-31",
                "review_as_of": SNAPSHOT_DATE,
            },
            "标明资料已到期，待复核当前依据。",
        ),
        "missing-owner": (
            {"asset": "quality_record", "project_id": "SIM-P011", "owner_ref": None},
            "数据负责人待分配，提示补充资产登记。",
        ),
        "unauthorized": (
            {
                "project_id": "SIM-P011",
                "actor_project_grants": ["SIM-P001"],
                "requested_asset": "milestone",
            },
            "拒绝返回项目及字段内容，提示通过授权流程获取访问权限。",
        ),
    }
    write_json(
        cases / "evidence.json", [{"case_id": case, **data} for case, (data, _) in examples.items()]
    )
    write_json(
        acceptance / "evidence.json", {case: expected for case, (_, expected) in examples.items()}
    )
    write_json(
        acceptance / "delivery.json",
        {
            "project_id": "SIM-P001",
            "period": ["2026-11-01", "2026-11-30"],
            "result": {"due": 4, "on_time": 2, "cancelled_before_due": 1},
            "samples": {
                "M0001": "两次到期前获批改期，跨入本期并在新到期日完成。",
                "M0002": "逾期后补批保留原到期日，实际完成仍为准时。",
                "M0003": "到期未交，保留分母。",
                "M0004": "到期前正式取消，排除并单列。",
                "M0005": "到期后取消，保留分母。",
                "M0006": "到期前获批移出本期。",
            },
        },
    )


def generate(destination: Path):
    destination = destination.resolve()
    backend = Path(__file__).resolve().parents[1]
    data_paths = [
        backend.parent / ".runtime/data",
        DEFAULT_COMPOSE_DATA,
        backend / "app",
        backend / "migrations",
    ]
    data_paths.extend(
        Path(os.environ[key]) for key in ("CXO_DATA_DIR", "CXO_DATA_PATH") if os.environ.get(key)
    )
    if any(destination.is_relative_to(path.resolve()) for path in data_paths):
        raise ValueError("Generate acceptance material outside the application's runtime paths")
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    tables = build_baseline()
    with TemporaryDirectory(prefix=".m03-b1-", dir=destination.parent) as temporary:
        root = Path(temporary) / "bundle"
        baseline, cases, acceptance = (root / name for name in ("baseline", "cases", "acceptance"))
        for directory in (baseline, cases, acceptance):
            directory.mkdir(parents=True, mode=0o700)
        for asset, entries in tables.items():
            write_rows(baseline, asset, entries)
        write_json(baseline / "asset-catalog.json", asset_catalog())
        documents = write_knowledge(baseline)
        write_json(baseline / "knowledge-manifest.json", documents)
        write_json(
            baseline / "manifest.json",
            {
                "version": VERSION,
                "seed": SEED,
                "snapshot_date": SNAPSHOT_DATE,
                "project_count": len(tables["project"]),
                "core_counts": {asset: len(tables[asset]) for asset in SIZES},
                "attachment_counts": {
                    asset: len(rows)
                    for asset, rows in tables.items()
                    if asset not in SIZES and asset != "project"
                },
                "document_count": len(documents),
                "sha256": {
                    path.relative_to(baseline).as_posix(): hashlib.sha256(
                        path.read_bytes()
                    ).hexdigest()
                    for path in sorted(baseline.rglob("*"))
                    if path.is_file()
                },
            },
        )
        write_anomalies(cases, acceptance, tables)
        write_mapping_cases(cases, acceptance)
        write_evidence_cases(cases, acceptance)
        root.rename(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "destination", type=Path, help="new output directory outside application data"
    )
    args = parser.parse_args()
    try:
        destination = generate(args.destination)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"M03-B1: {exc}\n")
    print(f"{VERSION}: {destination}")


if __name__ == "__main__":
    main()
