import os
from time import perf_counter
from uuid import uuid4

from fastapi.encoders import jsonable_encoder
from sqlalchemy import Date, Text, cast, column, func, select, table
from sqlalchemy.exc import OperationalError

from app.database import session_scope
from app.modules.diagnosis import progress, service, versioning
from app.modules.diagnosis.agent_contracts import (
    DOMAIN_GRAPH,
    SOLUTION_GRAPH,
    STATE_KEY,
    Simulation,
    profile,
)
from app.modules.diagnosis.domain_agents import DomainRun, record_governance
from app.modules.diagnosis.execution import SolutionRun, execution_for
from app.modules.diagnosis.execution_types import QualityRef
from app.modules.diagnosis.fit_sources import require_fit_access, require_lookup_access
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.diagnosis.reliability import (
    DurableExecution,
    authority,
    capture_inputs,
    evaluation_corpus_id,
)
from app.modules.evaluation.adapters import capture_report
from app.modules.governance.extractor import extract_facts_from_diagnosis
from app.modules.governance.impact import record_in_flight_receipt
from app.modules.governance.review_service import start_review_for_report
from app.modules.governance.rules_service import evaluate_governance
from app.modules.identity.errors import IdentityError
from app.modules.knowledge.source_selection import resolve_project_sources
from app.modules.models.ledger import DispatchBlocked, PostgresLedger
from app.modules.operations import maintenance, technical_logs
from app.modules.resources.models import ReportVersion
from app.modules.resources.service import publish_report

PARALLEL_DIAGNOSES = 3
RUNNABLE = ("queued", "running")
LEDGER_PAUSES = {
    "monthly_budget_exceeded": "monthly_budget",
    "task_budget_exceeded": "task_budget",
    "diagnosis_call_limit": "call_limit",
}


def _claim(lease):
    # Only committed running diagnoses consume capacity. The separate task lock prevents
    # two executors from acting on one diagnosis, including while canceled work drains.
    with session_scope() as session:
        session.execute(select(func.pg_advisory_xact_lock(731148, 300)))
        # The claim mutex serializes promotions. When full, only an abandoned
        # running task can be reclaimed. Leave the waiting backlog in PostgreSQL.
        running = session.scalar(
            select(func.count()).select_from(DiagnosisTask).where(DiagnosisTask.state == "running")
        )
        eligible = RUNNABLE if running < PARALLEL_DIAGNOSES else ("running",)
        candidates = session.execute(
            select(DiagnosisTask.id)
            .where(DiagnosisTask.state.in_(eligible))
            .order_by(DiagnosisTask.queued_at, DiagnosisTask.id)
        ).scalars()
        for task_id in candidates:
            key = func.hashtextextended(f"diagnosis-worker:{task_id}", 0)
            if not lease.scalar(select(func.pg_try_advisory_xact_lock(key))):
                continue
            task = session.get(DiagnosisTask, task_id, with_for_update=True)
            if task is None or task.state not in eligible:
                continue
            try:
                actor, version = authority(session, task)
                inputs = capture_inputs(session, actor, version, task)
            except IdentityError as exc:
                _record_access_change(session, task, exc)
                continue
            if (
                task.execution_inputs
                and task.execution_inputs != inputs
                and task.state == "running"
            ):
                progress.append(
                    session, task, progress.Status(state="incomplete", reason="incomplete_evidence")
                )
                continue
            task.execution_inputs = inputs
            task.execution_lease = uuid4()
            if task.state == "queued":
                progress.append(session, task, progress.Status(state="running"))
            return DurableExecution(
                task.id, task.execution_generation, inputs, task.execution_lease
            )
    return None


def _record_access_change(session, task, exc):
    if exc.code == "task_state_changed":
        return
    if exc.code == "requirement_version_changed":
        status = progress.Status(state="rule_paused", reason="version_changed")
    elif exc.status in {403, 404}:
        status = progress.Status(state="paused", reason="permissions")
    else:
        status = progress.Status(state="incomplete", reason="incomplete_evidence")
    progress.append(session, task, status)


def _gaps(result):
    return {expert: review.gaps for expert, review in result.initial.experts.items() if review.gaps}


