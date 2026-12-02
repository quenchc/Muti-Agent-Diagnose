import hashlib
import json
import os
import subprocess
import sys
from collections import Counter

import pytest


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def run_generator(path):
    return subprocess.run(
        [sys.executable, "-m", "tools.m03_b1", str(path)],
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    output = tmp_path_factory.mktemp("m03-b1") / "generated"
    result = run_generator(output)
    assert result.returncode == 0, result.stdout + result.stderr
    return output


def rows(path, asset):
    return [json.loads(line) for line in (path / f"{asset}.jsonl").read_text("utf-8").splitlines()]


def test_baseline_has_confirmed_distribution_and_source_relationships(generated):
    baseline = generated / "baseline"
    projects = rows(baseline, "project")
    assert len({row["project_id"] for row in projects}) == 30
    assert Counter(row["project_type"] for row in projects) == {
        "research": 10,
        "production": 10,
        "handoff": 10,
    }
    groups = Counter(row["customer_code"] for row in projects)
    assert set(groups) == {f"C{i:02}" for i in range(1, 9)}
    assert all(2 <= count <= 6 for count in groups.values())
    assert len({row["division_code"] for row in projects}) == 3
    assert Counter(row["region"] for row in projects) == {"CN": 22, "overseas": 8}
    mapping = rows(baseline, "source_project_mapping")
    assert len(mapping) == 40
    assert all(
        row["verification_status"] == "verified" and row["verification_ref"] for row in mapping
    )
    mapped = {
        (row["source_system"], row["source_project_no"]): row["project_id"] for row in mapping
    }
    for asset, keys in {
        "milestone": ("project_id", "milestone_no"),
        "research_task": ("project_id", "task_no"),
        "production_batch": ("project_id", "batch_no"),
        "quality_record": ("project_id", "batch_no", "record_no"),
    }.items():
        entries = rows(baseline, asset)
        assert len(entries) == len({tuple(row[key] for key in keys) for row in entries}) == 7500
        assert all(
            mapped[row["source_system"], row["source_project_no"]] == row["project_id"]
            for row in entries
        )
    batches = {(row["project_id"], row["batch_no"]) for row in rows(baseline, "production_batch")}
    assert all(
        (row["project_id"], row["batch_no"]) in batches for row in rows(baseline, "quality_record")
    )


def test_sources_with_same_name_and_unresolved_mappings(generated):
    from app.modules.assets.mapping import resolve_project

    fixture = read_json(generated / "cases/source-mapping.json")
    expected = read_json(generated / "acceptance/source-mapping.json")
    mapping = rows(generated / "baseline", "source_project_mapping") + fixture["mappings"]
    result = {
        record["case_id"]: resolve_project(
            mapping, record["source_system"], record["source_project_no"]
        )
        for record in fixture["records"]
    }
    assert result == expected
    assert result["same-name-rd"] != result["same-name-prod"]
    assert result["missing"] is result["unverified"] is result["conflict"] is None
    assert result["verified-rd"] == result["verified-prod"]
    blank = {**mapping[0], "verification_ref": " \t "}
    assert resolve_project([blank], blank["source_system"], blank["source_project_no"]) is None


def test_delivery_result_can_be_recomputed_from_source_history(generated):
    baseline = generated / "baseline"
    expected = read_json(generated / "acceptance/delivery.json")
    project = expected["project_id"]
    milestones = [row for row in rows(baseline, "milestone") if row["project_id"] == project]
    history = {}
    for event in rows(baseline, "delivery_history"):
        if event["project_id"] == project:
            history.setdefault(event["milestone_no"], []).append(event)
    start, end = expected["period"]
    totals = Counter()
    for row in milestones:
        due = row["first_commitment_date"]
        cancelled = None
        for event in sorted(
            history.get(row["milestone_no"], []), key=lambda item: item["sequence_no"]
        ):
            assert event["decision_ref"]
            if event["event_type"] == "reschedule" and event["approved_on"] < due:
                assert event["previous_due_date"] == due
                due = event["new_due_date"]
            if event["event_type"] == "cancel":
                cancelled = event["cancellation_effective_date"]
                assert event["approved_on"] <= cancelled
        assert row["effective_due_date"] == due
        assert row["cancellation_effective_date"] == cancelled
        if not start <= due <= end:
            continue
        if cancelled and cancelled < due:
            totals["cancelled_before_due"] += 1
        else:
            totals["due"] += 1
            if row["actual_completion_date"] and row["actual_completion_date"] <= due:
                totals["on_time"] += 1
    assert dict(totals) == expected["result"] == {"due": 4, "on_time": 2, "cancelled_before_due": 1}
    metric = read_json(baseline / "asset-catalog.json")["assets"]["milestone"]["metrics"][
        "on_time_delivery"
    ]
    assert set(metric["required_fields"]) <= milestones[0].keys()
    assert metric["as_of"] == "period_end"


def test_knowledge_manifest_has_real_local_documents_and_provenance(generated):
    baseline = generated / "baseline"
    docs = read_json(baseline / "knowledge-manifest.json")
    assert len({doc["document_id"] for doc in docs}) == 180
    assert set(Counter(doc["primary_domain"] for doc in docs).values()) == {60}
    assert Counter(doc["primary_language"] for doc in docs) == {"zh": 120, "en": 60}
    assert {doc["kind"] for doc in docs} == {"simulated", "real_standard"}
    assert len({doc["sha256"] for doc in docs}) == 180
    for doc in docs:
        body = (baseline / doc["path"]).read_bytes()
        assert len(body) > 150 and hashlib.sha256(body).hexdigest() == doc["sha256"]
        if doc["kind"] == "real_standard":
            assert doc["official_url"].startswith("https://")
            assert doc["publisher"] and doc["source_locator"] and doc["verified_on"]
        else:
            assert "official_url" not in doc


def test_anomaly_data_and_expected_results_are_separate(generated):
    batches = {
        "missing-required": ("milestone", 7500),
        "duplicate-identifier": ("research_task", 7540),
        "broken-reference": ("quality_record", 7500),
        "invalid-status": ("production_batch", 7500),
    }
    version = read_json(generated / "baseline/manifest.json")["version"]
    for name, (asset, count) in batches.items():
        batch = generated / "cases" / name
        expected = read_json(generated / "acceptance" / f"{name}.json")
        assert read_json(batch / "manifest.json") == {
            "name": name,
            "baseline_version": version,
            "replaces": [asset],
        }
        entries = rows(batch, asset)
        assert len(entries) == count
        assert len(expected["changes"]) == 40
        for change in expected["changes"]:
            target = entries[change["line"] - 1]
            if name == "duplicate-identifier":
                assert all(target[key] == value for key, value in change["key"].items())
            else:
                assert all(target[key] == value for key, value in change["after"].items())
        if name == "broken-reference":
            baseline_batches = {
                (entry["project_id"], entry["batch_no"])
                for entry in rows(generated / "baseline", "production_batch")
            }
            asset_keys = {
                (entry["project_id"], entry["batch_no"], entry["record_no"]) for entry in entries
            }
            assert len(asset_keys) == count
            assert sum((key[0], key[1]) not in baseline_batches for key in asset_keys) == 40
        assert not (batch / "expected.json").exists()
    assert read_json(generated / "acceptance/duplicate-identifier.json")["result"] == {
        "affected_records": 80,
        "extra_occurrences": 40,
        "duplicate_groups": 40,
    }
    cases = read_json(generated / "cases/evidence.json")
    assert {row["case_id"] for row in cases} == {
        "missing-field",
        "definition-conflict",
        "expired",
        "missing-owner",
        "unauthorized",
    }


def test_fixed_seed_produces_byte_identical_outputs(generated, tmp_path):
    second = tmp_path / "second"
    assert run_generator(second).returncode == 0

    def hashes(root):
        return {
            path.relative_to(root): hashlib.sha256(path.read_bytes()).digest()
            for path in root.rglob("*")
            if path.is_file()
        }

    assert hashes(generated) == hashes(second)
    assert run_generator(second).returncode != 0


def test_generator_rejects_the_application_mount(monkeypatch, tmp_path):
    mounted_data = tmp_path / "runtime-data"
    monkeypatch.setenv("CXO_DATA_DIR", str(mounted_data))
    result = run_generator(mounted_data / "fixtures")
    assert result.returncode == 1
    assert "outside the application's runtime paths" in result.stderr
    assert not mounted_data.exists()


@pytest.mark.parametrize("directory", ["app", "migrations"])
def test_generator_rejects_directories_copied_into_runtime_image(monkeypatch, tmp_path, directory):
    from tools import m03_b1

    backend = tmp_path / "backend"
    monkeypatch.setattr(m03_b1, "__file__", str(backend / "tools" / "m03_b1.py"))
    with pytest.raises(ValueError, match="outside the application's runtime paths"):
        m03_b1.generate(backend / directory / "fixtures")
    assert not backend.exists()
