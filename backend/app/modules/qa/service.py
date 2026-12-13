import re
from uuid import uuid4

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.database import database_connection, session_scope
from app.modules.identity.access import project_scope
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.knowledge import pipeline
from app.modules.knowledge.api import RetrievalQuery
from app.modules.knowledge.terminology import resolve
from app.modules.models.deepseek import GatewayError
from app.modules.models.ledger import CallScope, DispatchBlocked
from app.modules.qa.evidence import available_sources, clarification_options, fingerprint
from app.modules.qa.generation import generate, model_input, read_preference
from app.modules.qa.models import Attempt, Question, QuestionSession

REUSABLE = {"generation_failed", "budget_paused", "interrupted"}
BUDGET_BLOCKS = {"monthly_budget_exceeded", "task_budget_exceeded"}
PROVIDER_STATES = {
    "authentication": "provider_authentication_failed",
    "permission": "provider_permission_denied",
    "model_configuration": "provider_configuration_error",
    "insufficient_balance": "provider_balance_insufficient",
    "bad_request": "provider_invalid_request",
    "invalid_parameters": "provider_invalid_request",
    "content_safety": "provider_content_refused",
}


def owned_session(session, actor_id, session_id):
    conversation = session.get(QuestionSession, session_id)
    if conversation is None or conversation.owner_id != actor_id:
        raise not_found()
    return conversation


def create_session(session, actor_id, project_codes, *, corpus_id=None):
    if corpus_id is not None:
        from app.modules.evaluation.corpus import require_replayable

        require_replayable(session, actor_id, corpus_id, project_codes)
    if project_codes:
        projects = project_scope(actor_id)
        allowed = set(
            session.scalars(projects.with_only_columns(projects.selected_columns.project_code))
        )
        if not set(project_codes) <= allowed:
            raise not_found()
    conversation = QuestionSession(
        owner_id=actor_id, project_codes=sorted(set(project_codes)), evaluation_corpus_id=corpus_id
    )
    session.add(conversation)
    session.flush()
    return conversation


def summary(conversation):
    return {
        "id": conversation.id,
        "project_codes": conversation.project_codes,
        "preference": conversation.preference,
        "created_at": conversation.created_at,
    }


def list_sessions(session, actor_id):
    return [
        summary(row)
        for row in session.scalars(
            select(QuestionSession)
            .where(QuestionSession.owner_id == actor_id)
            .order_by(QuestionSession.created_at.desc(), QuestionSession.id)
        )
    ]


def submit(session, conversation, question_id, submitted_text):
    preference, query = read_preference(submitted_text)
    created = session.scalar(
        insert(Question)
        .values(
            id=question_id,
            session_id=conversation.id,
            submitted_text=submitted_text,
            query=query or None,
        )
        .on_conflict_do_nothing(index_elements=[Question.id])
        .returning(Question.id)
    )
    if created is None:
        previous = session.get(Question, question_id)
        if previous.session_id != conversation.id or previous.submitted_text != submitted_text:
            raise not_found()
        return False
    if preference is not None:
        conversation.preference = preference
    return bool(query)


def _initial_query(session, actor_id, conversation, question):
    query = RetrievalQuery(
        query=question.query,
        project_codes=conversation.project_codes,
        context_project_code=conversation.focus_project,
        context_system_code=conversation.focus_system,
    )
    explicit = resolve(
        session,
        actor_id,
        question.query,
        projects=conversation.project_codes,
        corpus_id=conversation.evaluation_corpus_id,
    )
    if explicit.system_code and len(explicit.projects) == 1 and not explicit.options:
        conversation.focus_project, conversation.focus_system = (
            explicit.projects[0],
            explicit.system_code,
        )
    return query