def _has_failure(result):
    return any(step.execution_failed for step in result.history) or any(
        review.status in {"failed", "forbidden"}
        or any(observation.result.status in {"failed", "forbidden"} for observation in review.tools)
        for review in result.initial.experts.values()
    )


def _asset_observations(result):
    items = []
    assets_review = result.initial.experts.get("assets")
    if assets_review is None:
        return items
    tool_titles = {
        "catalog": "数据资产目录核验",
        "preview": "受控样例预览",
        "quality": "数据质量规则核验",
        "statistics": "准时交付率统计",
    }
    for obs in assets_review.tools:
        res = obs.result
        partial = bool(res.limitations) or (
            isinstance(res.data, dict)
            and bool(res.data.get("excluded_projects") or res.data.get("partial"))
        )
        scope_parts = []
        if res.scope.project_codes:
            scope_parts.append(f"项目：{'、'.join(res.scope.project_codes)}")
        if res.scope.asset:
            scope_parts.append(f"资产：{res.scope.asset}")
        summary_val = (
            str(res.data.get("summary"))
            if isinstance(res.data, dict) and isinstance(res.data.get("summary"), str)
            else (" · ".join(scope_parts) or f"工具状态：{res.status}")
        )
        items.append(
            {
                "tool": obs.tool,
                "title": tool_titles.get(obs.tool, f"资产核验（{obs.tool}）"),
                "status": res.status,
                "summary": summary_val,
                "limitations": list(res.limitations),
                "partial": partial,
                "evidence_refs": [ref.model_dump(mode="json") for ref in res.evidence_refs],
            }
        )
    return items


def _checks(result):
    refs = [
        ref
        for review in result.initial.experts.values()
        for tool in review.tools
        for ref in tool.result.evidence_refs
    ]
    refs.extend(ref for step in result.history for ref in step.after.evidence)
    return list(dict.fromkeys(ref.check_id for ref in refs if isinstance(ref, QualityRef)))


