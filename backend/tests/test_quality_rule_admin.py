from collections import defaultdict

import pytest
from sqlalchemy import text
from test_asset_preview_api import prepare_templates
from test_asset_templates import MILESTONE, milestone, write_csv
from test_resources import workbench  # noqa: F401

from app.database import session_scope
from app.modules.assets.quality_admin_models import FieldCatalog
from app.modules.assets.quality_rule_validation import register_field_catalog
from app.modules.assets.template_store import ImportManifest, import_templates
from app.modules.identity import admin
from app.modules.identity.models import Account

URL = "/api/v1/admin/quality-rules/milestone"


@pytest.fixture
def manager(workbench):  # noqa: F811
    actors, people, root = workbench
    prepare_templates(root)
    sample_rows = []
    for number in range(1, 11):
        row = list(milestone(f"M{number:02}", "已完成" if number <= 6 else "进行中"))
        if number >= 5:
            row[7] = None
        if number in (6, 7):
            row[6] = None
        if number in (2, 3):
            row[5] = None
        sample_rows.append(row)
    write_csv(root / "milestone.csv", MILESTONE, sample_rows)
    versions = defaultdict(dict)
    with session_scope() as session:
        admin.set_grant(
            session,
            None,
            people["operator"],
            "permission",
            "publish_quality_rules",
            True,
            None,
            "test",
        )
        for code in ("rd1", "prod1"):
            admin.set_grant(
                session, None, people["operator"], "project", code, True, "read", "test"
            )
        for n in range(1, 5):
            import_templates(
                session,
                ImportManifest(
                    version=f"data-v{n}",
                    project_codes=["rd1", "prod1"],
                    files={
                        "project": "project.csv",
                        "source_project_mapping": "mapping.csv",
                        "milestone": "milestone.csv",
                    },
                ),
                root,
            )
        for version, no, ref in session.execute(
            text(
                "SELECT version, data ->> 'milestone_no', row_ref "
                "FROM asset_template_row WHERE asset_code = 'milestone'"
            )
        ):
            versions[version][no] = str(ref)
    return actors, people, versions


def data(
    field="actual_completion_date", states=(), snapshots=("data-v1",), samples=(), description=""
):
    return {
        "config": {
            "kind": "required",
            "field": field,
            "condition_field": "status" if states else None,
            "condition_values": list(states),
        },
        "description": description,
        "snapshots": [{"version": version, "project_codes": ["rd1"]} for version in snapshots],
        "samples": list(samples),
    }


def sample(versions, no, expected, version="data-v1"):
    return {"version": version, "row_ref": versions[version][no], "expected": expected}


def request(client, method, url, content=None, *, status=200):
    result = client.request(method, url, json=content)
    assert result.status_code == status, result.text
    return result.json()


def save(client, url, revision, payload, *, status=200):
    value = request(
        client, "PUT", url + "/draft", {"revision": revision, "data": payload}, status=status
    )
    return value.get("revision")


def trial(client, url, revision):
    return request(client, "POST", url + "/trial", {"revision": revision})


def publish(client, url, revision, record, *, status=200):
    return request(
        client,
        "POST",
        url + "/publish",
        {"revision": revision, "trial_id": record["trial_id"]},
        status=status,
    )


