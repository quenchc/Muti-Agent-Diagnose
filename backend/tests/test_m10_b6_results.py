from uuid import uuid4

import pytest
from test_m10_b4_scheduler import grant, score, setup_queue, submit  # noqa: F401
from test_resources import workbench  # noqa: F401

from app.database import session_scope
from app.modules.evaluation import scheduler
from app.modules.evaluation.models import Batch
from app.modules.operations import evaluation_retention

URL = "/api/v1/evaluation/batches"


def test_pairs():
    from app.modules.evaluation.results import paired

    def cases(keys, new):
        return [
            dict(
                key=str(i),
                version="1",
                group="qa",
                metrics={
                    "F1": {"status": "scoring_failed", "value": None}
                    if new and i == 1
                    else {"status": "ok", "value": 0.5 if new else 1},
                    "C2": {"status": "ok", "value": 1},
                    "E1": {"status": "not_applicable", "value": None},
                },
            )
            for i in keys
        ]

    result = paired(cases(range(5), False), cases(range(1, 9), True), {"qa": {"F1": 0.8}})
    assert len(result["old_only"]) == 1 and len(result["new_only"]) == 4
    metrics = result["groups"]["qa"]
    assert metrics["F1"]["pairs"] == 3 and metrics["C2"]["pairs"] == 4
    assert metrics["F1"]["delta"] == -0.5 and metrics["F1"]["new"]["pass_rate"] == 0
    assert metrics["E1"]["delta"] is None and metrics["E1"]["reason"]
    assert result["common"][0]["delta"]["F1"] is None


def test_shares_and_purge(setup_queue):  # noqa: F811
    clients, accounts, plans = setup_queue
    owner, member = plans
    grant(member, False)
    a, b = [submit(owner, plans[owner])["id"] for _ in range(2)]
    for _ in range(4):
        assert scheduler.run_next(score)
    client = clients["member"]
    link = f"{URL}/{a}"
    compare = f"{link}/compare/{b}"

    def share(batch, level, user="member"):
        return clients["owner"].post(
            f"{URL}/{batch}/share",
            json={"username": user, "level": level},
            headers={"X-CXO-Account": str(owner)},
        )

    assert client.get(link).status_code == 404
    assert share(a, "detail", "outsider").status_code == 404
    assert share(a, "detail").status_code == 200
    assert client.get(link).json()["cases"]
    assert client.get(compare).status_code == 404
    assert share(b, "detail").status_code == 200
    before = client.get(compare).json()
    assert len(before["common"]) == 2
    case = link + "/cases/" + client.get(link).json()["cases"][0]["id"]
    assert client.get(case).json()["payload"]["run"]
    with session_scope() as session:
        token = evaluation_retention.preview(session, accounts["operator"], [a])
        evaluation_retention.purge(session, accounts["operator"], token["preview_id"], "清理测试")
    assert client.get(compare).json() == before
    with session_scope() as s:
        stored = s.get(Batch, a).group_summary["groups"]
    assert client.get(link).json()["groups"] == stored
    assert (
        clients["operator"].get(f"/api/v1/admin/retention/evaluations/{a}/cases").status_code == 404
    )
    assert client.get(case).json()["purged"] and client.get(case).json()["payload"] is None
    with session_scope() as session:
        batch = session.get(Batch, b)
        batch.versions = {**batch.versions, "scorer": {"changed": True}}
    assert client.get(compare).status_code == 422
    assert share(a, "revoke").status_code == 200
    assert client.get(case).status_code == 404
    with session_scope() as session:
        session.get(Batch, b).kind = "independent"
    link = f"{URL}/{b}"
    case = link + "/cases/" + client.get(link).json()["cases"][0]["id"]
    assert share(b, "summary").status_code == 200
    assert set(client.get(link).json()) == {"system_version", "groups", "review", "conclusion"}
    assert client.get(case).status_code == 404
    assert clients["reviewer"].get(link).status_code == 404
    from app.modules.identity import admin

    with session_scope() as s:
        admin.set_grant(s, None, member, "project", "rd1", False, None, "撤销读取权")
    assert client.get(link).status_code == 404
    assert all(row["id"] != str(b) for row in client.get(URL).json()["batches"])


def test_subset(setup_queue):  # noqa: F811
    clients, accounts, plans = setup_queue
    owner = accounts["owner"]
    request = uuid4()
    with session_scope() as s:
        p = scheduler.preview(s, owner, plans[owner], request, case_keys=["r"])
    with session_scope() as s:
        batch = scheduler.submit(s, owner, plans[owner], request, p["preview_id"], case_keys=["r"])
    assert scheduler.run_next(score)
    data = clients["owner"].get(URL + "/" + str(batch["id"])).json()
    assert data["label"] == "开发集子集" and [c["key"] for c in data["cases"]] == ["r"]
    assert data["cases"][0]["version"] == "a" * 64


