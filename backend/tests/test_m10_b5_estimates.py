from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_m10_b4_scheduler import setup_queue  # noqa: F401
from test_resources import workbench  # noqa: F401

from app.database import session_scope
from app.modules.evaluation import estimates, scheduler
from app.modules.evaluation.models import Batch, BatchCase, Plan
from app.modules.evaluation.reviewer import version_manifest
from app.modules.models.ledger import CallScope, PostgresLedger, Usage

PRICE = {"peak_cached": "1", "peak_uncached": "2", "peak_output": "8"}


def samples(group, costs):
    return [(group, str(index), Decimal(str(cost))) for index, cost in enumerate(costs)]


def test_mixed_ranges_distinct_cases_and_runs():
    qa = samples("qa", [0.1, 0.1, 0.2, 0.1, 0.2])
    reports = samples("diagnosis", [1, 2, 2, 1, 1])
    counts = {"qa": 60, "diagnosis": 10}
    result = estimates.summarize(counts, qa + reports, PRICE)
    assert (result["low"], result["high"]) == ("16", "32")
    assert estimates.summarize({"qa": 60}, qa, PRICE)["high"] == "12"
    missing = estimates.summarize(counts, qa + reports[:4] + reports[:1], PRICE)
    assert missing["high"] is None
    assert missing["groups"]["diagnosis"]["missing"] == 1
    assert missing["groups"]["diagnosis"]["runs"] == 5
    reports = samples("diagnosis", [1, 2, 3, 4, 9])
    reports.append(("diagnosis", "4", Decimal(3)))
    first = estimates.summarize({"diagnosis": 10}, reports, PRICE)
    assert (first["low"], first["high"]) == ("10", "90")
    reports.append(("diagnosis", "4", Decimal(11)))
    assert estimates.summarize({"diagnosis": 10}, reports, PRICE)["high"] == "110"
    same = estimates.summarize({"diagnosis": 10}, samples("diagnosis", [2] * 5), PRICE)
    assert same["low"] == same["high"] == "20"
    assert estimates.summarize(counts, qa + reports, None)["high"] is None


def history(actor, plan_id, group, key, amounts):
    with session_scope() as session:
        plan = session.get(Plan, plan_id)
        ordinal = next(i for i, row in enumerate(plan.items) if row["group"] == group)
        batch = Batch(
            actor_id=actor,
            plan_id=plan_id,
            request_id=uuid4(),
            ticket=scheduler._ticket(session),
            kind="development",
            state="ended",
            ended_at=session.scalar(text("SELECT now()")),
            versions={"system": "test", "scorer": version_manifest()},
        )
        session.add(batch)
        session.flush()
        row = BatchCase(
            batch_id=batch.id,
            ordinal=ordinal,
            case_key=key,
            case_version="v1",
            finished_at=batch.ended_at,
            metric_results={"F1": {"status": "ok", "value": 1}},
        )
        session.add(row)
        session.flush()
        call = uuid4()
        for attempt, cost in enumerate(amounts, 1):
            session.execute(
                text("""
                INSERT INTO model_call_ledger(call_id,attempt,scope,task_or_batch_id,price_id,
                  dispatch_intended_at,month,reserved,actual,status,settlement_evidence,usage,evaluation_case_id)
                SELECT :call,:attempt,'evaluation',:batch,id,now(),date_trunc('month',now())::date,
                  1,0.01,'settled','confirmed',
                  jsonb_build_object('input_tokens',CAST(:tokens AS int),
                  'cached_tokens',0,'output_tokens',0),:case FROM model_price LIMIT 1
            """),
                dict(
                    call=call,
                    attempt=attempt,
                    batch=str(batch.id),
                    tokens=int(cost * 500000),
                    case=row.id,
                ),
            )
        return batch.id


@pytest.mark.parametrize("change", ["rise", "loss"])
def test_review_before_acceptance_and_frozen_estimate(setup_queue, change):  # noqa: F811
    clients, accounts, plans = setup_queue
    actor = accounts["owner"]
    plan = plans[actor]
    for group in ("qa", "diagnosis"):
        for index in range(5):
            last = history(actor, plan, group, f"{group}-{index}", [index + 1])
    history(accounts["member"], plans[accounts["member"]], "qa", "hidden", [30])
    client = clients["owner"]
    headers = {"X-CXO-Account": str(actor)}
    url = "/api/v1/evaluation/batches"
    body = {"plan_id": str(plan), "request_id": str(uuid4())}
    preview = client.post(url + "/preview", json=body, headers=headers).json()
    assert preview["estimate"]["high"] == "10"
    assert preview["estimate"]["groups"]["qa"]["cases"] == 5
    if change == "rise":
        history(actor, plan, "diagnosis", "diagnosis-4", [8, 3])
    else:
        with session_scope() as session:
            batch = session.get(Batch, last)
            batch.versions = batch.versions | {"scorer": {}}
    body["preview_id"] = preview["preview_id"]
    response = client.post(url, json=body, headers=headers)
    assert response.status_code == 200, response.text
    update = response.json()
    assert update["review_required"]
    assert update["estimate"]["high"] == ("16" if change == "rise" else None)
    if change == "loss":
        assert update["estimate"]["groups"]["diagnosis"]["missing"] == 1
        single = {"plan_id": str(plan), "request_id": str(uuid4()), "group": "qa"}
        only = client.post(url + "/preview", json=single, headers=headers).json()
        assert only["estimate"]["high"] == "5"
        assert set(only["estimate"]["groups"]) == {"qa"}
        assert (
            client.post(
                url,
                json={**single, "group": None, "preview_id": only["preview_id"]},
                headers=headers,
            ).status_code
            == 404
        )
    with session_scope() as session:
        assert (
            session.scalar(text("SELECT count(*) FROM evaluation_batch WHERE state!='ended'")) == 0
        )
        assert (
            session.scalar(text("SELECT count(*) FROM model_call_ledger WHERE actual IS NULL")) == 0
        )
    body["preview_id"] = update["preview_id"]
    if change == "rise":
        with session_scope() as session:
            session.execute(text("UPDATE model_price SET peak_uncached=4"))
        update = client.post(url, json=body, headers=headers).json()
        assert update["estimate"]["high"] == "32"
        body["preview_id"] = update["preview_id"]
    accepted = client.post(url, json=body, headers=headers).json()
    assert accepted["state"] == "running"
    assert client.post(url, json=body, headers=headers).json()["id"] == accepted["id"]
    with session_scope() as session:
        session.execute(text("UPDATE model_price SET peak_uncached=6"))
    detail = url + "/" + accepted["id"]
    assert client.get(detail).json()["estimate"] == update["estimate"]
    assert clients["member"].get(detail).status_code == 404
    if change == "loss":
        selected = client.post(
            url, json={**single, "preview_id": only["preview_id"]}, headers=headers
        ).json()
        assert selected["review_required"] and selected["estimate"]["high"] == "15"
        selected = client.post(
            url, json={**single, "preview_id": selected["preview_id"]}, headers=headers
        ).json()
        rows = client.get(url + "/" + selected["id"]).json()["cases"]
        assert [case["key"] for case in rows] == ["q"]


