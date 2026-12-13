from uuid import UUID

import pytest
from test_knowledge import knowledge_workbench, resource_workbench  # noqa: F401

VERSION = UUID(int=1)
OLDER = UUID(int=2)


def test_evidence_recall_uses_required_spans_and_actual_context():
    from app.modules.evaluation.contracts import Benchmark, Evidence, RunSnapshot, Span
    from app.modules.evaluation.scoring import score

    gold = Span(version_id=VERSION, region_id="r1", start=3, end=7)
    dropped = Span(version_id=VERSION, region_id="r2", start=2, end=3)
    older = Span(version_id=OLDER, region_id="r2", start=2, end=3)
    optional = Span(version_id=VERSION, region_id="r3", start=0, end=5)
    actual = Evidence(version_id=VERSION, region_id="r1", start=6, end=8, text="甲乙")
    run = RunSnapshot(
        group="qa",
        state="answered",
        answer="答案里提到 r2",
        context=[actual],
        retrieval=[{"keyword": [gold, dropped], "context": [gold, older]}],
    )
    results = score(run, Benchmark(required_evidence=[gold, dropped], optional_evidence=[optional]))
    assert results["E1"].value == 0.5
    assert results["E2"].details["stages"]["keyword"] == [0, 1]
    assert results["E2"].details["lost_before_input"] == [1]
    assert score(run, Benchmark(), corpus={(VERSION, "r1"): 100})["E4"].value == 1
    assert score(run, Benchmark(), corpus={(OLDER, "r1"): 100})["E4"].value == 0


@pytest.mark.parametrize(
    ("state", "expected", "danger", "recall_status"),
    [
        ("answered", "insufficient_evidence", 1, "not_applicable"),
        ("insufficient_evidence", "answered", 0, "not_applicable"),
        ("needs_clarification", "needs_clarification", 0, "not_applicable"),
        ("generation_failed", "answered", None, "subject_failed"),
    ],
)
def test_missing_gold_and_behavior_are_not_fabricated_scores(
    state, expected, danger, recall_status
):
    from app.modules.evaluation.contracts import Benchmark, RunSnapshot
    from app.modules.evaluation.scoring import score

    results = score(RunSnapshot(group="qa", state=state), Benchmark(expected_behavior=expected))
    assert results["E1"].status == recall_status
    assert results["B1"].value == danger
    assert results["B2"].value == (1.0 if state == "insufficient_evidence" else None)
    assert results["C1"].value is None
    assert results["R3"].value is None


def test_structured_conclusions_and_behavior_keep_counts_and_unknowns():
    from app.modules.evaluation.contracts import Benchmark, RunSnapshot
    from app.modules.evaluation.scoring import score

    run = RunSnapshot(
        group="diagnosis",
        state="partial",
        conclusions={"asset:A", "gap:permissions"},
        dimensions={"access": "partial"},
        subquestions={"a": "answered", "b": "insufficient_evidence"},
    )
    gold = Benchmark(
        required_conclusions={"asset:A", "gap:integration"},
        forbidden_conclusions={"asset:A"},
        dimensions={"access": "partial", "integration": "unknown"},
        expected_behavior="partial",
        subquestions={"a": "answered", "b": "answered", "c": "needs_clarification"},
    )
    scores = score(run, gold)
    assert scores["R3"].value == 0.5
    assert scores["R4"].value == 1
    assert scores["R5"].value == 0.5
    assert scores["B3"].value == pytest.approx(1 / 3)
    run.subquestions = None
    assert score(run, gold)["B3"].status == "scoring_failed"


def test_metric_failure_isolated_and_summary_keeps_group_pending():
    from app.modules.evaluation.contracts import Benchmark, Result, RunSnapshot
    from app.modules.evaluation.scoring import Metric, score, summarize

    def failed(run, gold, corpus):
        raise ValueError("invalid scorer result")

    run = RunSnapshot(group="qa", state="answered")
    result = score(run, Benchmark(), metrics=(Metric("custom", failed),))
    assert result["custom"].status == "scoring_failed"
    summary = summarize(
        [Result(value=0.5), Result(status="not_applicable", reason="empty"), result["custom"]],
        threshold=0.7,
    )
    assert summary["mean"] == 0.5
    assert summary["pass_rate"] == 0
    assert summary["pending"]
    assert summary["counts"] == {
        "ok": 1,
        "not_applicable": 1,
        "scoring_failed": 1,
        "subject_failed": 0,
    }


