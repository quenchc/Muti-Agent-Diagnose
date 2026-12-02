import csv
from shutil import copyfile

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_asset_preview_api import prepare_templates
from test_asset_templates import milestone
from test_m03_b1 import generated, rows  # noqa: F401
from test_resources import workbench  # noqa: F401

from app.database import session_scope
from app.modules.assets.preview import PreviewConfig, save_preview_config
from app.modules.assets.template_schema import TEMPLATES
from app.modules.assets.template_store import ImportManifest, import_templates
from app.modules.assets.templates import TemplateError
from app.modules.identity import admin
from app.modules.identity.models import Account
from tools.m03_b4 import CASES, register_case


def path(asset):
    return f"/api/v1/assets/{asset}/dq-results"


def test_baseline_and_named_cases_use_same_rules_and_keep_answers_offline(workbench, generated):  # noqa: F811
    actors, people, root = workbench
    baseline = generated / "baseline"
    project_rows = rows(baseline, "project")
    projects = [item["project_id"] for item in project_rows]
    files = {}
    for asset, template in TEMPLATES.items():
        file = root / f"{asset}.csv"
        with file.open("w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, template.fields)
            writer.writeheader()
            writer.writerows(rows(baseline, asset))
        files[asset] = file.name
    with session_scope() as session:
        for item in project_rows:
            admin.create_project(session, None, item["project_id"], item["name"], "test")
        for code in ("sim-p001", "sim-p011"):
            admin.set_grant(session, None, people["owner"], "project", code, True, "read", "test")
        import_templates(
            session, ImportManifest(version="b1-v1", project_codes=projects, files=files), root
        )

    answers = generated / "acceptance"
    with pytest.raises(TemplateError, match="cases"), session_scope() as session:
        register_case(session, "b1-v1", answers)
    cases = {
        "missing-required": ("required_planned", "sim-p001", 40),
        "duplicate-identifier": ("unique", "sim-p001", 80),
        "broken-reference": ("production_link", "sim-p011", 40),
        "invalid-status": ("state", "sim-p011", 40),
    }
    client = actors["owner"]
    for name, (rule, code, abnormal) in cases.items():
        asset = CASES[name]
        query = {"version": "b1-v1", "rule_id": rule, "project_codes": [code]}
        prior = client.post(path(asset), json=query)
        assert prior.status_code == 200, prior.text
        clean = prior.json()
        assert clean["status"] == "completed" and clean["summary"]["abnormal"] == 0
        with session_scope() as session:
            _, version, added = register_case(session, "b1-v1", generated / "cases" / name)
        assert added in (7500, 7540)
        result = client.post(path(asset), json={**query, "version": version}).json()
        assert result["status"] == "completed" and result["quality_only"] is True
        check = result["summary"]
        assert check["abnormal"] == abnormal and len(check["samples"]) == 10
        assert result["rule_version"] == clean["rule_version"]
        assert "acceptance" not in str(result)
        if name == "duplicate-identifier":
            assert (check["duplicate_groups"], check["extra_occurrences"]) == (40, 40)
        assert client.post(path(asset), json=query).json()["summary"] == clean["summary"]
        unavailable = client.get(
            f"/api/v1/assets/{asset}/preview", params={"version": version, "project_code": code}
        )
        assert unavailable.status_code == 404

    mirror = root / "truncated"
    source_dir = mirror / "baseline"
    source_dir.mkdir(parents=True)
    for filename in ("manifest.json", "milestone.jsonl", "source_project_mapping.jsonl"):
        copyfile(baseline / filename, source_dir / filename)
    case = mirror / "cases" / "missing-required"
    case.mkdir(parents=True)
    original_case = generated / "cases" / "missing-required"
    copyfile(original_case / "manifest.json", case / "manifest.json")
    first = (original_case / "milestone.jsonl").read_bytes().splitlines()[0]
    (case / "milestone.jsonl").write_bytes(first + b"\n")
    with pytest.raises(TemplateError, match="完整保留基线"), session_scope() as session:
        register_case(session, "b1-v1", case)


def test_quality_uses_live_field_grants_and_keeps_limits_distinct(workbench, monkeypatch):  # noqa: F811
    from app.modules.assets import quality_service

    actors, people, root = workbench
    prepare_templates(root)
    with (root / "milestone.csv").open("a", encoding="utf-8", newline="") as output:
        csv.writer(output).writerow(milestone("M13", "待客户确认"))
    manifest = ImportManifest(
        version="quality-v1",
        project_codes=["rd1", "prod1"],
        files={
            "project": "project.csv",
            "source_project_mapping": "mapping.csv",
            "milestone": "milestone.csv",
        },
    )
    with session_scope() as session:
        import_templates(session, manifest, root)
    client = actors["owner"]
    query = {"version": "quality-v1", "rule_id": "required_completed", "project_codes": ["rd1"]}
    url = path("milestone")
    state = client.post(url, json={**query, "rule_id": "state"}).json()["summary"]
    assert state["mapping_gaps"] == 1 and state["abnormal"] == 0
    assert state["guidance"][0]["code"] == "mapping_gap"
    baseline = client.post(url, json=query).json()["summary"]
    assert (baseline["applicable"], baseline["verifiable"], baseline["rate_percent"]) == (4, 4, 0)
    with session_scope() as session:
        save_preview_config(session, "milestone", PreviewConfig(columns=["milestone_no"]))
    assert client.post(url, json=query).json()["summary"] == baseline
    with session_scope() as session:
        admin.create_field(
            session,
            session.get(Account, people["operator"]),
            "rd1",
            "actual_completion_date",
            "实际完成日",
            "restricted",
            "test",
        )
    limited = client.post(url, json=query).json()
    assert limited["status"] == "limited"
    assert limited["summary"]["unverifiable"] == 4 and limited["summary"]["rate_percent"] is None
    assert limited["summary"]["abnormal"] == 0 and not limited["summary"]["samples"]
    assert actors["outsider"].post(url, json=query).status_code == 404
    assert client.post(url, json={**query, "fields": ["owner_ref"]}).status_code == 422
    monkeypatch.setattr(quality_service, "ROW_LIMIT", 3)
    limited = client.post(url, json=query).json()
    assert limited["status"] == "incomplete" and limited["summary"] is None
    assert client.post(url, json={**query, "project_codes": ["rd1", "prod1"]}).status_code == 404
    with session_scope() as session:
        assert (
            session.scalar(
                text("SELECT count(*) FROM asset_template_row WHERE asset_code = 'milestone'")
            )
            == 13
        )

    def broken_read(*args):
        raise DBAPIError(None, None, RuntimeError("test backend unavailable"))

    monkeypatch.setattr(quality_service, "_read_side", broken_read)
    failed = client.post(url, json=query).json()
    assert failed["status"] == "failed" and failed["summary"] is None
