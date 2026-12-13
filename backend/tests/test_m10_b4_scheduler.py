from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_model_ledger import install_price
from test_resources import workbench  # noqa: F401

from app.database import session_scope
from app.modules.evaluation import scheduler
from app.modules.evaluation.benchmark_index import register_release, watch_for
from app.modules.evaluation.contracts import Result, RunSnapshot
from app.modules.evaluation.corpus import create_corpus
from app.modules.identity import admin
from app.modules.identity.errors import IdentityError
from app.modules.models.ledger import CallScope, PostgresLedger, Usage


def grant(actor, enabled):
    with session_scope() as session:
        admin.set_grant(
            session, None, actor, "permission", "start_evaluation", enabled, None, "评测测试"
        )


@pytest.fixture
def setup_queue(workbench, monkeypatch):  # noqa: F811
    monkeypatch.setattr(scheduler, "check_source", lambda *args: None)
    clients, accounts, _ = workbench
    install_price(PostgresLedger(), flat=True)
    plans = {}
    for name in ("owner", "member"):
        actor = accounts[name]
        grant(actor, True)
        with session_scope() as session:
            corpus = create_corpus(session, actor)
            release = uuid4()
            watches = [
                watch_for(session, corpus, release, key, ["rd1"], [], False) for key in ("q", "r")
            ]
            register_release(session, actor, release, corpus.id, "development", "a" * 64, watches)
            plans[actor] = scheduler.prepare(
                session,
                actor,
                release,
                name,
                [
                    {"key": "q", "group": "qa", "source": str(uuid4())},
                    {"key": "r", "group": "diagnosis", "source": str(uuid4())},
                ],
                spending_limit=Decimal("2"),
            )
    return clients, accounts, plans


def submit(actor, plan, request=None):
    request = request or uuid4()
    with session_scope() as session:
        preview = scheduler.preview(session, actor, plan, request)
    with session_scope() as session:
        return scheduler.submit(session, actor, plan, request, preview["preview_id"])


def resume(actor, batch, ticket):
    with session_scope() as session:
        return scheduler.resume(session, actor, batch, ticket)


def states():
    with session_scope() as session:
        return session.execute(text("SELECT id,state FROM evaluation_batch ORDER BY ticket")).all()


def score(job, guard):
    guard()
    return RunSnapshot(group=job.item["group"], state="answered", corpus_id=job.corpus_id), {
        "F1": Result(value=1)
    }


def test_capacity_and_serial_claim(setup_queue):
    _, accounts, plans = setup_queue
    owner, member = plans
    barrier = Barrier(2)

    def enter(actor):
        barrier.wait()
        try:
            return submit(actor, plans[actor])
        except IdentityError as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        original = list(pool.map(enter, plans))
        assert {x["state"] for x in original} == {"running", "queued"}
        submit(owner, plans[owner])
        last = list(pool.map(enter, plans))
        assert last.count("queue_full") == 1
        before = states()
        assert [row.state for row in before] == ["running", "queued", "queued", "queued"]
        active = Event()
        finish = Event()
        calls = []

        def delayed(job, guard):
            calls.append(job.item["key"])
            active.set()
            assert finish.wait(15)
            return score(job, guard)

        future = pool.submit(scheduler.run_next, delayed)
        assert active.wait(10)
        try:
            assert not scheduler.run_next(delayed)
        finally:
            finish.set()
        assert future.result() and calls == ["q"]
        assert scheduler.run_next(score)
        assert states()[1].state == "running"
        actor = list(plans)[last.index("queue_full")]
        assert submit(actor, plans[actor])["state"] == "queued"
        assert states()[-1].id != before[-1].id


def test_revocation_late_receipt_and_fifo(setup_queue):
    _, accounts, plans = setup_queue
    owner, member = plans
    request = uuid4()
    first = submit(owner, plans[owner], request)
    assert submit(owner, plans[owner], request) == first
    batch = first["id"]
    second = submit(member, plans[member])
    ledger = PostgresLedger()
    scope = CallScope(uuid4(), str(batch), "evaluation")

    def pending(job, guard):
        guard()
        ledger.dispatch(scope, 1, 100, 100)
        grant(owner, False)
        assert states()[1] == (second["id"], "running")
        with pytest.raises(scheduler.Interrupted):
            guard()
        grant(owner, True)
        third = submit(member, plans[member])
        for actor in (member, accounts["operator"]):
            with pytest.raises(IdentityError):
                resume(actor, batch, first["ticket"])
        restored = resume(owner, batch, first["ticket"])
        assert restored == resume(owner, batch, first["ticket"])
        assert [row.id for row in states()] == [second["id"], third["id"], batch]
        ledger.record(
            scope, 1, usage=Usage(10, 0, 10), response_id="late", error_kind=None, retryable=False
        )
        assert states()[-1].state == "queued"
        return score(job, lambda: None)

    assert scheduler.run_next(pending)
    seen = []

    def collect(job, guard):
        seen.append((job.batch_id, job.item["key"]))
        return score(job, guard)

    while scheduler.run_next(collect):
        pass
    assert [key for bid, key in seen if bid == batch] == ["r"]
    assert len(seen) == 5
    with session_scope() as session:
        assert session.execute(text("SELECT status FROM model_call_ledger")).all() == [("settled",)]
        assert session.scalar(text("SELECT count(*) FROM evaluation_case_detail")) == 6


