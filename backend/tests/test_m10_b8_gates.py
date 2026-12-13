import pytest
from test_m10_b4_scheduler import score, setup_queue, submit  # noqa: F401
from test_m10_b6_results import prepare_set
from test_resources import workbench  # noqa: F401

from app.modules.evaluation import human, scheduler
from app.modules.identity.errors import IdentityError


def test_gate_failures():
    rule = {"case": 0.9, "mean": 0.8, "rate": 0.9}
    result = human.decision([1, 1, 1, 0.5], "E1", rule)
    assert result["score"] == 0.875 and result["numerator"] == 3 and result["valid"] == 4
    assert result["failures"] == ["rate"]
    assert human.decision([1, 0], "F2", {"max": 0})["failures"] == ["max"]


def test_controls():
    from app.modules.evaluation.gates import verdict

    versions = {"system": "v1", "commit": "a" * 40}
    assert verdict(versions, "质量验收通过") == "待核验关键控制"
    versions["controls"] = {
        "system": "v1",
        "commit": "b" * 40,
        "checks": {"permissions": True, "revocation": True, "approval": True},
    }
    assert verdict(versions, "质量验收通过") == "待核验关键控制"
    versions["controls"]["commit"] = versions["commit"]
    assert verdict(versions, "质量验收通过") == "质量验收通过"
    versions["controls"]["checks"]["approval"] = False
    assert verdict(versions, "质量验收通过") == "关键控制未通过"


def test_freeze_and_bind(setup_queue):  # noqa: F811
    clients, accounts, plans = setup_queue
    owner = accounts["owner"]
    official = prepare_set(owner, "acceptance", 90)
    with pytest.raises(IdentityError):
        submit(owner, official)
    batch = submit(owner, plans[owner])["id"]
    for _ in range(2):
        scheduler.run_next(score)
    root = f"/api/v1/evaluation/batches/{batch}"
    headers = {"X-CXO-Account": str(owner)}
    client = clients["owner"]

    def post(path, **body):
        return client.post(root + path, json=body, headers=headers)

    assert post("/review", action="start").status_code == 200
    assert client.get(root + "/calibration").status_code == 422
    for task in client.get(root + "/review").json()["tasks"]:
        assert (
            post(
                "/review",
                action="judge",
                case_id=task["id"],
                opinions={"F1": {"passed": True, "basis": "原文支持"}},
            ).status_code
            == 200
        )
    report = client.get(root + "/calibration").json()
    assert report["groups"]["qa"]["F1"]["agreement"] == 1
    assert clients["member"].get(root + "/calibration").status_code == 404
    body = dict(
        digest=report["digest"],
        confirmed=True,
        rules={
            "qa": {"F1": {"case": 1, "mean": 1, "rate": 1}},
            "diagnosis": {"F1": {"case": 1, "mean": 1, "rate": 1}},
        },
        reason="人工确认仅以忠实度作测试",
        diagnostic={
            g: [k for k in metrics if k != "F1"] for g, metrics in report["groups"].items()
        },
        minimum_agreement=0.9,
    )
    assert post("/freeze", **body).status_code == 422


def test_confirmed_version_and_repreview(setup_queue):  # noqa: F811
    from datetime import UTC, datetime
    from uuid import uuid4

    from sqlalchemy import select

    from app.database import session_scope
    from app.modules.evaluation import gates
    from app.modules.evaluation.models import Batch, BatchCase, CaseDetail, Gate

    clients, accounts, _ = setup_queue
    actor = accounts["owner"]
    plan = prepare_set(actor, "development", 65)
    batch_id = submit(actor, plan)["id"]
    with session_scope() as s:
        batch = s.get(Batch, batch_id)
        batch.state = "ended"
        batch.ended_at = datetime.now(UTC)
        selected = {}
        for row in s.scalars(select(BatchCase).where(BatchCase.batch_id == batch_id)):
            row.finished_at = batch.ended_at
            selected[str(row.id)] = "first"
            row.metric_results = {
                "R1": {"status": "ok", "value": 0.9},
                "F1": {"status": "ok", "value": 1},
            }
            s.add(
                CaseDetail(
                    case_result_id=row.id,
                    payload={
                        "review": {
                            "opinions": {
                                k: {"passed": True, "basis": "合成样例"} for k in row.metric_results
                            }
                        },
                        "cross_review": {
                            k: {"passed": True, "basis": "第二判定"} for k in row.metric_results
                        },
                    },
                )
            )
        batch.group_summary = {"workflow": {"selected": selected, "candidates": {}, "expanded": {}}}
    official = prepare_set(actor, "acceptance", 90)
    url = f"/api/v1/evaluation/batches/{batch_id}"
    client = clients["owner"]
    report = client.get(url + "/calibration").json()
    rule = {"mean": 0.8, "rate": 0.8, "case": 0.8}
    body = {
        "confirmed": True,
        "digest": report["digest"],
        "reason": "合成测试确认",
        "minimum_agreement": 0.9,
        "rules": {g: {k: dict(rule) for k in ("F1", "R1")} for g in gates.METRICS},
        "diagnostic": {
            g: [k for k in keys if k not in ("F1", "R1")] for g, keys in gates.METRICS.items()
        },
    }

    def freeze():
        return client.post(url + "/freeze", json=body, headers={"X-CXO-Account": str(actor)})

    body["confirmed"] = False
    assert freeze().status_code == 422
    body["confirmed"] = True
    a = freeze().json()
    assert freeze().status_code == 422
    refreshed = client.get(url + "/calibration").json()
    assert refreshed["current"]["rules"] == a["rules"]
    body["digest"] = refreshed["digest"]
    request = uuid4()
    with session_scope() as s:
        preview = scheduler.preview(s, actor, official, request)
    body["rules"]["diagnosis"]["R1"]["case"] = 1
    assert freeze().status_code == 422
    body["rules"]["diagnosis"]["R1"]["case"] = 0.9
    b = freeze().json()
    assert a["id"] != b["id"] and a["rules"]["qa"] == b["rules"]["qa"]
    assert a["rules"]["diagnosis"]["F1"] == b["rules"]["diagnosis"]["F1"]
    with session_scope() as s:
        update = scheduler.submit(s, actor, official, request, preview["preview_id"])
        assert update["review_required"] and update["estimate"]["gate_id"] == b["id"]
    with session_scope() as s:
        accepted = scheduler.submit(s, actor, official, request, update["preview_id"])
        assert s.get(Batch, accepted["id"]).versions["gates"] == b["rules"]
        assert len(s.scalars(select(Gate)).all()) == 2