def _begin(session, actor_id, conversation_id, question_id, after, choice):
    conversation = owned_session(session, actor_id, conversation_id)
    question = session.get(Question, question_id)
    if question is None or question.session_id != conversation.id or question.query is None:
        raise not_found()
    prior = session.scalar(
        select(Attempt)
        .where(Attempt.question_id == question_id)
        .order_by(Attempt.number.desc())
        .limit(1)
    )
    if (prior.number if prior else 0) != after or (prior and prior.state == "answered"):
        return None
    query = (
        RetrievalQuery.model_validate(prior.search)
        if prior
        else _initial_query(session, actor_id, conversation, question)
    )
    if choice is not None:
        options = clarification_options(
            session,
            actor_id,
            query,
            prior.options if prior else [],
            corpus_id=conversation.evaluation_corpus_id,
        )
        if not any(
            option["project_code"] == choice.project_code
            and option["system_code"] == choice.system_code
            for option in options
        ):
            raise invalid_input("可用的澄清选项已变化，请重新检索")
        query = query.model_copy(
            update={"project_codes": [choice.project_code], "system_code": choice.system_code}
        )
        conversation.focus_project, conversation.focus_system = (
            choice.project_code,
            choice.system_code,
        )
    elif prior and query.system_code is None:
        query = query.model_copy(
            update={
                "context_project_code": conversation.focus_project,
                "context_system_code": conversation.focus_system,
            }
        )
    if prior and prior.state == "running":
        prior.state = "interrupted"
    cached = (prior.fingerprint, prior.sources) if prior and prior.state in REUSABLE else (None, [])
    attempt = Attempt(
        id=uuid4(), question_id=question_id, number=after + 1, search=query.model_dump()
    )
    session.add(attempt)
    return attempt.id, query, conversation.preference, cached, conversation.evaluation_corpus_id


def run(actor_id, conversation_id, question_id, after, choice, authenticate):
    # Keep the per-question claim across the short transactions and the remote call.
    # A disconnected process releases the claim; its committed attempt stays in history.
    with database_connection() as claim:
        claim.autocommit = True
        (locked,) = claim.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (f"qa:{question_id}",)
        ).fetchone()
        if not locked:
            return
        with session_scope() as session:
            started = _begin(session, actor_id, conversation_id, question_id, after, choice)
        if started is None:
            return
        attempt_id, query, preference, cached, corpus_id = started
        _execute(
            actor_id,
            question_id,
            attempt_id,
            query,
            preference,
            cached,
            authenticate,
            corpus_id=corpus_id,
        )