def test_api_revoked_access_and_budget(setup_queue):
    clients, accounts, plans = setup_queue
    owner, member = plans
    url = "/api/v1/evaluation/batches"
    headers = {"X-CXO-Account": str(owner)}
    body = {"plan_id": str(plans[owner]), "request_id": str(uuid4())}
    body["preview_id"] = (
        clients["owner"].post(url + "/preview", json=body, headers=headers).json()["preview_id"]
    )
    grant(owner, False)
    assert clients["owner"].post(url, json=body, headers=headers).status_code == 404
    grant(owner, True)
    with pytest.raises(IdentityError):
        submit(member, plans[owner])
    with session_scope() as session:
        admin.set_grant(session, None, owner, "project", "rd1", False, None, "撤权")
    with pytest.raises(IdentityError):
        submit(owner, plans[owner])
    assert not states()
    with session_scope() as session:
        session.execute(
            text("INSERT INTO model_budget_month(month,amount) VALUES ('2020-01-01',0)")
        )
    paused = submit(member, plans[member])
    assert paused["state"] == "paused"
    with pytest.raises(IdentityError):
        resume(member, paused["id"], paused["ticket"])
    assert not scheduler.run_next(score)


def test_host_binding_and_api_worker(workbench, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime
    from hashlib import sha256

    from app.modules.evaluation import reviewer
    from app.modules.qa import service as qa
    from app.modules.qa.models import Attempt
    from tools import m10_b4
    from tools.m10_b2_contracts import Reference, Subject, json_bytes
    from tools.m10_b2_store import InputPacket, Manifest, ReferenceCase

    clients, accounts, root = workbench
    directory = root.parent / str(uuid4())
    directory.mkdir()
    actor = accounts["owner"]
    grant(actor, True)
    install_price(PostgresLedger(), flat=True)
    release = uuid4()
    prompt = "哪些项目允许查看汇总？"
    with session_scope() as session:
        corpus = create_corpus(session, actor)
        subject = Subject(id="q1", group="qa", prompt=prompt, projects=["rd1"])
        packet = InputPacket(release_id=release, corpus_id=corpus.id, cases=[subject])
        reference = ReferenceCase(
            case_id="q1",
            reference=Reference(behavior="insufficient_evidence"),
            spans={},
            source_hashes={},
            proposal_hash="a" * 64,
            review=None,
        )
        inputs = json_bytes(packet.model_dump(mode="json"))
        references = json_bytes([reference.model_dump(mode="json")])
        manifest = Manifest(
            release_id=release,
            corpus_id=corpus.id,
            split="development",
            frozen_at=datetime.now(UTC),
            subjects_sha256=sha256(inputs).hexdigest(),
            references_sha256=sha256(references).hexdigest(),
        )
        (directory / "subjects.json").write_bytes(inputs)
        (directory / "references.json").write_bytes(references)
        (directory / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")
        watch = watch_for(session, corpus, release, "q1", ["rd1"], [], False)
        register_release(
            session, actor, release, corpus.id, "development", manifest.manifest_hash, [watch]
        )
        conversation = qa.create_session(session, actor, ["rd1"], corpus_id=corpus.id)
        question_id = uuid4()
        qa.submit(session, conversation, question_id, prompt)
        attempt = Attempt(
            question_id=question_id,
            number=1,
            state="no_result",
            search={"query": prompt},
            evaluation_capture={"corpus_id": str(corpus.id), "dispatched": False},
        )
        session.add(attempt)
        session.flush()
        plan = m10_b4.bind(session, actor, directory, "v1", {"q1": str(attempt.id)}, Decimal("1"))
    url = "/api/v1/evaluation/batches"
    headers = {"X-CXO-Account": str(actor)}
    client = clients["owner"]
    assert client.get(url).json()["plans"][0]["id"] == str(plan)
    body = {"plan_id": str(plan), "request_id": str(uuid4())}
    body["preview_id"] = client.post(url + "/preview", json=body, headers=headers).json()[
        "preview_id"
    ]
    response = client.post(url, json=body, headers=headers)
    assert response.status_code == 200, response.text
    detail = url + "/" + response.json()["id"]
    assert clients["member"].get(detail).status_code == 404

    calls = []

    def reply(request):
        calls.append(request.method)
        grant(actor, False)
        return reviewer.httpx2.Response(
            200,
            json={
                "id": "receipt-1",
                "model": reviewer.MODEL_ID,
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": '{"quotes":[]}'}],
                    }
                ],
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 5,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            },
        )

    client_type = reviewer.httpx2.AsyncClient
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(
        reviewer.httpx2,
        "AsyncClient",
        lambda **kwargs: client_type(transport=reviewer.httpx2.MockTransport(reply), **kwargs),
    )
    assert scheduler.run_next(lambda job, guard: m10_b4.evaluate(job, guard, {release: directory}))
    assert client.get(url).json()["batches"][0]["state"] == "paused"
    assert client.get(detail).status_code == 404
    grant(actor, True)
    assert not scheduler.run_next(score)
    restored = client.post(
        detail + "/resume", json={"ticket": response.json()["ticket"]}, headers=headers
    )
    assert restored.status_code == 200, restored.text
    assert scheduler.run_next(lambda job, guard: m10_b4.evaluate(job, guard, {release: directory}))
    assert calls == ["POST"]
    with session_scope() as session:
        assert session.scalar(text("SELECT evaluation_case_id FROM model_call_ledger")) is not None
    result = client.get(detail).json()
    assert result["batch"]["state"] == "ended", result
    assert result["cases"][0]["metrics"]["B1"]["value"] == 0
    case_url = detail + "/cases/" + result["cases"][0]["id"]
    assert (
        client.post(
            detail + "/share", json={"username": "member", "level": "detail"}, headers=headers
        ).status_code
        == 200
    )
    stored = clients["member"].get(case_url).json()["payload"]
    assert stored["reference"]["reference"]["behavior"] == "insufficient_evidence"
    assert "proposal_hash" not in stored["reference"]
    assert "reason" not in result["cases"][0]["metrics"]["R2"]
    assert stored["reasons"]["R2"]
    assert result["cases"][0]["metrics"]["R2"]["status"] == "not_applicable"