def _finish(execution, result):
    with session_scope() as session:
        locked_task = session.get(
            DiagnosisTask, execution.task_id, with_for_update=True, populate_existing=True
        )
        if (
            locked_task is not None
            and locked_task.basis_pause is not None
            and locked_task.state in {"rule_paused", "awaiting_clarification"}
            and locked_task.execution_generation == execution.generation
            and locked_task.execution_lease == execution.lease
        ):
            record_in_flight_receipt(
                session,
                locked_task.id,
                step_name="summary",
                payload={
                    "summary_ready": True,
                    "experts": sorted(result.initial.experts.keys()),
                },
                is_summary=True,
            )
            return
        task, actor, version = execution.verify(session, lock=True)
        execution.check_inputs(session, task, actor, version)
        reason = result.pause_reason or ""
        if reason in LEDGER_PAUSES:
            status = progress.Status(state="paused", reason=LEDGER_PAUSES[reason])
            task.progress = task.progress | {
                "_budget_required": result.required_reservation or "0",
                "_budget_ceilings": result.reservation_ceilings,
            }
        elif reason == "attempt_already_registered:unknown":
            status = progress.Status(state="paused", reason="unknown_receipt")
        elif reason in {
            "attempt_already_registered:in_flight",
            "attempt_already_registered:awaiting_receipt",
        }:
            status = progress.Status(state="paused", reason="in_flight")
        elif (
            reason.startswith("attempt_already_registered:")
            or reason
            in {
                "missing_active_price",
                "previous_attempt_not_retryable",
            }
            or any(expert.permanent_failure for expert in result.initial.experts.values())
        ):
            status = progress.Status(state="incomplete", reason="execution_error")
        elif result.stop_reason in {"budget", "round_limit"}:
            status = progress.Status(state="paused", reason="budget")
        elif _has_failure(result):
            status = progress.Status(state="incomplete", reason="temporary_failure")
        elif any(gap.priority != "negotiable" for gap in result.unresolved):
            status = progress.Status(state="incomplete", reason="incomplete_evidence")
        else:
            status = progress.Status(state="completed")

        needs_clarification = (
            status.reason == "incomplete_evidence"
            and result.clarification
            and not any(row["text"] == result.clarification for row in task.clarifications)
        )
        summary = (
            "诊断已完成。"
            if status.state == "completed"
            else "诊断尚未完成，已保存当前证据和待核实事项。"
        )
        if reason == "missing_active_price":
            summary += "模型服务缺少当前生效的价格配置。"
        if reason == "attempt_already_registered:settled":
            summary += "先前调用已对账，未收到可核实的模型结果。"
        summary += "".join(
            f"{gap}。"
            for expert in result.initial.experts.values()
            if expert.permanent_failure
            for gap in expert.gaps
        )
        sections = result.report_sections() | {"summary": summary, "expert_gaps": _gaps(result)}
        observations = _asset_observations(result)
        if observations:
            sections["asset_observations"] = observations
        card = versioning.card_for(version)
        corpus_id = evaluation_corpus_id(session, task)
        governance = None
        if card.project_codes:
            today = session.scalar(select(cast(func.timezone("Asia/Shanghai", func.now()), Date)))
            source_resolutions = jsonable_encoder(
                resolve_project_sources(
                    session, actor, card.project_codes, today, corpus_id=corpus_id
                )
            )
            if source_resolutions:
                sections["source_resolutions"] = source_resolutions
            facts = extract_facts_from_diagnosis(
                session, card, result, source_resolutions=source_resolutions
            )
            governance = evaluate_governance(
                session,
                actor,
                facts,
                submitter_id=actor,
                require_project_access=False,
            )
            sections["governance"] = governance.model_dump(mode="json")
        previous = (
            session.get(ReportVersion, task.execution_report_version_id)
            if task.execution_report_version_id
            else None
        )
        behavior = None
        if status.state == "completed":
            behavior = "answered"
        elif status.reason == "incomplete_evidence":
            fit = result.solution_fit
            has_findings = (
                (
                    fit is not None
                    and bool(
                        fit.recommendations
                        or any(candidate.direct_reuse for candidate in fit.candidates.values())
                    )
                )
                or any(item["status"] == "ok" for item in observations)
                or any(
                    item.finding.status == "verified" for item in result.lookup.verified_policies
                )
                or any(
                    item["state"] == "confirmed" for item in sections.get("source_resolutions", ())
                )
            )
            if has_findings:
                behavior = "partial"
            elif needs_clarification:
                behavior = "needs_clarification"
            else:
                behavior = "insufficient_evidence"

        def evaluation_capture(report, citations):
            return capture_report(
                report,
                result,
                state=status.reason or status.state,
                behavior=behavior,
                corpus_id=corpus_id,
                requirement=version.fields,
                citations=citations,
                clarification_requested=bool(needs_clarification),
            ).model_dump(mode="json")

        report = publish_report(
            session,
            actor,
            version.id,
            sections,
            [],
            report_id=previous.report_id if previous else None,
            diagnosis_status="complete" if status.state == "completed" else "incomplete",
            data_check_ids=_checks(result),
            data_batch_fields={} if version.data_batch_id else None,
            evaluation_capture=evaluation_capture,
        )
        task.execution_report_version_id = report.id
        if governance is not None and governance.review.triggered_roles:
            start_review_for_report(session, actor, report.id, system_initiated=True)
        if needs_clarification:
            service.request_clarification(session, task.id, result.clarification)
        else:
            progress.append(session, task, status)


