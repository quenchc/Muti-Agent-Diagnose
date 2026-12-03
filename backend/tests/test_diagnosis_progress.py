import asyncio
import json
import socket
from contextlib import contextmanager
from threading import Thread
from time import monotonic, sleep
from uuid import UUID

import httpx2
import pytest
import uvicorn
from sqlalchemy import text
from test_diagnosis_intake import create, edit
from test_resources import API, upload, workbench  # noqa: F401

from app.database import session_scope
from app.main import app


@pytest.fixture
def submitted(workbench):  # noqa: F811
    actors, ids, _ = workbench
    owner = actors["owner"]
    url, draft = create(owner, text="诊断 rd1 里程碑能否复用")
    assert owner.post(url + "/confirm", json={"revision": draft["revision"]}).status_code == 422
    draft = edit(
        owner,
        url,
        draft,
        audience_context="交付团队核对范围",
        items=[{"text": "核对里程碑", "priority": "required"}],
    )
    response = owner.post(url + "/confirm", json={"revision": draft["revision"]})
    assert response.status_code == 201, response.text
    task = response.json()["task"]
    assert owner.post(url + "/confirm", json={"revision": draft["revision"]}).json()["task"] == task
    return actors, ids, task


@pytest.fixture
def server():
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 5
            while not server.started and monotonic() < deadline:
                sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(8)
            assert not thread.is_alive()


def frames(response):
    current = {}
    for line in response.iter_lines():
        if not line:
            if current:
                yield current
            current = {}
        elif line.startswith("event: "):
            current["event"] = line.removeprefix("event: ")
        elif line.startswith("id: "):
            current["id"] = int(line.removeprefix("id: "))
        elif line.startswith("data: "):
            current["data"] = json.loads(line.removeprefix("data: "))


@contextmanager
def stream(server, actor, task, *, after=None):
    headers = {"Cookie": f"cxo_session={actor.cookies.get('cxo_session')}"}
    if after is not None:
        headers["Last-Event-ID"] = str(after)
    path = f"{server}{API}/diagnoses/{task['id']}/events"
    with (
        httpx2.Client(trust_env=False, timeout=6) as client,
        client.stream(
            "GET",
            path,
            headers=headers,
        ) as response,
    ):
        yield response, frames(response)


def test_event_stream_replays_history_and_catches_updates_during_replay(submitted, server):
    from app.modules.diagnosis import progress, service

    actors, _, task = submitted
    owner = actors["owner"]
    with stream(server, owner, task) as (response, received):
        assert response.status_code == 200
        snapshot = next(received)
        assert snapshot["event"] == "snapshot" and snapshot["data"]["state"] == "queued"
        assert next(received)["id"] == 1
    with session_scope() as session:
        progress.record(session, task["id"], progress.Expert(expert="assets", status="completed"))
        service.request_clarification(session, task["id"], "请确认范围")
    with stream(server, owner, task, after=1) as (response, received):
        snapshot = next(received)
        assert snapshot["data"]["state"] == "awaiting_clarification"
        assert snapshot["data"]["requirement_version_id"] == task["requirement_version_id"]
        assert next(received)["id"] == 2
        with session_scope() as session:
            progress.record(
                session, task["id"], progress.Expert(expert="solutions", status="running")
            )
        items = []
        while len(items) < 2:
            frame = next(received)
            if frame["event"] == "progress":
                items.append(frame)
        assert [frame["id"] for frame in items] == [3, 4]
    with session_scope() as session:
        assert session.scalar(text("SELECT count(*) FROM diagnosis_task")) == 1
        assert session.scalar(text("SELECT count(*) FROM model_call_ledger")) == 0


def test_sse_rechecks_access_online_and_on_reconnect(submitted, server):
    from app.modules.identity import admin

    actors, ids, task = submitted
    owner = actors["owner"]
    with stream(server, owner, task) as (_, received):
        assert next(received)["event"] == "snapshot"
        assert next(received)["id"] == 1
        with session_scope() as session:
            admin.set_grant(
                session, None, ids["owner"], "project", "rd1", False, "contribute", "test"
            )
        assert next(received)["event"] == "access_revoked"
    with stream(server, owner, task, after=1) as (response, _):
        assert response.status_code == 404