def test_pending_reservation_counts_against_restored_batch_limit(setup_queue):
    _, _, plans = setup_queue
    actor = next(iter(plans))
    batch = submit(actor, plans[actor])
    ledger = PostgresLedger(evaluation_limit=Decimal("2"))
    scope = CallScope(uuid4(), str(batch["id"]), "evaluation")
    ledger.dispatch(scope, 1, 600000, 100000)
    grant(actor, False)
    grant(actor, True)
    with pytest.raises(IdentityError) as error:
        resume(actor, batch["id"], batch["ticket"])
    assert error.value.code == "task_budget_exceeded"
    assert not scheduler.run_next(score)
    with session_scope() as session:
        assert session.scalar(text("SELECT count(*) FROM model_call_ledger")) == 1


def test_revoke_during_reservation_rolls_back_and_preserves_pending_usage(setup_queue):
    from app.modules.models.ledger import DispatchBlocked

    _, _, plans = setup_queue
    actor, other = plans
    batch = submit(actor, plans[actor])
    submit(other, plans[other])
    with session_scope() as session:
        session.execute(text("UPDATE model_price SET off_peak_output=4"))
    ledger = PostgresLedger(evaluation_ticket=batch["ticket"])
    first = CallScope(uuid4(), str(batch["id"]), "evaluation")
    ledger.dispatch(first, 1, 10, 10)
    blocked = PostgresLedger(
        evaluation_ticket=batch["ticket"], dispatch_guard=lambda: grant(actor, False)
    )
    with pytest.raises(DispatchBlocked, match="evaluation_interrupted"):
        blocked.dispatch(CallScope(uuid4(), str(batch["id"]), "evaluation"), 1, 10, 10)
    ledger.record(
        first, 1, usage=Usage(10, 0, 10), response_id="late", error_kind=None, retryable=False
    )
    assert [row.state for row in states()] == ["paused", "running"]
    with session_scope() as session:
        assert session.execute(text("SELECT call_id,status FROM model_call_ledger")).all() == [
            (first.call_id, "awaiting_reconciliation")
        ]


def test_retry_stops_and_resume_rechecks_actual_ceiling(setup_queue):
    from app.modules.models.ledger import DispatchBlocked

    _, _, plans = setup_queue
    actor = next(iter(plans))
    batch = submit(actor, plans[actor])

    def blocked(job, guard):
        guard()
        raise DispatchBlocked("task_budget_exceeded", ceilings=(900000, 100000))

    assert scheduler.run_next(blocked)
    with pytest.raises(IdentityError) as error:
        resume(actor, batch["id"], batch["ticket"])
    assert error.value.code == "task_budget_exceeded"
    assert states()[0].state == "paused"
