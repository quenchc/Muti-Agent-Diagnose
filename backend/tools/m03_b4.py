"""Register the B1 named case inputs as explicitly selected quality-only versions."""

import argparse
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.database import session_scope
from app.modules.assets.template_schema import TEMPLATES
from app.modules.assets.template_store import records, register_asset_version, scopes, versions
from app.modules.assets.templates import TemplateError, TemplateRow, template_project_code

CASES = {
    "missing-required": "milestone",
    "duplicate-identifier": "research_task",
    "broken-reference": "quality_record",
    "invalid-status": "production_batch",
}
CHANGED_FIELDS = {
    "missing-required": {"first_commitment_date", "effective_due_date"},
    "broken-reference": {"batch_no"},
    "invalid-status": {"status"},
}


def _input(directory: Path):
    directory = directory.resolve()
    asset = CASES.get(directory.name)
    if asset is None or directory.parent.name != "cases":
        raise TemplateError("请选择 B1 cases 目录中的命名输入批次")
    manifest_path, path = directory / "manifest.json", directory / f"{asset}.jsonl"
    if any(file.resolve().parent != directory for file in (manifest_path, path)):
        raise TemplateError("异常输入文件须位于所选批次目录")
    manifest = json.loads(manifest_path.read_bytes())
    if manifest != {
        "name": directory.name,
        "baseline_version": "sim-baseline-v1",
        "replaces": [asset],
    }:
        raise TemplateError("异常输入清单与 B1 命名批次不符")
    return asset, path


def _signature(row: dict) -> str:
    return json.dumps(row, sort_keys=True, ensure_ascii=False)


def _baseline_rows(session, asset, version, directory):
    source = directory / f"{asset}.jsonl"
    manifest = directory / "manifest.json"
    if any(path.resolve().parent != directory for path in (source, manifest)):
        raise TemplateError("源基线须在配套 baseline 目录中")
    proof = json.loads(manifest.read_bytes())
    content = source.read_bytes()
    if (
        proof.get("version") != "sim-baseline-v1"
        or proof.get("sha256", {}).get(source.name) != sha256(content).hexdigest()
    ):
        raise TemplateError("B1 源基线摘要不匹配")
    original = [json.loads(line) for line in content.splitlines()]
    registered = session.scalars(
        select(records.c.data).where(records.c.asset_code == asset, records.c.version == version)
    )
    if Counter(map(_signature, original)) != Counter(map(_signature, registered)):
        raise TemplateError(f"已登记版本 {asset}/{version} 与 B1 基线内容不同")
    return original


def _check_overlay(name, normal, case):
    if name == "duplicate-identifier":
        keys = {_signature(row) for row in normal}
        added = case[len(normal) :]
        valid = (
            len(added) >= 40
            and case[: len(normal)] == normal
            and all(_signature(row) in keys for row in added)
        )
    else:
        changes = [
            {key for key in before if before[key] != after[key]}
            for before, after in zip(normal, case)
        ]
        allowed = CHANGED_FIELDS[name]
        valid = (
            len(normal) == len(case)
            and sum(bool(fields) for fields in changes) >= 40
            and all(fields <= allowed for fields in changes)
        )
    if not valid:
        raise TemplateError("异常输入未完整保留基线或变动范围与命名批次不一致")


def register_case(session, baseline_version: str, directory: Path) -> tuple[str, str, int]:
    asset, path = _input(directory)
    version = f"{baseline_version}-{directory.name}"
    if len(version) > 64:
        raise TemplateError("异常版本编号超过 64 字符，请缩短基线版本编号")
    with session.begin_nested():
        dependencies = session.scalar(
            select(versions.c.dependencies).where(
                versions.c.asset_code == asset,
                versions.c.version == baseline_version,
                versions.c.quality_only.is_(False),
            )
        )
        if dependencies is None:
            raise TemplateError("需先登记该资产的正常基线")
        baseline = path.parent.parent.parent / "baseline"
        original = _baseline_rows(session, asset, baseline_version, baseline)
        for parent, parent_version in dependencies.items():
            _baseline_rows(session, parent, parent_version, baseline)
        projects = sorted(
            session.scalars(
                select(scopes.c.project_code).where(
                    scopes.c.asset_code == asset,
                    scopes.c.version == baseline_version,
                )
            )
        )
        known_sources = {
            (
                template_project_code(row["project_id"]),
                row["source_system"],
                row["source_project_no"],
            )
            for row in original
        }
        rows = []
        with path.open(encoding="utf-8") as source:
            for line, content in enumerate(source, 1):
                if line > 50_000 or len(content) > 16_000:
                    raise TemplateError("异常输入超出模板规模上限")
                data = json.loads(content)
                if (
                    not isinstance(data, dict)
                    or data.keys() != set(TEMPLATES[asset].fields)
                    or any(
                        value is not None and type(value) not in (str, int)
                        for value in data.values()
                    )
                ):
                    raise TemplateError(f"异常输入第 {line} 行字段结构无效")
                key = (
                    template_project_code(data["project_id"]),
                    data["source_system"],
                    data["source_project_no"],
                )
                if key not in known_sources:
                    raise TemplateError(f"异常输入第 {line} 行的来源超出正常基线")
                rows.append(TemplateRow(line, data))
        _check_overlay(directory.name, original, [row.data for row in rows])
        register_asset_version(
            session, asset, version, path, rows, projects, dependencies, quality_only=True
        )
    return asset, version, len(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline_version")
    parser.add_argument("case_directory", type=Path)
    args = parser.parse_args()
    try:
        with session_scope() as session:
            asset, version, rows = register_case(
                session, args.baseline_version, args.case_directory
            )
    except (OSError, ValueError, SQLAlchemyError) as exc:
        parser.exit(1, f"Quality case: {exc}\n")
    print(asset, version, rows)


if __name__ == "__main__":
    main()