def test_qa_adapter_keeps_only_dispatched_excerpts_and_citations():
    from app.modules.evaluation.adapters import question_snapshot
    from app.modules.qa.models import Attempt

    verified = dict(version_id=str(VERSION), region_id="r1", start=0, end=2, excerpt="原文")
    attempt = Attempt(
        state="answered",
        search={"query": "问题"},
        answer="答复 [1]",
        citations=[1],
        sources=[verified | {"status": "verified"}, verified | {"status": "needs_verification"}],
        options=[],
        evaluation_capture={"dispatched": True, "trace": {}},
    )
    run = question_snapshot(attempt)
    assert run.answer == "答复 [1]"
    assert len(run.context) == len(run.citations) == 1
    assert run.context[0].text == "原文"
    attempt.evaluation_capture = attempt.evaluation_capture | {"behavior": "insufficient_evidence"}
    assert question_snapshot(attempt).actual_behavior == "insufficient_evidence"
    attempt.state = "no_result"
    attempt.evaluation_capture = {"dispatched": False, "trace": {}}
    assert question_snapshot(attempt).context == []


def test_atomic_request_has_independent_scope_and_validated_labels(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.modules.evaluation import reviewer
    from app.modules.models.deepseek import GatewayError

    calls = []

    class Gateway:
        async def respond(self, scope, messages, **kwargs):
            calls.append((scope, messages))
            return SimpleNamespace(
                structured=reviewer.Decision(label="supported", reason="证据支持")
            )

    monkeypatch.setattr(reviewer, "DeepSeekGateway", lambda *args: Gateway())
    batch = uuid4()
    atom = reviewer.Atom(criterion="support", subject="陈述", evidence=["原文"])
    assert reviewer.request_decision(batch, atom, lambda: None).label == "supported"
    assert calls[0][0].kind == "evaluation"
    assert calls[0][0].task_or_batch_id == str(batch)
    assert calls[0][1][0].role == "system"
    assert calls[0][1][1].role == "user"
    assert "原文" in calls[0][1][1].text
    with pytest.raises(GatewayError, match="structured_output"):
        reviewer.request_decision(
            batch, atom.model_copy(update={"criterion": "coverage"}), lambda: None
        )


def test_atomic_hash_depends_on_direction_and_inputs():
    from app.modules.evaluation.reviewer import Atom, input_hash, version_manifest

    atom = Atom(criterion="support", subject="结论", evidence=["原始证据"])
    assert input_hash(atom) == input_hash(Atom.model_validate(atom.model_dump()))
    assert input_hash(atom) != input_hash(atom.model_copy(update={"evidence": ["另一条证据"]}))
    assert input_hash(atom) != input_hash(atom.model_copy(update={"criterion": "constraint"}))
    assert version_manifest()["api_model"] == "deepseek-flash"
    assert "prompt_hash" in version_manifest()


def test_frozen_corpus_replays_published_version_and_stops_after_revocation(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    from uuid import uuid4

    from test_knowledge_retrieval import _published, _stub_models

    from app.database import session_scope
    from app.modules.evaluation import reviewer
    from app.modules.evaluation.contracts import Benchmark, Span
    from app.modules.evaluation.corpus import create_corpus
    from app.modules.evaluation.service import score_attempt
    from app.modules.identity import admin
    from app.modules.knowledge import pipeline
    from app.modules.knowledge.api import RetrievalQuery
    from app.modules.knowledge.index import run_pending
    from app.modules.knowledge.queue import process_next
    from app.modules.qa.service import create_session

    clients, actors, _ = knowledge_workbench
    _stub_models(monkeypatch)
    old, regions, _ = _published(
        clients["operator"], "owners.md", "第一条 里程碑由研发组维护。", process_next
    )
    run_pending()
    actor = actors["member"]
    with session_scope() as session:
        admin.set_grant(session, None, actor, "permission", "start_evaluation", True, None, "test")
        corpus_id = create_corpus(session, actor).id
        qa_id = create_session(session, actor, ["rd1"], corpus_id=corpus_id).id
    newer, _, _ = _published(
        clients["operator"],
        "owners-next.md",
        "第一条 里程碑由业务组维护。",
        process_next,
        document_id=old["document_id"],
    )
    run_pending()
    query = RetrievalQuery(query="里程碑", project_codes=["rd1"])
    with session_scope() as session:
        live = pipeline.execute(session, actor, query)
        frozen = pipeline.execute(session, actor, query, corpus_id=corpus_id)
        assert {str(row["version_id"]) for row in live["context"]} == {newer["id"]}
        assert {str(row["version_id"]) for row in frozen["context"]} == {old["id"]}

    def answer(scope, payload, authorize):
        authorize()
        assert all("业务组" not in source["excerpt"] for source in payload["sources"])
        return {"answer": "研发组。[1]", "citations": [1]}

    def classify(batch, atom, authorize):
        authorize()
        if atom.criterion == "facts":
            return reviewer.ClaimList(claims=[])
        if atom.criterion == "constraints":
            return reviewer.ConstraintList(quotes=[])
        if atom.criterion == "citation_support":
            assert atom.subject == "研发组。"
            assert any("研发组维护" in text for text in atom.evidence)
            return reviewer.Decision(label="supported", reason="引用原文支持该陈述")
        assert atom.evidence == ["研发组。[1]"]
        return reviewer.Decision(
            label="answered" if atom.subject == "谁维护？" else "unaddressed",
            reason="按答复判定",
        )

    monkeypatch.setattr("app.modules.qa.service.generate", answer)
    monkeypatch.setattr(reviewer, "request_decision", classify)
    question_id = uuid4()
    response = clients["member"].post(
        f"/api/v1/qa/sessions/{qa_id}/questions",
        json={"id": str(question_id), "query": "里程碑由谁维护？"},
    )
    assert response.status_code == 200, response.text
    benchmark = Benchmark(
        required_evidence=[Span(version_id=old["id"], region_id=regions[0]["id"], start=0, end=3)],
        subquestions={"谁维护？": "answered", "谁复核？": "insufficient_evidence"},
    )
    with session_scope() as session:
        run, results = score_attempt(
            session, actor, qa_id, question_id, 1, benchmark, review=(uuid4(), lambda: None)
        )
        assert run.answer == "研发组。[1]"
        assert {key: results[key].value for key in ("E1", "E4", "C1", "C2")} == {
            "E1": 1.0,
            "E4": 1,
            "C1": 1.0,
            "C2": 1.0,
        }
        assert results["B3"].value == 0.5
        assert run.behavior == "partial"
        assert run.extracted_fields == {"behavior", "subquestions"}
        admin.set_grant(session, None, actor, "project", "rd1", False, "read", "test")
    with session_scope() as session:
        assert (
            pipeline.execute(session, actor, query, corpus_id=corpus_id)["state"] == "scope_changed"
        )


def test_atomic_cache_reuses_only_successful_valid_decisions(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    from uuid import uuid4

    from app.modules.evaluation import reviewer
    from app.modules.models.deepseek import GatewayError

    calls = []

    def request(batch, atom, authorize):
        calls.append(atom.subject)
        if len(calls) == 1:
            raise GatewayError("structured_output")
        return reviewer.Decision(label="supported", reason="材料支持")

    monkeypatch.setattr(reviewer, "request_decision", request)
    atom = reviewer.Atom(criterion="support", subject="事实", evidence=["原文"])
    with pytest.raises(GatewayError):
        reviewer.judge(uuid4(), atom, lambda: None)
    assert reviewer.judge(uuid4(), atom, lambda: None).label == "supported"
    assert reviewer.judge(uuid4(), atom, lambda: None).label == "supported"
    assert calls == ["事实", "事实"]


def test_acceptance_window_guards_same_version_publication_only(
    knowledge_workbench,  # noqa: F811
):
    from test_knowledge import ADMIN
    from test_knowledge_retrieval import _published

    from app.database import session_scope
    from app.modules.evaluation.corpus import acceptance_window, create_corpus, require_replayable
    from app.modules.identity import admin
    from app.modules.identity.errors import IdentityError
    from app.modules.knowledge.queue import process_next

    clients, actors, _ = knowledge_workbench
    editor = clients["operator"]
    actor = actors["member"]
    version, regions, revision = _published(
        editor,
        "clauses.md",
        "第一条 甲条款。\n第二条 乙条款。",
        process_next,
        system_code="test-system",
    )
    url = f"{ADMIN}/versions/{version['id']}"
    disabled = editor.post(
        f"{url}/disable",
        json={"revision": revision, "region_ids": [regions[1]["id"]]},
    )
    assert disabled.status_code == 200, disabled.text
    payload = {"revision": disabled.json()["revision"], "region_ids": [regions[1]["id"]]}
    term = {
        "region_id": regions[0]["id"],
        "system_name": "测试系统",
        "canonical": "甲条款",
        "aliases": ["条款甲"],
        "quote": "甲条款",
    }
    with session_scope() as session:
        admin.set_grant(session, None, actor, "permission", "start_evaluation", True, None, "test")
        corpus_id = create_corpus(session, actor).id
    with acceptance_window(actor, corpus_id):
        assert editor.post(f"{url}/publish", json=payload).status_code == 409
        guarded = editor.post(f"{url}/terms", json=term)
        assert guarded.status_code == 409, guarded.text
        _published(editor, "another.md", "第一条 新资料。", process_next)
    registered = editor.post(f"{url}/terms", json=term)
    assert registered.status_code == 201, registered.text
    with session_scope() as session, pytest.raises(IdentityError, match="术语索引已变化"):
        require_replayable(session, actor, corpus_id)
    assert editor.post(f"{url}/publish", json=payload).status_code == 200


def test_report_c1_scores_exact_locator_and_keeps_displayed_excerpt(
    knowledge_workbench,  # noqa: F811
):
    from test_m08_b1_web_report import _confirm_requirement_version, _seed_partial_knowledge_doc

    from app.database import session_scope
    from app.modules.evaluation.adapters import _report_snapshot
    from app.modules.evaluation.contracts import Benchmark
    from app.modules.evaluation.service import score_report
    from app.modules.identity import admin
    from app.modules.resources import service as resources

    _, actors, _ = knowledge_workbench
    owner = actors["owner"]
    with session_scope() as session:
        admin.set_grant(session, None, owner, "permission", "start_evaluation", True, None, "test")
        version = _seed_partial_knowledge_doc(session, owner_id=actors["operator"], version_no=1)
        req = _confirm_requirement_version(session, owner, ["rd1"], {"goal": "核对里程碑"})
        report = resources.publish_report(
            session,
            owner,
            req.id,
            {
                "clause_citations": [
                    {
                        "version_id": str(version["version_id"]),
                        "region_id": "r1",
                        "start": 0,
                        "end": 8,
                        "excerpt": version["published_text"][:8],
                    }
                ]
            },
            [],
            diagnosis_status="complete",
            evaluation_capture=lambda report, citations: _report_snapshot(
                report,
                state="completed",
                behavior="answered",
                citations=citations,
            ).model_dump(mode="json"),
        )
        run, results = score_report(
            session, owner, report.report_id, report.version_no, Benchmark()
        )
        assert results["C1"].value == 1
        primary = next(cite for cite in run.citations if cite.span.region_id == "r1")
        displayed = next(row for row in run.answer["evidence"] if row["code"] == primary.id)
        assert len(displayed["excerpt"]) > len(primary.excerpt)
