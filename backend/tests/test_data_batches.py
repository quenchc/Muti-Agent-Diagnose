from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_asset_preview_api import PROJECT_COLUMNS, prepare_templates
from test_asset_templates import MILESTONE, milestone, write_csv
from test_resources import workbench  # noqa: F401

from app.database import session_scope
from app.modules.assets.template_store import ImportManifest, import_templates
from app.modules.identity import admin
from app.modules.identity.errors import IdentityError
from app.modules.identity.models import Account
from app.modules.resources.service import publish_report

REQUIREMENTS = "/api/v1/requirements"
OLD = "2026-11-30"
NEW = "2026-12-31"


def call(client, method, path, payload=None, status=200):
    response = client.request(method, path, json=payload)
    assert response.status_code == status, response.text
    return response.json()


def create_card(client):
    return call(
        client,
        "POST",
        REQUIREMENTS,
        {"project_codes": ["rd1"], "fields": {"goal": "核对里程碑"}, "requires_data_batch": True},
        201,
    )


def card_url(card, action):
    return f"{REQUIREMENTS}/{card['requirement_id']}/{action}"


def confirm(client, card, status=201):
    return call(client, "POST", card_url(card, "confirm"), {"revision": card["revision"]}, status)


def bind(client, batch_id):
    card = create_card(client)
    selected = call(
        client,
        "PUT",
        card_url(card, "draft/data-batch"),
        {
            "revision": card["revision"],
            "batch_id": batch_id,
        },
    )
    return confirm(client, selected)


def register(
    batch_id,
    *,
    as_of=OLD,
    milestone_version="ms-v1",
    project_version="ms-v1",
    project_date=None,
    kind="ordinary",
    restricted=False,
    delivery_batch_id=None,
):
    from app.modules.assets.batch_store import BatchPublication, publish_batch

    assets = {
        "milestone": {
            "version": milestone_version,
            "business_as_of": as_of,
            "source_ref": "导出说明",
        },
    }
    if project_version:
        assets["project"] = {
            "version": project_version,
            "business_as_of": project_date or as_of,
            "source_ref": "主表覆盖说明",
            "complete_projects": ["rd1"],
        }
    with session_scope() as session:
        publish_batch(
            session,
            BatchPublication.model_validate(
                {
                    "batch_id": batch_id,
                    "title": batch_id,
                    "kind": kind,
                    "business_as_of": as_of,
                    "project_codes": ["rd1"],
                    "assets": assets,
                    "restricted": restricted,
                    "delivery_batch_id": delivery_batch_id,
                }
            ),
        )


@pytest.fixture
def data_workspace(workbench):  # noqa: F811
    actors, accounts, root = workbench
    prepare_templates(root)
    original = milestone("M01", "已完成", "RD1")
    write_csv(root / "milestone.csv", MILESTONE, [original])
    write_csv(root / "milestone-v2.csv", MILESTONE, [(*original[:6], "2026-11-21", *original[7:])])
    write_csv(
        root / "missing.csv",
        PROJECT_COLUMNS,
        [
            ("prod1", "生产项目", "production", "C01", "BU2", "CN", "进行中"),
        ],
    )
    with session_scope() as session:
        for version, files, refs in [
            (
                "ms-v1",
                {
                    "project": "project.csv",
                    "source_project_mapping": "mapping.csv",
                    "milestone": "milestone.csv",
                },
                {},
            ),
            ("ms-v2", {"milestone": "milestone-v2.csv"}, {"source_project_mapping": "ms-v1"}),
            ("project-missing", {"project": "missing.csv"}, {}),
        ]:
            import_templates(
                session,
                ImportManifest(
                    version=version, project_codes=["rd1", "prod1"], files=files, references=refs
                ),
                root,
            )
    return actors, accounts


