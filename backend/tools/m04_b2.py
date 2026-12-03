"""Generate a reviewable starter glossary from the M03 simulated sources."""

import argparse
import json
from pathlib import Path

from tools.m03_baseline import asset_catalog
from tools.m03_knowledge import TOPICS


def starter_glossary():
    catalog = asset_catalog()
    milestone = catalog["assets"]["milestone"]
    project_title, _, project_note, _ = TOPICS["systems"][0]
    production_title, _, production_note, _ = TOPICS["systems"][2]
    owner = (
        f"{milestone['label']}的模拟对照使用 milestone_owner（里程碑负责人），"
        "对应资产目录的 owner_ref。"
    )
    due = "effective_due_date（有效到期日）用于确定应交项所归属的统计期间。"
    project_pm = "PM（Project Manager，项目经理）由项目交付组负责维护。"
    production_pm = "PM（Production Management，生产管理）由生产运营组负责维护。"
    return [
        {
            "filename": "sim-project-system.md",
            "system_code": "project-system",
            "body": f"# 项目管理系统\n\n模拟资料，适用于项目管理系统。\n\n"
            f"## {project_title}\n\n{project_note}\n\n{owner}\n\n{due}\n\n{project_pm}\n",
            "terms": [
                {
                    "canonical": "milestone_owner",
                    "aliases": ["里程碑负责人", "owner_ref"],
                    "system_name": "项目管理系统",
                    "quote": owner,
                },
                {
                    "canonical": "effective_due_date",
                    "aliases": ["有效到期日"],
                    "system_name": "项目管理系统",
                    "quote": due,
                },
                {
                    "canonical": "项目经理",
                    "aliases": ["PM", "Project Manager"],
                    "system_name": "项目管理系统",
                    "quote": project_pm,
                },
            ],
        },
        {
            "filename": "sim-production-system.md",
            "system_code": "prod-system",
            "body": f"# 生产管理系统\n\n模拟资料，适用于生产管理系统。\n\n"
            f"## {production_title}\n\n{production_note}\n\n{production_pm}\n",
            "terms": [
                {
                    "canonical": "生产管理",
                    "aliases": ["PM", "Production Management"],
                    "system_name": "生产管理系统",
                    "quote": production_pm,
                },
            ],
        },
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    target = parser.parse_args().output
    target.mkdir(parents=True, exist_ok=True)
    sources = starter_glossary()
    for source in sources:
        (target / source["filename"]).write_text(source.pop("body"), encoding="utf-8")
    manifest = {
        "kind": "simulated",
        "asset_catalog": asset_catalog()["dictionary_version"],
        "sources": sources,
    }
    (target / "glossary.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Generated {len(sources)} simulated knowledge sources and glossary: {target}")


if __name__ == "__main__":
    main()
