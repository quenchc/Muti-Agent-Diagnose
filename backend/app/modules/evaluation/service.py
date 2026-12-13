from sqlalchemy import select, tuple_

from app.database import session_scope
from app.modules.evaluation.adapters import question_snapshot, report_snapshot
from app.modules.evaluation.corpus import lengths
from app.modules.evaluation.report_metrics import evaluate_report
from app.modules.evaluation.requirement_question import from_version
from app.modules.evaluation.reviewer import Atom, judge, version_manifest
from app.modules.evaluation.scoring import METRICS, REVIEW_METRICS, score, unavailable
from app.modules.identity.access import has_permission
from app.modules.identity.errors import not_found
from app.modules.knowledge.service import published_scope
from app.modules.qa.evidence import available_sources
from app.modules.qa.models import Attempt, Question
from app.modules.qa.service import owned_session
from app.modules.resources import access
from app.modules.resources.models import RequirementVersion


def _check_access(session, actor_id, run):
    if not has_permission(session, actor_id, "start_evaluation"):
        raise not_found()
    check_evidence(session, actor_id, run)


def check_evidence(session, actor_id, run):
    evidence = list(run.context or ())
    evidence.extend(
        span for trace in run.retrieval or () for rows in trace.values() for span in rows
    )
    evidence.extend(citation.span for citation in run.citations or () if citation.span)
    keys = {item.region for item in evidence}
    if not keys:
        return
    visible = published_scope(actor_id, current=False).subquery()
    rows = set(
        session.execute(
            select(visible.c.version_id, visible.c.id).where(
                tuple_(visible.c.version_id, visible.c.id).in_(keys)
            )
        )
    )
    if keys != rows:
        raise not_found()


def _extract_behavior(run, benchmark, evaluate, *, overall):
    behavior = run.actual_behavior
    fields = set(run.extracted_fields)
    if overall:
        label = evaluate(
            Atom(criterion="behavior", subject=run.subject_input, evidence=[run.answer])
        ).label
        if label == "unaddressed":
            raise ValueError("No classifiable answer behavior")
        behavior = label
        fields.add("behavior")
    if not benchmark.subquestions:
        return run.model_copy(update={"behavior": behavior, "extracted_fields": fields})
    addressed = {}
    for question in benchmark.subquestions:
        label = evaluate(Atom(criterion="behavior", subject=question, evidence=[run.answer])).label
        if label != "unaddressed":
            addressed[question] = label
    behavior = (
        "partial"
        if (
            any(label == "partial" for label in addressed.values())
            or (
                "answered" in addressed.values()
                and (
                    len(addressed) < len(benchmark.subquestions)
                    or any(label != "answered" for label in addressed.values())
                )
            )
        )
        else behavior
    )
    return run.model_copy(
        update={
            "subquestions": addressed,
            "behavior": behavior,
            "extracted_fields": fields | {"behavior", "subquestions"},
        }
    )


def _evaluate(session, actor_id, run, benchmark, *, review=None, check_report=None, only=None):
    _check_access(session, actor_id, run)
    corpus = lengths(session, actor_id, run.corpus_id) if run.corpus_id is not None else None
    missing_overall = (
        benchmark.expected_behavior is not None
        and run.group == "qa"
        and run.state == "answered"
        and not run.diagnostics.get("behavior_recorded")
    )
    missing_parts = (
        run.group == "qa"
        and run.actual_behavior in {"answered", "partial"}
        and bool(benchmark.subquestions)
        and run.subquestions is None
    )
    missing_overall = missing_overall and only in (None, "B1", "B2", "B3")
    missing_parts = missing_parts and only in (None, "B3")
    extraction_required = missing_overall or missing_parts
    extraction_failed = extraction_required and review is None
    evaluate = None
    if review is not None:
        batch_id, check_batch = review

        def evaluate(atom):
            def authorize():
                check_batch()
                with session_scope() as current:
                    if check_report is not None:
                        check_report(current)
                    _check_access(current, actor_id, run)

            return judge(batch_id, atom, authorize)

    if extraction_required and evaluate is not None:
        try:
            run = _extract_behavior(run, benchmark, evaluate, overall=missing_overall)
        except (RuntimeError, ValueError):
            extraction_failed = True
    results = score(
        run, benchmark, corpus=corpus, metrics=[m for m in METRICS if only is None or m.id == only]
    )
    if extraction_failed and missing_parts:
        results["B3"] = unavailable("subquestion_behavior_extraction_failed_or_unavailable")
    if extraction_failed and missing_overall:
        for metric in ("B1", "B2"):
            if metric in results and results[metric].status == "ok":
                results[metric] = unavailable("answer_behavior_extraction_failed_or_unavailable")
    if only is None or only in REVIEW_METRICS:
        results.update(
            evaluate_report(run, benchmark, evaluate, wanted=[only] if only else REVIEW_METRICS)
        )
    return run.model_copy(update={"scoring_versions": version_manifest()}), results


def score_attempt(
    session, actor_id, session_id, question_id, attempt_number, benchmark, *, review=None
):
    owned_session(session, actor_id, session_id)
    attempt = session.scalar(
        select(Attempt)
        .join(Question, Question.id == Attempt.question_id)
        .where(
            Question.id == question_id,
            Question.session_id == session_id,
            Attempt.number == attempt_number,
        )
    )
    if attempt is None or len(available_sources(session, actor_id, attempt.sources)) != len(
        attempt.sources
    ):
        raise not_found()
    return _evaluate(
        session,
        actor_id,
        question_snapshot(attempt),
        benchmark,
        review=review,
    )


def readable_report(current, actor_id, scope):
    report = access.require_read(current, actor_id, scope)
    version = current.get(RequirementVersion, report.requirement_version_id)
    if version is None:
        raise not_found()
    access.require_read(current, actor_id, access.scope_for(current, version))
    return report, version


def score_report(session, actor_id, report_id, version_no, benchmark, *, review=None):
    def check_report(current):
        scope = access.find_version(current, "reports", report_id, version_no)
        return readable_report(current, actor_id, scope)

    report, version = check_report(session)
    question = from_version(version)
    run = report_snapshot(report).model_copy(
        update={
            "requirement_version_id": version.id,
            "requirement_version_no": version.version_no,
            "evaluation_question": question.text,
            "requirement_fields": question.fields,
            "requirement_constraints": question.constraints,
        }
    )
    return _evaluate(
        session,
        actor_id,
        run,
        benchmark,
        review=review,
        check_report=check_report,
    )