def test_first_publication_evidence_and_description_only_trial_reuse(manager):
    actors, people, versions = manager
    client, url = actors["operator"], URL + "/completed-date"
    assert actors["owner"].get(url).status_code == 404
    normal = sample(versions, "M01", "normal")
    abnormal = sample(versions, "M05", "abnormal", "data-v2")
    outside = sample(versions, "M07", "not_applicable")
    payload = data(states=["已完成"], snapshots=["data-v1", "data-v2"], description="帮助错字")
    revision = 0
    for examples, missing in [
        ([normal], {"abnormal", "not_applicable"}),
        ([abnormal], {"normal", "not_applicable"}),
        ([normal, abnormal], {"not_applicable"}),
        ([{**outside, "expected": "normal"}, abnormal], {"normal", "not_applicable"}),
    ]:
        revision = save(client, url, revision, {**payload, "samples": examples})
        outcome = trial(client, url, revision)
        assert not outcome["approved"] and set(outcome["missing_samples"]) == missing
        publish(client, url, revision, outcome, status=409)
    full = {**payload, "samples": [normal, abnormal, outside]}
    revision = save(client, url, revision, full)
    outcome = trial(client, url, revision)
    assert outcome["approved"]
    for altered in [
        data(snapshots=["data-v1", "data-v2"], samples=full["samples"]),
        {**full, "samples": [{**normal, "expected": "abnormal"}, abnormal, outside]},
        {
            **full,
            "snapshots": [*full["snapshots"], {"version": "missing", "project_codes": ["rd1"]}],
        },
    ]:
        revision = save(client, url, revision, altered)
        publish(
            client, url, revision, outcome, status=422 if len(altered["snapshots"]) == 3 else 409
        )
    revision = save(client, url, revision, {**full, "description": "帮助文字"})
    info = request(client, "GET", url)
    assert info["trial"]["id"] == outcome["trial_id"]
    assert info["trial"]["description_diff"] == {"before": "帮助错字", "after": "帮助文字"}
    with session_scope() as session:
        actor = session.get(Account, people["operator"])
        project_field = admin.create_field(
            session, actor, "rd1", "project_id", "项目标识", "restricted", "test"
        )
        project_field_id = str(project_field.id)
    assert request(client, "GET", url)["trial"] is None
    publish(client, url, revision, outcome, status=409)
    with session_scope() as session:
        admin.set_grant(
            session, None, people["operator"], "field", project_field_id, True, None, "test"
        )
    released = publish(client, url, revision, outcome)
    assert released["version"] == 1 and released["trial_revision"] == outcome["revision"]
    with session_scope() as session:
        assert (
            session.scalar(
                text("SELECT count(*) FROM quality_rule_trial WHERE code = 'completed-date'")
            )
            == 5
        )
    # An unscoped example stops matching when a subsequent revision checks all statuses.
    later = save(
        client,
        url,
        released["revision"],
        data(snapshots=["data-v1", "data-v2"], samples=full["samples"]),
    )
    mismatch = trial(client, url, later)
    assert not mismatch["approved"] and mismatch["matches"][-1]["actual"] == "abnormal"
    publish(client, url, later, mismatch, status=409)