def _execute(
    actor_id, question_id, attempt_id, query, preference, cached, authenticate, *, corpus_id=None
):
    options = {"corpus_id": corpus_id} if corpus_id is not None else {}
    with session_scope() as session:
        attempt = session.get(Attempt, attempt_id)
        if corpus_id is not None:
            from app.modules.evaluation.corpus import require_replayable

            try:
                require_replayable(session, actor_id, corpus_id, query.project_codes)
            except IdentityError:
                attempt.state = "scope_changed"
                return
        before = fingerprint(session, actor_id, query, **options)
        previous, sources = cached
        if previous == before and len(
            available_sources(session, actor_id, sources, **options)
        ) == len(sources):
            attempt.retrieval, attempt.fingerprint = "reused", before
            state = "ready"
            prior = session.scalar(
                select(Attempt).where(
                    Attempt.question_id == question_id, Attempt.number == attempt.number - 1
                )
            )
            trace = (prior.evaluation_capture or {}).get("trace") if prior else None
            retrieval_settings = (
                (prior.evaluation_capture or {}).get("retrieval_settings", {}) if prior else {}
            )
        else:
            result = pipeline.execute(session, actor_id, query, **options)
            trace = jsonable_encoder(result.get("trace"))
            retrieval_settings = {
                "pipeline": result.get("settings"),
                "index": result.get("index_settings"),
                "tokenizer": result.get("tokenizer"),
                "reranker": (result.get("reranker") or {}).get("model"),
            }
            current = fingerprint(session, actor_id, query, **options)
            state = result["state"] if current == before else "scope_changed"
            sources = jsonable_encoder(
                [
                    {key: value for key, value in item["citation"].items() if key != "headings"}
                    for item in result["context"]
                ]
            )
            attempt.retrieval = "searched"
            attempt.options = result["options"] if state == "needs_clarification" else []
            if state == "ready" and result["keyword_status"] == result["vector_status"] == "ready":
                attempt.fingerprint = current
        attempt.sources = sources
        capture = {
            "trace": trace,
            "retrieval_settings": retrieval_settings,
            "dispatched": False,
            "corpus_id": str(corpus_id) if corpus_id else None,
        }
        attempt.evaluation_capture = capture
        if state != "ready":
            attempt.state = state
            return
        verified = {
            number: source
            for number, source in enumerate(sources, 1)
            if source["status"] == "verified"
        }

    def authorize():
        with authenticate() as (session, actor):
            if corpus_id is not None:
                require_replayable(session, actor_id, corpus_id, query.project_codes)
            if (
                actor.id != actor_id
                or fingerprint(session, actor_id, query, **options) != before
                or len(available_sources(session, actor_id, sources, **options)) != len(sources)
            ):
                raise IdentityError("qa_scope_changed", "资料或权限已变化，请重新检索", 409)
        capture["dispatched"] = True

    state = "answered"
    answer, citations = None, []
    try:
        result = generate(
            CallScope(attempt_id, str(question_id), "question"),
            model_input(query.query, preference, verified),
            authorize,
        )
        capture["dispatched"] = True
        cited = list(dict.fromkeys(result["citations"]))
        body = result["answer"].strip()
        inline = {int(value) for value in re.findall(r"\[([0-9]{1,6})\]", body)}
        if not cited:
            state = "insufficient_evidence"
        elif not body or not set(cited) <= verified.keys() or not inline <= set(cited):
            state = "generation_failed"
        else:
            answer, citations = body, cited
            capture["behavior"] = result.get("behavior")
    except GatewayError as error:
        state = (
            "generation_failed"
            if error.retryable
            else PROVIDER_STATES.get(error.kind, "model_unavailable")
        )
    except DispatchBlocked as error:
        if str(error) in BUDGET_BLOCKS:
            state = "budget_paused"
        else:
            state = (
                "price_unavailable" if str(error) == "missing_active_price" else "model_unavailable"
            )
    except IdentityError:
        state = "scope_changed"

    with session_scope() as session:
        attempt = session.get(Attempt, attempt_id)
        attempt.state, attempt.answer, attempt.citations = state, answer, citations
        attempt.evaluation_capture = capture


def detail(session, actor_id, conversation):
    questions = []
    rows = session.execute(
        select(Question, Attempt)
        .outerjoin(Attempt, Attempt.question_id == Question.id)
        .where(Question.session_id == conversation.id, Question.query.is_not(None))
        .order_by(Question.created_at, Question.id, Attempt.number)
    )
    for question, attempt in rows:
        if not questions or questions[-1]["id"] != question.id:
            questions.append(
                {
                    "id": question.id,
                    "query": question.query,
                    "history": [],
                    "attempt": 0,
                    "state": "interrupted",
                    "answer": None,
                    "sources": [],
                    "options": [],
                }
            )
        if attempt is not None:
            _show_attempt(
                session, actor_id, questions[-1], attempt, conversation.evaluation_corpus_id
            )
    return summary(conversation) | {"questions": questions}


def _show_attempt(session, actor_id, question, attempt, corpus_id):
    visible = available_sources(session, actor_id, attempt.sources, corpus_id=corpus_id)
    all_sources = [source | {"number": number} for number, source in visible.items()]
    question["history"].append(
        {
            "number": attempt.number,
            "state": attempt.state,
            "retrieval": attempt.retrieval,
            "created_at": attempt.created_at,
            "sources": all_sources,
        }
    )
    state, answer, sources = attempt.state, attempt.answer, all_sources
    if state == "answered":
        sources = [source for source in all_sources if source["number"] in attempt.citations]
        # Even an excerpt the model chose not to cite may have influenced its wording.
        adopted = {
            i for i, source in enumerate(attempt.sources, 1) if source["status"] == "verified"
        }
        if not adopted <= visible.keys():
            state, answer = "answer_access_changed", None
    options = []
    if state == "needs_clarification":
        options = clarification_options(
            session,
            actor_id,
            RetrievalQuery.model_validate(attempt.search),
            attempt.options,
            corpus_id=corpus_id,
        )
    question.update(
        attempt=attempt.number, state=state, answer=answer, sources=sources, options=options
    )
