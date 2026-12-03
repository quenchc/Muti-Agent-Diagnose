import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from test_deepseek import completed, message
from test_knowledge import ADMIN, knowledge_workbench, resource_workbench, upload  # noqa: F401
from test_knowledge_retrieval import _published, _stub_models
from test_model_ledger import install_price
from test_resources import API

from app.main import app
from app.modules.operations.schema import SchemaStatus

SESSIONS = f"{API}/qa/sessions"
QUESTION = "里程碑字段由谁维护？"


def test_qa_sessions_require_sign_in(monkeypatch):
    monkeypatch.setattr("app.main.schema_status", lambda: SchemaStatus("ready", "test", "test"))
    with TestClient(app) as client:
        assert client.get(SESSIONS).status_code == 401
        assert (
            client.post(
                f"{SESSIONS}/{uuid4()}/questions", json={"id": str(uuid4()), "query": "x\x00y"}
            ).status_code
            == 422
        )


def test_qa_concurrent_submit_and_retry_dispatch_only_the_claimed_attempt(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next
    from app.modules.models.deepseek import GatewayError

    _stub_models(monkeypatch)
    actors, _, _ = knowledge_workbench
    _published(actors["operator"], "owners.md", "第一条 里程碑字段由研发组维护。", process_next)
    run_pending()
    reader = actors["member"]
    url = create(reader)
    question = {"id": str(uuid4()), "query": QUESTION}
    entered, release = Event(), Event()
    dispatched = []

    def generate(scope, payload, authorize):
        authorize()
        dispatched.append(scope.call_id)
        entered.set()
        assert release.wait(15)
        if len(dispatched) == 1:
            raise GatewayError("timeout")
        return {"answer": "研发组。[1]", "citations": [1]}

    monkeypatch.setattr("app.modules.qa.service.generate", generate)
    for path, body in (
        (url + "/questions", question),
        (f"{url}/questions/{question['id']}/retry", {"after": 1}),
    ):
        entered.clear()
        release.clear()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(reader.post, path, json=body)
            try:
                assert entered.wait(15)
                duplicate = pool.submit(reader.post, path, json=body).result(timeout=10)
                assert duplicate.status_code == 200
                assert duplicate.json()["questions"][0]["state"] == "running"
            finally:
                release.set()
            assert first.result(timeout=10).status_code == 200

    saved = reader.get(url).json()["questions"]
    assert len(saved) == 1 and len(dispatched) == 2
    assert [attempt["state"] for attempt in saved[0]["history"]] == [
        "generation_failed",
        "answered",
    ]


def change_access(account_id, *, enabled):
    from app.database import session_scope
    from app.modules.identity import admin

    with session_scope() as session:
        admin.set_grant(session, None, account_id, "project", "prod1", enabled, "read", "test")


def create(client):
    response = client.post(SESSIONS, json={})
    assert response.status_code == 201, response.text
    return f"{SESSIONS}/{response.json()['id']}"


def ask(client, session, question=QUESTION):
    response = client.post(session + "/questions", json={"id": str(uuid4()), "query": question})
    assert response.status_code == 200, response.text
    return response.json()["questions"][-1]


def retry(client, session, question, **data):
    response = client.post(
        f"{session}/questions/{question['id']}/retry",
        json={"after": question["attempt"], **data},
    )
    assert response.status_code == 200, response.text
    return response.json()["questions"][-1]


def test_qa_failure_rechecks_access_and_retry_uses_current_evidence(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.knowledge import pipeline
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next
    from app.modules.models.deepseek import GatewayError

    _stub_models(monkeypatch)
    clients, ids, _ = knowledge_workbench
    editor, reader = clients["operator"], clients["member"]
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "project", "prod1", True, "contribute", "test"
        )
    change_access(ids["member"], enabled=True)
    old, _, _ = _published(editor, "milestone.md", "第一条 里程碑字段由研发组维护。", process_next)
    _published(
        editor,
        "restricted.md",
        "第一条 里程碑字段由生产组维护。",
        process_next,
        project_code="prod1",
    )
    run_pending()

    searches = []
    inputs = []
    retrieve = pipeline.execute

    def counted(*args):
        searches.append(args[-1].query)
        return retrieve(*args)

    def generate(scope, payload, authorize):
        authorize()
        inputs.append(json.dumps(payload, ensure_ascii=False))
        if len(inputs) == 1:
            change_access(ids["member"], enabled=False)
        if len(inputs) <= 3:
            raise GatewayError("server_error")
        return {"answer": "研发组维护里程碑字段。", "citations": [1]}

    monkeypatch.setattr(pipeline, "execute", counted)
    monkeypatch.setattr("app.modules.qa.service.generate", generate)
    url = create(reader)
    first = ask(reader, url)
    assert first["state"] == "generation_failed"
    assert [item["filename"] for item in first["sources"]] == ["milestone.md"]
    source = first["sources"][0]
    assert source["version_no"] == 1 and "研发组" in source["excerpt"]
    assert reader.get(source["read_url"]).status_code == 200
    assert "restricted.md" not in reader.get(url).text
    assert clients["outsider"].get(url).status_code == 404
    assert len(inputs) == len(searches) == 1

    second = retry(reader, url, first)
    assert second["state"] == "generation_failed" and len(searches) == 2
    assert "生产组" not in inputs[-1]
    third = retry(reader, url, second)
    assert third["state"] == "generation_failed" and len(searches) == 2

    _published(
        editor,
        "milestone-v2.md",
        "第一条 里程碑字段由研发组的新岗位维护。",
        process_next,
        document_id=old["document_id"],
    )
    run_pending()
    final = retry(reader, url, third)
    assert final["state"] == "answered" and len(searches) == 3
    assert "新岗位" in inputs[-1]
    assert final["sources"][0]["version_no"] == 2
    reopened = reader.get(url).json()["questions"]
    assert reopened == [final]
    assert [item["retrieval"] for item in final["history"]] == [
        "searched",
        "searched",
        "reused",
        "searched",
    ]
    assert [item["state"] for item in final["history"]] == ["generation_failed"] * 3 + ["answered"]

    with session_scope() as session:
        admin.set_grant(session, None, ids["member"], "project", "rd1", False, "read", "test")
    assert reader.get(source["read_url"]).status_code == 404
    revoked = reader.get(url).json()["questions"][0]
    assert revoked["answer"] is None and revoked["sources"] == []
    assert all(not attempt["sources"] for attempt in revoked["history"])
    assert len(inputs) == 4


def test_qa_rechecks_fingerprint_for_new_documents_and_missing_snapshots(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    from sqlalchemy import update

    from app.database import session_scope
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next
    from app.modules.models.deepseek import GatewayError
    from app.modules.qa.models import Attempt

    _stub_models(monkeypatch)
    actors, _, _ = knowledge_workbench
    editor, reader = actors["operator"], actors["member"]
    _published(editor, "milestone.md", "第一条 里程碑字段由研发组维护。", process_next)
    run_pending()
    prompts = []

    def generate(scope, payload, authorize):
        authorize()
        prompts.append({source["title"] for source in payload["sources"]})
        raise GatewayError("timeout")

    monkeypatch.setattr("app.modules.qa.service.generate", generate)
    url = create(reader)
    first = ask(reader, url)
    _published(editor, "addendum.md", "第一条 里程碑字段由研发集团维护。", process_next)
    run_pending()
    second = retry(reader, url, first)
    assert second["history"][-1]["retrieval"] == "searched"
    assert prompts == [{"milestone.md"}, {"milestone.md", "addendum.md"}]

    with session_scope() as session:
        session.execute(
            update(Attempt)
            .where(Attempt.question_id == UUID(first["id"]), Attempt.number == 2)
            .values(fingerprint=None)
        )
    third = retry(reader, url, second)
    assert third["history"][-1]["retrieval"] == "searched"
    assert prompts[-1] == {"milestone.md", "addendum.md"}


def test_qa_preference_and_paid_attempts_follow_the_original_question(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    from decimal import Decimal

    import httpx2

    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next
    from app.modules.models import deepseek, ledger

    _stub_models(monkeypatch)
    actors, _, _ = knowledge_workbench
    editor, reader = actors["operator"], actors["member"]
    _published(
        editor, "owners.md", "第一条 里程碑字段负责人包括研发组、质量组和交付组。", process_next
    )
    run_pending()
    billing = ledger.PostgresLedger()
    install_price(billing)
    prompts = []

    def transport(request):
        payload = json.loads(request.content)
        data = json.loads(payload["input"][-1]["content"])
        prompts.append(data)
        if "权限拒绝" in data["question"]:
            return httpx2.Response(403)
        if len(prompts) <= 3:
            return httpx2.Response(503)
        answer = (
            "1. 研发组[1]\n2. 质量组[1]\n3. 交付组[1]"
            if "三条" in data["format"]
            else "研发组、质量组和交付组。[1]"
        )
        return httpx2.Response(
            200, json=completed(message(json.dumps({"answer": answer, "citations": [1]})))
        )

    client = httpx2.AsyncClient
    monkeypatch.setattr(
        "app.modules.qa.generation.httpx2.AsyncClient",
        lambda **config: client(transport=httpx2.MockTransport(transport), **config),
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "mock-transport")
    monkeypatch.setattr(deepseek, "BACKOFF", (0, 0))
    monkeypatch.setattr(deepseek.random, "uniform", lambda *_: 0)

    a = create(reader)
    first = ask(reader, a, f"用三条要点回答。{QUESTION}")
    assert first["state"] == "generation_failed" and len(prompts) == 3
    assert all("三条" in prompt["format"] for prompt in prompts)
    b = create(reader)
    other = ask(reader, b)
    assert other["state"] == "answered" and "三条" not in prompts[-1]["format"]
    change = reader.put(b + "/preference", json={"preference": "evidence_first"})
    assert change.status_code == 200
    assert reader.get(a).json()["preference"] == "three_points"
    assert reader.get(b).json()["preference"] == "evidence_first"
    command = {"id": str(uuid4()), "query": "简洁回答"}
    assert reader.post(b + "/questions", json=command).json()["preference"] == "concise"
    assert reader.put(b + "/preference", json={"preference": "evidence_first"}).status_code == 200
    assert reader.post(b + "/questions", json=command).json()["preference"] == "evidence_first"
    assert reader.post(b + "/questions", json=command | {"query": QUESTION}).status_code == 404

    monkeypatch.setattr(ledger, "MONTHLY_LIMIT", Decimal("0"))
    paused = retry(reader, a, first)
    assert paused["state"] == "budget_paused" and len(prompts) == 4
    monkeypatch.setattr(ledger, "MONTHLY_LIMIT", Decimal("200"))
    result = retry(reader, a, paused)
    assert result["state"] == "answered" and "三条" in prompts[-1]["format"]
    assert result["answer"].count("\n") == 2 and result["sources"][0]["filename"] == "owners.md"
    assert result["history"][-1]["retrieval"] == "reused"
    assert ask(reader, a)["answer"].count("\n") == 2
    calls_before_permission_error = len(prompts)
    blocked = ask(reader, a, "权限拒绝对照：谁维护里程碑字段？")
    assert blocked["state"] == "provider_permission_denied" and blocked["sources"]
    assert len(prompts) == calls_before_permission_error + 1
    with billing.connect() as connection:
        rows = connection.execute(
            """
            SELECT task_or_batch_id, count(*), count(DISTINCT call_id)
            FROM model_call_ledger
            WHERE scope = 'question' AND task_or_batch_id = %s
            GROUP BY task_or_batch_id
            """,
            (first["id"],),
        ).fetchall()
        assert rows == [(first["id"], 4, 2)]


def test_qa_does_not_dispatch_or_charge_when_permission_changes_during_reservation(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    import httpx2

    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next
    from app.modules.models.ledger import PostgresLedger

    _stub_models(monkeypatch)
    actors, ids, _ = knowledge_workbench
    _published(actors["operator"], "owners.md", "第一条 里程碑字段由研发组维护。", process_next)
    run_pending()
    billing = PostgresLedger()
    install_price(billing)
    reserve = PostgresLedger._reserve

    def reserve_then_revoke(self, connection, scope, *args):
        reserve(self, connection, scope, *args)
        with session_scope() as session:
            admin.set_grant(session, None, ids["member"], "project", "rd1", False, "read", "test")

    def transport(_request):
        raise AssertionError("The revoked content reached the model transport")

    client = httpx2.AsyncClient
    monkeypatch.setattr(PostgresLedger, "_reserve", reserve_then_revoke)
    monkeypatch.setattr(
        "app.modules.qa.generation.httpx2.AsyncClient",
        lambda **config: client(transport=httpx2.MockTransport(transport), **config),
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "mock-transport")
    reader = actors["member"]
    result = ask(reader, create(reader))
    assert result["state"] == "scope_changed" and not result["sources"]
    with billing.connect() as connection:
        assert connection.execute("SELECT count(*) FROM model_call_ledger").fetchone() == (0,)


def test_qa_uses_only_published_clauses_and_clarifies_visible_systems(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next
    from tools.m04_b2 import starter_glossary

    _stub_models(monkeypatch)
    actors, ids, _ = knowledge_workbench
    editor, reader, restricted = (actors[actor] for actor in ("operator", "member", "owner"))
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "project", "prod1", True, "contribute", "test"
        )
    change_access(ids["member"], enabled=True)
    for project, fixture in zip(("rd1", "prod1"), starter_glossary(), strict=True):
        result = upload(
            editor,
            fixture["system_code"] + ".md",
            (fixture["body"].strip() + "\n第二条 草稿秘密，只可由维护者校对。").encode(),
            project_code=project,
            system_code=fixture["system_code"],
        )
        assert result.status_code == 201
        assert process_next()
        url = f"{ADMIN}/versions/{result.json()[0]['id']}"
        resource = editor.get(url).json()
        region, draft = resource["regions"]
        verified = editor.patch(
            f"{url}/regions/{region['id']}", json={"revision": resource["revision"]}
        )
        published = editor.post(
            url + "/publish",
            json={"revision": verified.json()["revision"], "region_ids": [region["id"]]},
        )
        assert published.status_code == 200, published.text
        for term in fixture["terms"]:
            response = editor.post(url + "/terms", json={"region_id": region["id"], **term})
            assert response.status_code == 201, response.text
        assert draft["id"] != region["id"]
    run_pending()
    prompts = []

    def generate(scope, payload, authorize):
        authorize()
        prompts.append(payload)
        if (
            "复验" in payload["question"]
            and sum("复验" in call["question"] for call in prompts) == 1
        ):
            from app.modules.models.deepseek import GatewayError

            raise GatewayError("timeout")
        if "草稿" in payload["question"]:
            return {"answer": "可见资料未提供该信息。", "citations": []}
        return {"answer": "负责人见已发布资料。[1]", "citations": [1]}

    monkeypatch.setattr("app.modules.qa.service.generate", generate)
    url = create(reader)
    ambiguous = ask(reader, url, "PM 是谁负责的？")
    assert ambiguous["state"] == "needs_clarification" and not prompts
    assert {option["system_code"] for option in ambiguous["options"]} == {
        "project-system",
        "prod-system",
    }
    selected = retry(
        reader, url, ambiguous, option={"project_code": "rd1", "system_code": "project-system"}
    )
    sources = prompts[-1]["sources"]
    assert {source["title"] for source in sources} == {"project-system.md"}
    assert all("草稿秘密" not in source["excerpt"] for source in sources)
    assert selected["state"] == "answered"
    followup = ask(reader, url, "PM 由谁维护？")
    assert followup["state"] == "answered"
    assert {source["title"] for source in prompts[-1]["sources"]} == {"project-system.md"}
    failed = ask(reader, url, "PM 由谁维护？请复验。")
    assert failed["state"] == "generation_failed"
    other = ask(reader, url, "生产管理系统的 PM 是谁负责的？")
    assert other["state"] == "answered"
    assert {source["title"] for source in prompts[-1]["sources"]} == {"prod-system.md"}
    rechecked = retry(reader, url, failed)
    assert rechecked["state"] == "answered" and rechecked["history"][-1]["retrieval"] == "searched"
    assert {source["title"] for source in prompts[-1]["sources"]} == {"prod-system.md"}
    link = selected["sources"][0]["read_url"]
    assert reader.get(link).status_code == 200
    assert reader.get(link.replace("/r1/read", "/r2/read")).status_code == 404
    private = ask(restricted, create(restricted), "PM 是谁负责的？")
    assert private["state"] == "answered"
    assert "prod-system" not in json.dumps(private)
    assert ask(reader, url, "草稿秘密是什么？")["state"] == "insufficient_evidence"