def prepare_set(actor, split, count):
    from decimal import Decimal

    from app.modules.evaluation.benchmark_index import register_release, watch_for
    from app.modules.evaluation.corpus import create_corpus

    with session_scope() as session:
        corpus = create_corpus(session, actor)
        release = uuid4()
        items = [
            {"key": str(i), "group": "qa" if i < 60 else "diagnosis", "source": str(uuid4())}
            for i in range(count)
        ]
        watches = [
            watch_for(session, corpus, release, i["key"], ["rd1"], [], False, regions={})
            for i in items
        ]
        register_release(session, actor, release, corpus.id, split, "c" * 64, watches)
        return scheduler.prepare(session, actor, release, "v2", items, spending_limit=Decimal("2"))


def test_five_frozen_and_full_acceptance(setup_queue):  # noqa: F811
    clients, accounts, _ = setup_queue
    actor = accounts["owner"]
    plan = prepare_set(actor, "development", 8)
    client = clients["owner"]
    headers = {"X-CXO-Account": str(actor)}
    keys = ["0", "1", "2", "3", "7"]
    body = {"plan_id": str(plan), "request_id": str(uuid4()), "case_keys": keys}
    body["preview_id"] = client.post(URL + "/preview", json=body, headers=headers).json()[
        "preview_id"
    ]
    other = {**body, "case_keys": ["0", "1", "2", "3", "4"]}
    assert client.post(URL, json=other, headers=headers).status_code == 404
    batch = client.post(URL, json=body, headers=headers).json()
    assert client.post(URL, json=other, headers=headers).status_code == 422
    for _ in range(5):
        assert scheduler.run_next(score)
    result = client.get(URL + "/" + batch["id"]).json()
    assert [row["key"] for row in result["cases"]] == keys
    assert result["groups"]["qa"]["samples"] == 5 and result["conclusion"] is None
    assert len(client.get(URL + "/" + str(submit(actor, plan)["id"])).json()["cases"]) == 8
    official = prepare_set(actor, "acceptance", 90)
    assert (
        client.post(
            URL + "/preview",
            json={"plan_id": str(official), "request_id": str(uuid4()), "case_keys": keys},
            headers=headers,
        ).status_code
        == 422
    )
    from uuid import UUID

    from app.modules.evaluation.models import Gate
    from app.modules.evaluation.reviewer import version_manifest

    with session_scope() as session:
        session.add(
            Gate(
                actor_id=actor,
                batch_id=UUID(batch["id"]),
                config={
                    "scorer": version_manifest(),
                    "rules": {
                        g: {"F1": {"mean": 1, "rate": 1, "case": 1}} for g in ("qa", "diagnosis")
                    },
                    "diagnostic": {},
                },
            )
        )
    data = client.get(URL + "/" + str(submit(actor, official)["id"])).json()
    assert [data["groups"][g]["samples"] for g in ("qa", "diagnosis")] == [60, 30]


@pytest.mark.parametrize("conclusion", ["通过", "未通过", "无法判定"])
def test_closed_record(setup_queue, conclusion):  # noqa: F811
    from sqlalchemy import select

    from app.modules.evaluation.models import BatchCase, CaseDetail

    clients, accounts, plans = setup_queue
    owner = accounts["owner"]
    batch_id = submit(owner, plans[owner])["id"]
    for _ in range(2):
        scheduler.run_next(score)
    review = (
        {"recalculated": 0.9, "basis": "复核证据"}
        if conclusion != "无法判定"
        else {"gap": "缺少证据"}
    )
    with session_scope() as s:
        batch = s.get(Batch, batch_id)
        batch.kind = "independent"
        batch.group_summary = {
            "conclusion": conclusion,
            "review": {"completed": 2, "total": 2, "private": review},
        }
        case_id = s.scalar(select(BatchCase.id).where(BatchCase.batch_id == batch_id))
        detail = s.get(CaseDetail, case_id)
        detail.payload = {**detail.payload, "review": review}
    link = f"{URL}/{batch_id}"
    owner_client = clients["owner"]
    for level in ["detail", "summary"]:
        assert (
            owner_client.post(
                link + "/share",
                json={"username": "reviewer", "level": level},
                headers={"X-CXO-Account": str(owner)},
            ).status_code
            == 200
        )
        response = clients["reviewer"].get(link).json()
        assert response["conclusion"] == conclusion and "private" not in response["review"]
        case = clients["reviewer"].get(f"{link}/cases/{case_id}")
        if level == "detail":
            assert case.json()["payload"]["review"] == review
        else:
            assert case.status_code == 404 and "cases" not in response


def test_recall_drop_despite_group_gain():
    from app.modules.evaluation.results import paired

    def rows(values):
        return [
            dict(
                group="diagnosis",
                key=str(i),
                version="v1",
                metrics={"E1": {"status": "ok", "value": v}},
            )
            for i, v in enumerate(values)
        ]

    result = paired(rows([1, 0]), rows([0.5, 1]), {})
    assert result["groups"]["diagnosis"]["E1"]["delta"] == 0.25
    assert result["common"][0]["delta"]["E1"] == -0.5