def test_history_comparison_historical_reads_and_explicit_field_moves(manager):
    actors, people, versions = manager
    client, url = actors["operator"], URL + "/delivery-date"
    rev = save(
        client,
        url,
        0,
        data(samples=[sample(versions, "M01", "normal"), sample(versions, "M05", "abnormal")]),
    )
    v1 = publish(client, url, rev, trial(client, url, rev))
    rev = save(client, url, v1["revision"], data(states=["已完成"]))
    outcome = trial(client, url, rev)
    previous, proposed = outcome["snapshots"][0]["current"], outcome["snapshots"][0]["proposed"]
    assert (previous["applicable"], previous["abnormal"], previous["rate_percent"]) == (10, 6, 60)
    assert (proposed["applicable"], proposed["abnormal"], proposed["rate_percent"]) == (
        6,
        2,
        33.3333,
    )
    assert len(outcome["differences"]) == 4 and all(
        row["after"] == "not_applicable" for row in outcome["differences"]
    )
    v2 = publish(client, url, rev, outcome)
    rev = save(
        client, url, v2["revision"], data(field="effective_due_date", states=["已完成", "进行中"])
    )
    v3 = publish(client, url, rev, trial(client, url, rev))
    rev = save(client, url, v3["revision"], data(field="first_commitment_date"))
    equal = trial(client, url, rev)
    assert (
        equal["snapshots"][0]["current"]["abnormal"]
        == equal["snapshots"][0]["proposed"]["abnormal"]
        == 2
    )
    assert len(equal["differences"]) == 4
    rev = request(client, "POST", url + "/copy", {"revision": rev, "historical_version": 2})[
        "revision"
    ]
    assert set(request(client, "GET", url)["differences"]) == {"field", "condition_values"}
    rev = save(client, url, rev, data(field="effective_due_date", states=["已完成"]))
    v4 = publish(client, url, rev, trial(client, url, rev))
    for number, count in [(2, 2), (3, 2), (4, 1)]:
        summary = request(
            actors["owner"],
            "POST",
            "/api/v1/assets/milestone/dq-results",
            {
                "rule_id": "delivery-date",
                "rule_version": number,
                "version": "data-v1",
                "project_codes": ["rd1"],
            },
        )
        assert summary["rule_version"] == f"v{number}" and summary["summary"]["abnormal"] == count
    with session_scope() as session:
        for version, projects, targets in [
            ("data-v2", ("rd1",), ["actual_completion_date"]),
            ("data-v3", ("rd1",), ["actual_completion_date", "first_commitment_date"]),
            ("data-v4", ("prod1",), ["actual_completion_date"]),
            ("data-v4", ("rd1",), []),
        ]:
            for project in projects:
                register_field_catalog(
                    session,
                    FieldCatalog(
                        asset="milestone",
                        version=version,
                        project_code=project,
                        retired=["effective_due_date"],
                        migrations=[
                            {
                                "old": "effective_due_date",
                                "source_version": "data-v1",
                                "targets": targets,
                                "source_ref": "正式目录记录 A-17",
                            }
                        ]
                        if targets
                        else [],
                    ),
                )
    rev = v4["revision"]
    for version in ("data-v3", "data-v4", "data-v2"):
        rev = save(
            client,
            url,
            rev,
            data(field="effective_due_date", states=["已完成"], snapshots=[version]),
        )
        view = request(client, "GET", url)
        replacement = view["replacements"][0]
        assert view["draft"]["revision"] == rev and view["validation"]
        assert replacement["suggested"] == (
            "actual_completion_date" if version == "data-v2" else None
        )
    assert replacement["evidence"][0]["source_ref"] == "正式目录记录 A-17"
    assert client.post(url + "/trial", json={"revision": rev}).status_code == 422
    assert (
        client.post(
            url + "/replace",
            json={"revision": rev, "old": "effective_due_date", "new": "first_commitment_date"},
        ).status_code
        == 422
    )
    with session_scope() as session:
        manager_account = session.get(Account, people["operator"])
        restricted = admin.create_field(
            session,
            manager_account,
            "rd1",
            "actual_completion_date",
            "实际完成日",
            "restricted",
            "test",
        )
        restricted_id = str(restricted.id)
    action = {
        "revision": rev,
        "old": "effective_due_date",
        "new": "actual_completion_date",
        "suggested": True,
    }
    assert client.post(url + "/replace", json=action).status_code == 422
    assert (
        client.post(
            url + "/replace", json={**action, "suggested": False, "reason": "授权缺失"}
        ).status_code
        == 422
    )
    with session_scope() as session:
        admin.set_grant(
            session, None, people["operator"], "field", restricted_id, True, None, "test"
        )
    rev = request(client, "POST", url + "/replace", action)["revision"]
    assert (
        request(client, "GET", url)["draft"]["data"]["config"]["field"] == "actual_completion_date"
    )
    v5 = publish(client, url, rev, trial(client, url, rev))
    assert v5["version"] == 5
    rev = save(client, url, v5["revision"], data(states=["已完成"], snapshots=["data-v3"]))
    rev = request(client, "POST", url + "/copy", {"revision": rev, "historical_version": 4})[
        "revision"
    ]
    assert request(client, "GET", url)["validation"]
    save(client, url, rev, data(field="first_commitment_date", snapshots=["data-v3"]), status=422)
    manual = {
        "revision": rev,
        "old": "effective_due_date",
        "new": "first_commitment_date",
        "reason": "按原始承诺回溯业务日期",
    }
    rev = request(client, "POST", url + "/replace", manual)["revision"]
    assert publish(client, url, rev, trial(client, url, rev))["version"] == 6
    archive = request(client, "GET", url + "/releases/6")
    assert archive["changes"][0]["reason"] == manual["reason"] and archive["trial"]["approved"]