def test_selection_keeps_card_batch_and_rechecks_access_before_confirming(data_workspace):
    actors, accounts = data_workspace
    owner = actors["owner"]
    empty = create_card(owner)
    assert empty["data_batch"]["options"] == []
    assert confirm(owner, empty, 409)["code"] == "data_batch_reselect"

    from app.modules.assets.batch_store import set_batch_access, set_current_batch

    register("november", restricted=True)
    with session_scope() as session:
        set_batch_access(session, "november", accounts["owner"], True)
    unselected = create_card(owner)
    assert unselected["data_batch"]["selected"] is None
    assert [item["batch_id"] for item in unselected["data_batch"]["options"]] == ["november"]
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "november")
    kept, moved, revoked = (create_card(owner) for _ in range(3))
    register("december", as_of=NEW, milestone_version="ms-v2")
    register("named-case", kind="anomaly")
    assert any(
        item["requirement_id"] == kept["requirement_id"]
        for item in call(owner, "GET", REQUIREMENTS)
    )
    assert not call(actors["member"], "GET", REQUIREMENTS)
    assert create_card(owner)["data_batch"]["selected"]["batch_id"] == "november"
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "december")
    refreshed = call(owner, "GET", card_url(kept, "draft"))
    assert refreshed["data_batch"]["selected"]["business_as_of"] == OLD
    assert refreshed["data_batch"]["current"]["business_as_of"] == NEW
    assert {item["batch_id"] for item in refreshed["data_batch"]["options"]} == {
        "november",
        "december",
    }
    assert [
        item["batch_id"]
        for item in call(owner, "GET", card_url(kept, "draft?include_anomalies=true"))[
            "data_batch"
        ]["anomalies"]
    ] == ["named-case"]
    moved = call(
        owner,
        "PUT",
        card_url(moved, "draft/data-batch"),
        {"revision": moved["revision"], "batch_id": "december"},
    )
    original, switched = confirm(owner, kept), confirm(owner, moved)
    assert original["data_batch"]["business_as_of"] == OLD
    assert switched["data_batch"]["business_as_of"] == NEW
    with session_scope() as session:
        set_batch_access(session, "november", accounts["owner"], False)
        set_current_batch(session, ["rd1"], "november")
    assert confirm(owner, revoked, 409)["code"] == "data_batch_reselect"
    refreshed = call(owner, "GET", card_url(revoked, "draft"))
    assert (
        refreshed["data_batch"]["selected"] is None
        and refreshed["data_batch"]["selection_unavailable"]
    )
    assert [item["batch_id"] for item in refreshed["data_batch"]["options"]] == ["december"]
    assert refreshed["data_batch"]["current"] is None
    assert call(owner, "GET", card_url(kept, "versions/1"), status=404)["code"] == "not_found"
    with session_scope() as session:
        assert session.scalar(text("SELECT count(*) FROM requirement_version")) == 2
        assert session.scalar(text("SELECT count(*) FROM model_call_ledger")) == 0


def test_shared_versions_historical_readback_and_cross_asset_limits(data_workspace):
    actors, accounts = data_workspace
    owner = actors["owner"]

    def check(version):
        return call(
            owner,
            "POST",
            card_url(version, "versions/1/data-batch/milestone/dq-results"),
            {"rule_id": "project_link"},
        )

    register("original")
    original = bind(owner, "original")
    register("corrected", as_of=NEW, milestone_version="ms-v2")
    corrected = bind(owner, "corrected")
    before = call(owner, "GET", card_url(original, "versions/1"))
    assert before["available_batch_update"]["batch_id"] == "corrected"
    for card, due, source_version in (
        (original, "2026-11-20", "ms-v1"),
        (corrected, "2026-11-21", "ms-v2"),
    ):
        checked = check(card)
        assert (checked["asset_version"], checked["target_version"]) == (source_version, "ms-v1")
        assert checked["summary"]["verifiable"] == 1 and checked["summary"]["abnormal"] == 0
        preview = call(
            owner, "GET", card_url(card, "versions/1/data-batch/milestone/preview?project_code=rd1")
        )
        assert preview["rows"][0]["values"]["effective_due_date"] == due
        with session_scope() as session:
            report = publish_report(
                session, accounts["owner"], UUID(card["id"]), {}, [], diagnosis_status="complete"
            )
            report_url = f"/api/v1/reports/{report.report_id}/versions/1"
        archived = call(owner, "GET", report_url)
        assert archived["data_batch"]["assets"]["project"]["version"] == "ms-v1"
        assert archived["data_batch_checks"][0]["checked_at"] == checked["checked_at"]
        result = call(owner, "GET", report_url + "/data-batch/milestone/preview?project_code=rd1")
        assert result["rows"][0]["values"]["effective_due_date"] == due
        assert call(actors["outsider"], "GET", report_url, status=404)["code"] == "not_found"

    for name, target, when, verifiable, abnormal in (
        ("absent-project", "project-missing", OLD, 1, 1),
        ("no-target", None, OLD, 0, 0),
        ("wrong-point", "ms-v1", NEW, 0, 0),
    ):
        register(name, project_version=target, project_date=when)
        checked = check(bind(owner, name))
        assert checked["summary"]["verifiable"] == verifiable
        assert checked["summary"]["abnormal"] == abnormal
        assert checked["summary"]["unverifiable"] == 1 - verifiable
    with session_scope() as session:
        actor = session.get(Account, accounts["operator"])
        admin.create_field(session, actor, "rd1", "project_id", "项目标识", "restricted", "test")
    assert check(original)["summary"]["unverifiable"] == 1
    with pytest.raises(DBAPIError), session_scope() as session:
        session.execute(
            text(
                "DELETE FROM asset_template_version WHERE asset_code='project' AND version='ms-v1'"
            )
        )
    with pytest.raises(DBAPIError, match="Published data batch"), session_scope() as session:
        session.execute(text("INSERT INTO data_batch_project VALUES ('original', 'prod1')"))


