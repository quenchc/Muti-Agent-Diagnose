"""Host-side binding and serial evaluation of frozen QA attempts and report versions."""

import argparse
import json
import os
import time
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from app.database import session_scope
from app.modules.diagnosis.schemas import Card
from app.modules.evaluation import scheduler, service
from app.modules.evaluation.adapters import question_snapshot, report_snapshot
from app.modules.evaluation.contracts import RunSnapshot, Span
from app.modules.qa.models import Attempt, Question
from app.modules.qa.service import owned_session
from app.modules.resources import access
from app.modules.resources.models import ReportVersion, RequirementVersion
from tools.m10_b2_contracts import Reference, assessment
from tools.m10_b2_store import read_manifest, registered_inputs, registered_references


def bind(session, actor, directory, system_version, sources, spending_limit, code_commit=None):
    packet = registered_inputs(session, actor, directory)
    items = []
    for subject in packet.cases:
        if subject.id not in sources:
            continue
        source = UUID(sources[subject.id])
        if subject.group == "qa":
            attempt = session.get(Attempt, source)
            if not attempt or attempt.state == "running":
                raise ValueError("Missing completed QA attempt")
            question = session.get(Question, attempt.question_id)
            conversation = owned_session(session, actor, question.session_id)
            if question.submitted_text != subject.prompt or set(conversation.project_codes) != set(
                subject.projects
            ):
                raise ValueError("Question or project mismatch")
            run = question_snapshot(attempt)
        else:
            report = session.get(ReportVersion, source)
            if not report:
                raise ValueError("Missing report version")
            access.require_read(session, actor, access.scope_for(session, report))
            version = session.get(RequirementVersion, report.requirement_version_id)
            access.require_read(session, actor, access.scope_for(session, version))
            fields = {
                key: value for key, value in version.fields.items() if key in Card.model_fields
            }
            card = Card.model_validate(fields)
            exclude = {
                "items": {"__all__": {"id"}},
                "audiences": {"__all__": {"id"}},
                "batch_id": True,
            }
            if (
                card.model_dump(exclude=exclude) != subject.card.model_dump(exclude=exclude)
                or version.data_batch_id != subject.card.batch_id
            ):
                raise ValueError("Confirmed card mismatch")
            run = report_snapshot(report)
        if run.corpus_id != packet.corpus_id or run.source_id != source:
            raise ValueError("Generation snapshot mismatch")
        service._check_access(session, actor, run)
        items.append({"key": subject.id, "group": subject.group, "source": str(source)})
    if len(items) != len(sources) or len(set(sources.values())) != len(items):
        raise ValueError("Unknown or duplicate source binding")
    return scheduler.prepare(
        session,
        actor,
        packet.release_id,
        system_version,
        items,
        spending_limit=spending_limit,
        code_commit=code_commit,
    )


def evaluate(job, guard, directories):
    guard()
    if job.metric:
        frozen = job.snapshot["reference"]
        run = RunSnapshot.model_validate(job.snapshot["run"])
        gold = assessment(
            Reference.model_validate(frozen["reference"]),
            {k: Span.model_validate(v) for k, v in frozen["spans"].items()},
        )

        def authorize():
            guard()
            with session_scope() as current:
                scheduler.check_source(current, job.actor_id, job.corpus_id, job.item)

        authorize()
        with session_scope() as session:
            return service._evaluate(
                session, job.actor_id, run, gold, review=(job.batch_id, authorize), only=job.metric
            )
    directory = directories.get(job.release_id)
    if directory is None:
        raise ValueError("Frozen release unavailable")
    with session_scope() as session:
        references = registered_references(session, job.actor_id, directory)
        reference = next((row for row in references if row.case_id == job.item["key"]), None)
        if not reference or read_manifest(directory).release_id != job.release_id:
            raise ValueError("Reference mismatch")
        gold = assessment(reference.reference, reference.spans)
        frozen = {
            "reference": reference.reference.model_dump(mode="json"),
            "spans": {key: span.model_dump(mode="json") for key, span in reference.spans.items()},
        }
        source = UUID(job.item["source"])
        review = (job.batch_id, guard)
        if job.item["group"] == "qa":
            attempt = session.get(Attempt, source)
            if not attempt:
                raise ValueError("Attempt unavailable")
            question = session.get(Question, attempt.question_id)
            return *service.score_attempt(
                session,
                job.actor_id,
                question.session_id,
                question.id,
                attempt.number,
                gold,
                review=review,
            ), frozen
        report = session.get(ReportVersion, source)
        if not report:
            raise ValueError("Report unavailable")
        return *service.score_report(
            session, job.actor_id, report.report_id, report.version_no, gold, review=review
        ), frozen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    prepare = actions.add_parser("prepare")
    prepare.add_argument("--actor", type=UUID, required=True)
    prepare.add_argument("--release", type=Path, required=True)
    prepare.add_argument("--system-version", required=True)
    prepare.add_argument("--commit")
    prepare.add_argument("--spending-limit", type=Decimal, required=True)
    prepare.add_argument("--sources", type=Path, required=True)
    worker = actions.add_parser("worker")
    worker.add_argument("--release", action="append", type=Path, required=True)
    worker.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.command == "prepare":
        with session_scope() as session:
            plan = bind(
                session,
                args.actor,
                args.release,
                args.system_version,
                json.loads(args.sources.read_text(encoding="utf-8")),
                args.spending_limit,
                args.commit,
            )
        print(plan)
        return
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not api_key.strip() or not api_key.isascii() or any(ch.isspace() for ch in api_key):
        parser.error("Worker requires a valid ASCII DEEPSEEK_API_KEY")
    directories = {read_manifest(path).release_id: path for path in args.release}
    while True:
        worked = scheduler.run_next(lambda job, guard: evaluate(job, guard, directories))
        if args.once:
            break
        if not worked:
            time.sleep(2)


if __name__ == "__main__":
    main()