def _perform(execution):
    started = perf_counter()
    failure = None
    try:
        run = execution_for(
            execution.task_id, use_model=bool(os.environ.get("DEEPSEEK_API_KEY")), durable=execution
        )
        if isinstance(run, (Simulation, SolutionRun, DomainRun)):
            try:
                result = run.run(checkpoint=maintenance.diagnosis_checkpoint)
            except DispatchBlocked as exc:
                with session_scope() as session:
                    task, _, _ = execution.verify(session, lock=True)
                    reason = LEDGER_PAUSES.get(str(exc))
                    if reason:
                        task.progress = task.progress | {
                            "_budget_required": str(exc.required or 0),
                            "_budget_ceilings": exc.ceilings,
                        }
                    progress.append(
                        session,
                        task,
                        progress.Status(
                            state="paused" if reason else "incomplete",
                            reason=reason or "execution_error",
                        ),
                    )
                return
            solutions = isinstance(run, (SolutionRun, DomainRun))
            snapshot = result.shared if solutions else result
            with session_scope() as session:
                task, actor, version = execution.verify(session, lock=True)
                execution.check_inputs(session, task, actor, version)
                expected = SOLUTION_GRAPH if solutions else "collaborative-mock-v1"
                if isinstance(run, DomainRun):
                    expected = DOMAIN_GRAPH
                if profile(task.progress).graph_version != expected:
                    raise ValueError("执行模式已改变")
                if solutions:
                    require_fit_access(session, actor, result.fit, version.project_codes)
                if isinstance(run, DomainRun):
                    require_lookup_access(
                        session,
                        actor,
                        result.diagnosis.lookup,
                        version.project_codes,
                        batch_id=version.data_batch_id,
                    )
                    card = versioning.card_for(version)
                    today = session.scalar(
                        select(cast(func.timezone("Asia/Shanghai", func.now()), Date))
                    )
                    sources = jsonable_encoder(
                        resolve_project_sources(
                            session,
                            actor,
                            card.project_codes,
                            today,
                            corpus_id=evaluation_corpus_id(session, task),
                        )
                    )
                    facts = extract_facts_from_diagnosis(
                        session, card, result.diagnosis, source_resolutions=sources
                    )
                    governance = evaluate_governance(session, actor, facts, submitter_id=actor)
                    record_governance(snapshot.domain, governance)
                task.progress = task.progress | {STATE_KEY: snapshot.model_dump(mode="json")}
                reason = "incomplete_evidence"
                if solutions:
                    reason = {
                        "forbidden": "permissions",
                        "failed": "temporary_failure",
                        "invalid_action": "execution_error",
                        "model_failure": "temporary_failure",
                        "invalid_evidence": "execution_error",
                    }.get(result.stop, reason)
                progress.append(session, task, progress.Status(state="incomplete", reason=reason))
            return
        _finish(execution, run.run(checkpoint=maintenance.diagnosis_checkpoint))
    except maintenance.MaintenancePause as exc:
        # Leave the same task, generation and checkpoints for the normal queue pickup.
        failure = exc
        return
    except IdentityError as exc:
        failure = exc
        with session_scope() as session:
            task = session.get(DiagnosisTask, execution.task_id, with_for_update=True)
            if (
                task
                and task.state == "running"
                and task.execution_generation == execution.generation
                and task.execution_lease == execution.lease
            ):
                _record_access_change(session, task, exc)
    except OperationalError as exc:
        # The durable graph and the database queue can be picked up after a connection failure.
        failure = exc
        raise
    except Exception as exc:
        failure = exc
        with session_scope() as session:
            task = session.get(DiagnosisTask, execution.task_id, with_for_update=True)
            if (
                task
                and task.state == "running"
                and task.execution_generation == execution.generation
                and task.execution_lease == execution.lease
            ):
                progress.append(
                    session, task, progress.Status(state="incomplete", reason="temporary_failure")
                )
    finally:
        technical_logs.log_event(
            "worker",
            "operation",
            phase="diagnosis",
            task_id=execution.task_id,
            error=failure,
            elapsed_ms=round((perf_counter() - started) * 1000),
        )


def run_next() -> bool:
    """Consume one committed diagnosis under a database-wide execution slot."""
    with maintenance.writer("diagnosis:claim") as operation:
        if operation is None:
            return False
        with session_scope() as lease:
            if (claim := _claim(lease)) is None:
                return False
            maintenance.label_work(operation, f"diagnosis:{claim.task_id}")
            _perform(claim)
            return True


def expire_attempts() -> None:
    PostgresLedger().expire_pending()
    ledger = table(
        "model_call_ledger",
        column("task_or_batch_id", Text),
        column("scope", Text),
        column("status", Text),
    )
    with session_scope() as session:
        affected = session.scalars(
            select(DiagnosisTask)
            .where(
                DiagnosisTask.state == "paused",
                DiagnosisTask.progress["reason"].astext == "in_flight",
                select(ledger.c.task_or_batch_id)
                .where(
                    ledger.c.scope == "diagnosis",
                    ledger.c.status == "unknown",
                    ledger.c.task_or_batch_id == cast(DiagnosisTask.id, Text),
                )
                .exists(),
            )
            .with_for_update(skip_locked=True)
        )
        for task in affected:
            progress.append(
                session, task, progress.Status(state="paused", reason="unknown_receipt")
            )