def test_coverage_binds_exact_detail_and_report_rechecks_field_grant(data_workspace):
    from app.modules.assets.delivery_models import DeliveryPublication
    from app.modules.assets.delivery_store import publish_delivery_batch

    actors, accounts = data_workspace
    owner = actors["owner"]
    with session_scope() as session:
        for batch_id, completed in (
            ("coverage-ok", "2026-11-19"),
            ("same-date-wrong-record", "2026-11-20"),
        ):
            publish_delivery_batch(
                session,
                DeliveryPublication.model_validate(
                    {
                        "batch_id": batch_id,
                        "asset_version": batch_id,
                        "snapshot_date": OLD,
                        "records_by_project": {
                            "rd1": [
                                {
                                    "milestone_no": "M01",
                                    "status": "已完成",
                                    "first_commitment_date": "2026-11-20",
                                    "actual_completion_date": completed,
                                }
                            ]
                        },
                        "scope": {
                            "rd1": {
                                "coverage": [
                                    {
                                        "period": {"start": "2026-11-01", "end": OLD},
                                        "status": "verified",
                                        "source_as_of": OLD,
                                        "source_ref": "覆盖声明 11",
                                        "verified_by": "发布维护者",
                                    }
                                ]
                            }
                        },
                    }
                ),
            )
    with pytest.raises(IdentityError, match="明细不一致"):
        register("wrong-coverage", delivery_batch_id="same-date-wrong-record")
    with pytest.raises(IdentityError, match="明细不一致"):
        register("wrong-effective-date", milestone_version="ms-v2", delivery_batch_id="coverage-ok")
    register("with-evidence", delivery_batch_id="coverage-ok")
    register("without-evidence")
    covered, unknown = bind(owner, "with-evidence"), bind(owner, "without-evidence")
    period = {"period": {"kind": "month", "year": 2026, "month": 11}}
    suffix = "versions/1/data-batch/milestone/stats/on_time_delivery"
    result = call(owner, "POST", card_url(covered, suffix), period)
    assert result["projects"]["rd1"]["coverage_state"] == "verified"
    assert result["projects"]["rd1"]["coverage_evidence"][0]["source_ref"] == "覆盖声明 11"
    result = call(owner, "POST", card_url(unknown, suffix), period)
    assert result["projects"]["rd1"]["coverage_state"] == "unverified"
    assert result["projects"]["rd1"]["full_period"] is None
    with session_scope() as session:
        report = publish_report(
            session,
            accounts["owner"],
            UUID(covered["id"]),
            {"date": "2026-11-19"},
            [],
            diagnosis_status="complete",
            data_batch_fields={"milestone": ["actual_completion_date"]},
        )
        path = f"/api/v1/reports/{report.report_id}/versions/1"
    assert call(owner, "GET", path)["sections"]["date"] == "2026-11-19"
    with session_scope() as session:
        operator = session.get(Account, accounts["operator"])
        admin.create_field(
            session, operator, "rd1", "actual_completion_date", "实际完成日", "restricted", "test"
        )
    assert call(owner, "GET", path, status=404)["code"] == "not_found"
