import json
import subprocess
import sys
from collections import defaultdict
from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_delivery_stats import coverage, record
from test_m03_b1 import generated, rows  # noqa: F401
from test_resources import workbench  # noqa: F401

from app.database import session_scope
from app.main import app
from app.modules.identity import admin
from app.modules.operations.schema import SchemaStatus

URL = "/api/v1/assets/milestone/stats/on_time_delivery"


def request(*codes, batch="demo-1", period=None, **extra):
    return {
        "batch_id": batch,
        "project_codes": list(codes),
        "period": period
        or {
            "kind": "month",
            "year": 2026,
            "month": 11,
        },
        **extra,
    }


def test_fixed_statistics_require_session(monkeypatch):
    monkeypatch.setattr("app.main.schema_status", lambda: SchemaStatus("ready", "test", "test"))
    with TestClient(app) as client:
        assert client.post(URL, json=request("rd1")).status_code == 401


def test_reads_explicit_published_batch_with_live_scope_and_definitions(workbench):  # noqa: F811
    from app.modules.assets.delivery_models import DeliveryPublication, ProjectScope
    from app.modules.assets.delivery_store import PublicationConflict, publish_delivery_batch

    actors, ids, _ = workbench
    snapshot = date(2026, 11, 30)
    statement = coverage("2026-10-01", "2026-11-30")
    data = DeliveryPublication(
        batch_id="demo-1",
        asset_version="deliveries-1",
        snapshot_date=snapshot,
        records_by_project={
            "rd1": [record("M1", "2026-11-12", "2026-11-12"), record("M2", "2026-11-30")],
            "prod1": [record("P1", "2026-11-03")],
        },
        scope={"rd1": ProjectScope(coverage=[statement]), "prod1": ProjectScope(coverage=[])},
    )
    with session_scope() as session:
        assert publish_delivery_batch(session, data) is True
        assert publish_delivery_batch(session, data) is False
        empty_coverage = data.model_copy(
            update={
                "batch_id": "demo-2",
                "scope": {"rd1": ProjectScope()},
            }
        )
        assert publish_delivery_batch(session, empty_coverage) is True
    with pytest.raises(PublicationConflict), session_scope() as session:
        publish_delivery_batch(
            session,
            data.model_copy(
                update={
                    "records_by_project": {**data.records_by_project, "rd1": []},
                }
            ),
        )
    with pytest.raises(PublicationConflict), session_scope() as session:
        publish_delivery_batch(session, data.model_copy(update={"scope": {"rd1": ProjectScope()}}))

    response = actors["owner"].post(URL, json=request("rd1", group_by="status"))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert (payload["batch_id"], payload["asset_version"]) == ("demo-1", "deliveries-1")
    assert payload["period"] == {"start": "2026-11-01", "end": "2026-11-30"}
    assert payload["status_group_basis"] == "batch_snapshot_status"
    full = payload["projects"]["rd1"]["full_period"]
    assert (full["on_time"], full["due"], full["rate_percent"]) == (1, 2, 50)
    assert full["status_groups"]["已完成"]["on_time"] == 1
    assert full["status_groups"]["进行中"]["due"] == 1
    assert payload["projects"]["rd1"]["coverage_evidence"][0]["source_ref"] == statement.source_ref
    assert "prod1" not in response.text
    custom = request("rd1", group_by="status", period={"kind": "custom", **payload["period"]})
    assert actors["owner"].post(URL, json=custom).json() == payload
    quarter = request("rd1", period={"kind": "quarter", "year": 2026, "quarter": 4})
    quarter_report = actors["owner"].post(URL, json=quarter).json()
    assert quarter_report["projects"]["rd1"]["gaps"] == [
        {"start": "2026-12-01", "end": "2026-12-31"}
    ]
    quarter_custom = request("rd1", period={"kind": "custom", **quarter_report["period"]})
    assert actors["owner"].post(URL, json=quarter_custom).json() == quarter_report
    assert (
        actors["owner"]
        .post(URL, json=request("rd1", batch="demo-2"))
        .json()["projects"]["rd1"]["full_period"]
        is None
    )
    assert actors["owner"].post(URL, json=request("rd1", batch="missing")).status_code == 404
    assert actors["owner"].post(URL, json=request("rd1", "prod1")).status_code == 404
    assert actors["operator"].post(URL, json=request("rd1")).status_code == 404
    assert actors["owner"].post(URL, json=request("rd1", sql="select 1")).status_code == 422
    invalid = actors["owner"].post(
        URL,
        json=request(
            "rd1",
            period={
                "kind": "custom",
                "start": "2026-11-30",
                "end": "2026-11-01",
            },
        ),
    )
    assert invalid.status_code == 422 and "起始日期不能晚于结束日期" in invalid.text
    with session_scope() as session:
        session.execute(
            text(
                "UPDATE project_grant SET revoked_at = :now "
                "WHERE account_id = :id AND project_code = 'rd1'"
            ),
            {"now": datetime.now(UTC), "id": ids["owner"]},
        )
    assert actors["owner"].post(URL, json=request("rd1")).status_code == 404


def test_m03_b1_baseline_can_be_registered_and_replayed(workbench, generated, tmp_path):  # noqa: F811
    actors, ids, _ = workbench
    source_project = "SIM-P001"
    baseline = generated / "baseline"
    with session_scope() as session:
        project = admin.create_project(
            session, None, source_project, source_project, "isolated delivery test"
        ).code
        admin.set_grant(session, None, ids["owner"], "project", project, True, "read", "test")

    history = defaultdict(list)
    for row in rows(baseline, "delivery_history"):
        if row["project_id"] == source_project:
            history[row["milestone_no"]].append(
                {
                    key: value
                    for key, value in row.items()
                    if key not in {"project_id", "milestone_no"}
                }
            )
    fields = ("milestone_no", "first_commitment_date", "actual_completion_date", "status")
    source_rows = [
        {**{field: row[field] for field in fields}, "history": history[row["milestone_no"]]}
        for row in rows(baseline, "milestone")
        if row["project_id"] == source_project
    ]
    evidence = coverage("2026-11-01", "2026-11-30").model_dump(mode="json")
    publication = tmp_path / "delivery.json"
    publication.write_text(
        json.dumps(
            {
                "batch_id": "m03-b1-b2",
                "asset_version": "sim-baseline-v1-delivery",
                "snapshot_date": "2026-11-30",
                "records_by_project": {project: source_rows},
                "scope": {project: {"coverage": [evidence]}},
            }
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "app.modules.assets.delivery_maintenance", str(publication)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    result = actors["owner"].post(URL, json=request(project, batch="m03-b1-b2"))
    assert result.status_code == 200, result.text
    full = result.json()["projects"][project]["full_period"]
    assert (full["on_time"], full["due"], full["rate_percent"], full["cancelled_before_due"]) == (
        2,
        4,
        50,
        1,
    )
    assert full["cancellation_evidence"][0]["decision_ref"] == "SIM-CANCEL-M0004"
    with (
        pytest.raises(IntegrityError, match="delivery_stat_scope is immutable"),
        session_scope() as session,
    ):
        session.execute(text("UPDATE delivery_stat_scope SET evidence = '{}'"))