def test_replay_gap_keeps_current_state_and_rechecks_evidence(submitted, server):
    from app.modules.diagnosis import progress
    from app.modules.identity import admin
    from app.modules.identity.models import Account

    actors, ids, task = submitted
    owner = actors["owner"]
    version = upload(owner, "restricted-note.txt")
    with session_scope() as session:
        field = admin.create_field(
            session,
            session.get(Account, ids["operator"]),
            "rd1",
            "owner_ref",
            "负责人",
            "restricted",
            "test",
        )
        ref = str(field.id)
        admin.set_grant(session, None, ids["owner"], "field", ref, True, None, "test")
        progress.record(session, task["id"], progress.Status(state="running"))
        progress.record(
            session,
            task["id"],
            progress.Tool(
                expert="assets",
                tool="assets",
                status="ok",
                count=1,
                evidence=[
                    progress.DocumentRef(version_id=UUID(version["id"]), field_code="owner_ref")
                ],
            ),
        )
    with stream(server, owner, task, after=2) as (_, incoming):
        visible = next(incoming)["data"]["progress"]["tool"]["evidence"]
        assert visible[0]["title"] == "restricted-note.txt · V1"
        url = visible[0]["read_url"]
        assert owner.get(url).status_code == 200
        assert next(incoming)["id"] == 3
        with session_scope() as session:
            progress.record(
                session,
                task["id"],
                progress.Tool(
                    expert="assets",
                    tool="statistics",
                    status="ok",
                ),
            )
        saw_event = False
        saw_evidence = False
        for changed in incoming:
            saw_event = saw_event or changed.get("id") == 4
            saw_evidence = saw_evidence or (
                changed["event"] == "snapshot"
                and "3:0" in changed["data"]["visible_evidence_keys"]
                and changed["data"]["progress"]["tool"]["tool"] == "statistics"
            )
            if saw_event and saw_evidence:
                break
        else:
            pytest.fail("The older authorized reference was omitted")
        with session_scope() as session:
            admin.set_grant(session, None, ids["owner"], "field", ref, False, None, "test")
            session.execute(text("DELETE FROM diagnosis_event WHERE sequence <= 2"))
        assert owner.get(url).status_code == 404
        for fresh in incoming:
            if (
                fresh["event"] == "snapshot"
                and fresh["data"]["evidence_through"] >= 3
                and fresh["data"]["visible_evidence_keys"] == []
            ):
                break
        else:
            pytest.fail("SSE did not invalidate older evidence")
    with stream(server, owner, task) as (_, incoming):
        assert next(incoming)["data"]["state"] == "running"
        assert next(incoming) == {"id": 2, "event": "gap", "data": {"from": 1, "to": 2}}
        replay = next(incoming)
        assert replay["id"] == 3 and not replay["data"]["evidence"]
        assert next(incoming)["id"] == 4
        with session_scope() as session:
            progress.record(session, task["id"], progress.Lookup(round=1, status="running"))
        assert next(incoming)["data"]["state"] == "running"
        assert next(incoming)["id"] == 5


def test_replay_checks_access_after_initial_snapshot(submitted):
    from app.modules.diagnosis.streaming import _stream
    from app.modules.identity import admin

    actors, ids, task = submitted

    async def run():
        token = actors["owner"].cookies.get("cxo_session")
        feed = _stream(token, task["id"], 0)
        try:
            assert "event: snapshot" in await anext(feed)
            with session_scope() as session:
                admin.set_grant(
                    session, None, ids["owner"], "project", "rd1", False, "contribute", "test"
                )
            denied = await anext(feed)
            assert "event: access_revoked" in denied and "event: progress" not in denied
            with pytest.raises(StopAsyncIteration):
                await anext(feed)
        finally:
            await feed.aclose()

    asyncio.run(run())


def test_report_event_is_pinned_to_the_confirmed_requirement(submitted, server):
    from app.modules.resources.service import publish_report

    actors, ids, task = submitted
    with session_scope() as session:
        report = publish_report(
            session,
            ids["owner"],
            UUID(task["requirement_version_id"]),
            {"summary": "验收报告"},
            [],
            diagnosis_status="complete",
        )
        ref = {"report_id": str(report.report_id), "version_no": report.version_no}
    with stream(server, actors["owner"], task, after=1) as (_, incoming):
        snapshot = next(incoming)
        assert snapshot["data"]["progress"]["report"]["report"] == ref
        reported = next(incoming)
        assert reported["id"] == 2 and reported["data"]["report"] == ref


def test_worker_status_cannot_override_pending_clarification(submitted):
    from app.modules.diagnosis import progress, service
    from app.modules.identity.errors import IdentityError

    actors, _, task = submitted
    with session_scope() as session:
        clarification = service.request_clarification(session, task["id"], "请确认口径")
    with pytest.raises(IdentityError, match="任务状态已变化"), session_scope() as session:
        progress.record(session, task["id"], progress.Status(state="running"))
    path = f"{API}/diagnoses/{task['id']}"
    reply = actors["owner"].post(path + "/reply", json={"id": clarification, "text": "使用原口径"})
    assert reply.status_code == 200 and reply.json()["state"] == "queued"


def test_replay_continues_when_every_authorized_read_observes_new_progress(monkeypatch):
    from datetime import UTC, datetime

    from app.modules.diagnosis import streaming

    high = 0

    def busy_read(_token, _id, cursor, _history):
        nonlocal high
        high += 1
        return {"sequence": high}, (cursor + 1, datetime.now(UTC), {"kind": "submitted"}), []

    async def run():
        seen = []
        stream = streaming._stream("unused", "test", 0)
        try:
            for _ in range(6):
                frame = await anext(stream)
                if frame.startswith("id: "):
                    seen.append(int(frame.splitlines()[0].removeprefix("id: ")))
        finally:
            await stream.aclose()
        return seen

    monkeypatch.setattr(streaming, "_read", busy_read)
    assert asyncio.run(run()) == [1, 2, 3]