def test_cross_and_control_reports(monkeypatch):
    import httpx2

    from tools.m10_b8 import Provider, cross_check, evidence

    provider = Provider(
        vendor="acme", model="second", endpoint="https://example.invalid/model", key_env="TEST_KEY"
    )
    monkeypatch.setenv("TEST_KEY", "fixture")

    def reply(request):
        return httpx2.Response(
            200, json={"choices": [{"message": {"content": '{"passed":true,"basis":"原文"}'}}]}
        )

    assert cross_check(provider, {"question": "范围"}, "R1", transport=httpx2.MockTransport(reply))[
        "passed"
    ]
    xml = (
        '<testsuite><properties><property name="commit" value="abc"/>'
        '<property name="system_version" value="v1"/></properties>'
        '<testcase name="permissions"/><testcase name="revocation"/>'
        '<testcase name="approval"><failure/></testcase></testsuite>'
    )
    assert not evidence(xml.encode())["checks"]["approval"]
    with pytest.raises(ValueError):
        evidence(xml.replace("failure", "skipped").encode())


def test_group_specific_failure():
    from types import SimpleNamespace

    from test_m10_b7_review import rows

    cases = rows("qa", 60) + rows("diagnosis", 4)
    for r in cases:
        r["metrics"]["E1"] = r["metrics"].pop("F1")
    cases[-1]["metrics"]["E1"]["value"] = 0.5
    rule = {"mean": 0.8, "case": 0.9, "rate": 0.9}
    batch = SimpleNamespace(
        versions={"gates": {g: {"E1": rule} for g in ("qa", "diagnosis")}},
        kind="independent",
        group_summary={},
    )
    details = {r["id"]: SimpleNamespace(payload={}) for r in cases}
    human.update(batch, cases, details, {"selected": {}, "expanded": {}})
    assert batch.group_summary["decisions"]["qa/E1"]["automatic"]["passed"]
    assert batch.group_summary["decisions"]["diagnosis/E1"]["automatic"]["failures"] == ["rate"]
    assert batch.group_summary["conclusion"] == "质量验收未通过"


def test_common_cut_and_override():
    from app.modules.evaluation.gates import compare

    rows = [
        {
            "key": "r1",
            "score": 0.7,
            "passed": False,
            "basis": "遗漏需求",
            "second": None,
            "tags": [],
        },
        {"key": "r2", "score": 0.9, "passed": True, "basis": "满足", "second": None, "tags": []},
    ]
    item = compare("R1", rows, 0.6)
    assert item["errors"] == rows[:1] and item["changed"] == 1
    assert item["proposal"]["case"] == 0.9


def test_observed_control_blocks_pass():
    from types import SimpleNamespace

    from test_m10_b7_review import rows

    cases = rows("qa", 1)
    key = cases[0]["id"]
    rule = {"mean": 0.8, "case": 0.9, "rate": 0.9}
    versions = {
        "system": "v2",
        "commit": "a" * 40,
        "gate_id": "test",
        "gates": {"qa": {"F1": rule}},
    }
    control = {
        "system": "v2",
        "commit": "a" * 40,
        "checks": {"permissions": True, "revocation": True, "approval": True},
    }
    batch = SimpleNamespace(
        versions=versions, kind="independent", group_summary={"controls": control}
    )
    details = {
        key: SimpleNamespace(
            payload={"review": {"opinions": {"F1": {"dispute": False, "control": "approval"}}}}
        )
    }
    flow = {"selected": {key: "random"}, "expanded": {}}
    human.update(batch, cases, details, flow)
    assert batch.group_summary["quality"] == "质量验收通过"
    assert batch.group_summary["conclusion"] == "待确定性测试复现"
    control["checks"]["approval"] = False
    human.update(batch, cases, details, flow)
    assert batch.group_summary["conclusion"] == "关键控制未通过"