def test_reprice_verified_runs_and_keep_original_range(setup_queue):  # noqa: F811
    clients, accounts, plans = setup_queue
    actor = accounts["owner"]
    with session_scope() as session:
        base = session.get(Plan, plans[actor])
        plan = Plan(
            actor_id=actor,
            release_id=base.release_id,
            system_version="fixture",
            projects=base.projects,
            spending_limit=Decimal(150),
            items=[
                {"key": f"r{i}", "group": "diagnosis", "source": str(uuid4())} for i in range(10)
            ],
        )
        session.add(plan)
        session.flush()
        plan_id = plan.id
    for index, cost in enumerate([1, 2, 3, 4, 9]):
        history(actor, plan_id, "diagnosis", f"r{index}", [cost])
    extra = history(actor, plan_id, "diagnosis", "r5", [8, 3])
    with session_scope() as session:
        session.execute(
            text(
                "UPDATE model_call_ledger SET usage=NULL "
                "WHERE task_or_batch_id=:batch AND attempt=2"
            ),
            {"batch": str(extra)},
        )
    client = clients["owner"]
    url = "/api/v1/evaluation/batches"
    headers = {"X-CXO-Account": str(actor)}
    body = {"plan_id": str(plan_id), "request_id": str(uuid4())}
    shown = client.post(url + "/preview", json=body, headers=headers).json()
    estimate = shown["estimate"]
    assert (estimate["low"], estimate["high"]) == ("10", "90")
    assert estimate["groups"]["diagnosis"]["runs"] == 5
    assert "monthly_available" not in estimate
    body["preview_id"] = shown["preview_id"]
    result = client.post(url, json=body, headers=headers).json()
    batch_id = result["id"]
    with session_scope() as session:
        case_id = session.scalar(
            text("SELECT id FROM evaluation_batch_case WHERE batch_id=:id LIMIT 1"),
            {"id": batch_id},
        )
    ledger = PostgresLedger(
        evaluation_limit=Decimal(150),
        evaluation_ticket=result["ticket"],
        evaluation_case_id=case_id,
    )
    scope = CallScope(uuid4(), batch_id, "evaluation")
    ledger.dispatch(scope, 1, 48000000, 10)
    ledger.record(
        scope,
        1,
        usage=Usage(48000000, 0, 0),
        response_id="actual-96",
        error_kind=None,
        retryable=False,
    )
    with session_scope() as session:
        session.execute(text("UPDATE model_price SET peak_uncached=4"))
    detail = client.get(url + "/" + batch_id).json()
    assert detail["charges"] == {"actual": "96", "reserved": "0", "pending": "0"}
    assert detail["estimate"] == estimate
    history(actor, plan_id, "diagnosis", "r6", [20])
    assert client.get(url + "/" + batch_id).json()["estimate"] == estimate


def test_price_gap_and_cached_input(setup_queue):  # noqa: F811
    _, accounts, plans = setup_queue
    actor = accounts["owner"]
    plan = plans[actor]
    for index in range(5):
        history(actor, plan, "qa", f"q{index}", [1])
    with session_scope() as session:
        session.execute(
            text("""
            UPDATE model_call_ledger SET usage='{"input_tokens": 1000000,
            "cached_tokens": 500000,"output_tokens": 100000}'::jsonb
        """)
        )
        preview = scheduler.preview(session, actor, plan, uuid4())["estimate"]
        assert preview["groups"]["qa"]["low"] == "1.82"
        assert preview["high"] is None
        session.execute(text("UPDATE model_price SET effective_until=now()"))
        missing = scheduler.preview(session, actor, plan, uuid4())["estimate"]
        assert missing["price"] is None
        assert missing["groups"]["qa"]["cases"] == 5
        assert missing["groups"]["qa"]["high"] is None
