"""The scheduler mutex is transaction scoped. Remote work holds only a batch-local lock."""

import json
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select, text

from app.database import session_scope
from app.modules.evaluation import estimates, service
from app.modules.evaluation import gates as calibration
from app.modules.evaluation.adapters import question_snapshot, report_snapshot
from app.modules.evaluation.aggregation import summarize_groups
from app.modules.evaluation.benchmark_index import case_token
from app.modules.evaluation.corpus import require_replayable
from app.modules.evaluation.models import Batch, BatchCase, BenchmarkRelease, CaseDetail, Plan
from app.modules.evaluation.reviewer import ReviewBlocked, scheduled_job, version_manifest
from app.modules.identity import audit
from app.modules.identity.access import has_permission
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.models import budget
from app.modules.models.ledger import DispatchBlocked, quote_reservation
from app.modules.qa.models import Attempt, Question
from app.modules.qa.service import owned_session
from app.modules.resources import access
from app.modules.resources.models import ReportVersion

WAITING = 3


class Interrupted(Exception):
    """Dispatch authorization expired. Do not turn this into a metric failure."""


@dataclass(frozen=True)
class Job:
    batch_id: UUID
    actor_id: UUID
    case_id: UUID
    ticket: int
    release_id: UUID
    corpus_id: UUID
    item: dict
    spending_limit: Decimal
    metric: str | None = None
    repair_id: UUID | None = None
    snapshot: dict | None = None


def _lock(session):
    session.execute(select(func.pg_advisory_xact_lock(731148, 104)))


def _ticket(session):
    return session.scalar(text("SELECT nextval('evaluation_ticket')"))


def prepare(session, actor, release_id, system_version, items, *, spending_limit, code_commit=None):
    if not system_version.strip() or not spending_limit.is_finite() or spending_limit <= 0:
        raise invalid_input("请提供系统版本和有效的批次费用上限")
    release = session.get(BenchmarkRelease, release_id)
    if not release or not has_permission(session, actor, "start_evaluation"):
        raise not_found()
    watches = {row["case"]: row for row in release.watches}
    selected = {case_token(release_id, row["key"]) for row in items}
    if not selected or len(selected) != len(items) or not selected <= watches.keys():
        raise invalid_input("案例与冻结清单不匹配")
    if release.split == "acceptance" and (
        selected != watches.keys()
        or Counter(row["group"] for row in items) != {"qa": 60, "diagnosis": 30}
    ):
        raise invalid_input("独立验收须使用完整冻结清单")
    projects = sorted({p for token in selected for p in watches[token]["projects"]})
    require_replayable(session, actor, release.corpus_id, projects)
    plan = Plan(
        actor_id=actor,
        release_id=release_id,
        system_version=system_version.strip(),
        code_commit=code_commit,
        spending_limit=spending_limit,
        items=items,
        projects=projects,
    )
    session.add(plan)
    session.flush()
    return plan.id


def check_source(session, actor, corpus_id, item, reading=False):
    source = UUID(item["source"])
    if item["group"] == "qa":
        attempt = session.get(Attempt, source)
        if attempt is None or attempt.state == "running":
            raise not_found()
        question = session.get(Question, attempt.question_id)
        if not reading:
            owned_session(session, actor, question.session_id)
        run = question_snapshot(attempt)
    else:
        report = session.get(ReportVersion, source)
        if report is None:
            raise not_found()
        service.readable_report(session, actor, access.scope_for(session, report))
        run = report_snapshot(report)
    if run.corpus_id != corpus_id or run.source_id != source:
        raise not_found()
    if reading:
        service.check_evidence(session, actor, run)
    else:
        service._check_access(session, actor, run)


def _access(session, actor, plan, *, check_items=True):
    if not plan or actor != plan.actor_id:
        raise not_found()
    release = session.get(BenchmarkRelease, plan.release_id)
    require_replayable(session, actor, release.corpus_id, plan.projects)
    if check_items:
        for item in plan.items:
            check_source(session, actor, release.corpus_id, item)
    return release


def _budget_reason(session, batch):
    month = budget.month_now(session)
    limit = budget._dispatch_limit(session, month, budget.monthly_limit(session, month))
    actual, reserved, _, _ = budget._totals(session, budget.LEDGER.c.month == month)
    try:
        _, minimum = quote_reservation(
            session.connection().connection.driver_connection,
            session.scalar(select(func.clock_timestamp())),
            *(batch.blocked_ceiling or (1, 1)),
        )
    except DispatchBlocked as exc:
        return str(exc)
    if actual + reserved + minimum > limit:
        return "monthly_budget_exceeded"
    spent, held, _, _ = budget._totals(
        session,
        budget.LEDGER.c.scope == "evaluation",
        budget.LEDGER.c.task_or_batch_id == str(batch.id),
    )
    if spent + held + minimum > Decimal(batch.versions["spending_limit"]):
        return "task_budget_exceeded"
    return None


def _reason(session, batch):
    if batch.kind == "independent" and not batch.versions.get("gate_id"):
        return "thresholds_unconfirmed"
    if not has_permission(session, batch.actor_id, "start_evaluation"):
        return "permission_revoked"
    try:
        _access(session, batch.actor_id, session.get(Plan, batch.plan_id), check_items=False)
    except IdentityError:
        return "source_access"
    return _budget_reason(session, batch)


def _pause(session, batch, reason):
    batch.state = "paused"
    batch.pause_reason = reason
    audit.record(session, None, "evaluation.pause", "evaluation_batch", batch.id, reason)
    session.flush()


def _advance(session):
    active = session.scalars(
        select(Batch)
        .where(Batch.plan_id.is_not(None), Batch.state.in_(("running", "queued")))
        .order_by(Batch.ticket)
    ).all()
    for batch in active:
        reason = _reason(session, batch)
        if reason:
            _pause(session, batch, reason)
            continue
        batch.state = "running"
        session.flush()
        return batch
    return None


def revoke(session, actor):
    _lock(session)
    for batch in session.scalars(
        select(Batch).where(Batch.actor_id == actor, Batch.state.in_(("running", "queued")))
    ).all():
        _pause(session, batch, "permission_revoked")
    _advance(session)


def view(batch):
    return {
        "id": batch.id,
        "state": batch.state,
        "ticket": batch.ticket,
        "reason": batch.pause_reason,
        "plan_id": batch.plan_id,
        "system_version": batch.versions["system"],
    }


def _enqueue(session, batch):
    current = _advance(session)
    count = session.scalar(
        select(func.count())
        .select_from(Batch)
        .where(Batch.plan_id.is_not(None), Batch.state == "queued")
    )
    if current and count >= WAITING:
        raise IdentityError("queue_full", "评测等待队列已满，请稍后重新提交", 409)
    batch.ticket = _ticket(session)
    batch.state = "queued" if current else "running"
    batch.pause_reason = None


def _selection(plan, release, group, case_keys):
    if release.split != "development" and (group is not None or case_keys is not None):
        raise invalid_input("独立验收须使用完整冻结清单")
    keys = set(case_keys or [])
    items = [
        item
        for item in plan.items
        if (group is None or item["group"] == group) and (case_keys is None or item["key"] in keys)
    ]
    if not items or (case_keys is not None and len(items) != len(case_keys)):
        raise invalid_input("请选择当前集合内不重复的案例")
    return items


def preview(session, actor, plan_id, request_id, group=None, case_keys=None):
    _lock(session)
    plan = session.get(Plan, plan_id)
    release = _access(session, actor, plan)
    items = _selection(plan, release, group, case_keys)
    scorer = json.loads(json.dumps(version_manifest()))
    gate = calibration.latest(session, actor, scorer) if release.split == "acceptance" else None
    estimate = estimates.calculate(session, actor, plan, scorer, _access, items)
    if gate:
        estimate["gate_id"] = str(gate.id)
    estimate["selection"] = [i["key"] for i in items]
    return estimates.issue(session, actor, plan, request_id, scorer, estimate)


def submit(session, actor, plan_id, request_id, preview_id, group=None, case_keys=None):
    _lock(session)
    plan = session.get(Plan, plan_id)
    release = _access(session, actor, plan)
    items = _selection(plan, release, group, case_keys)
    prior = session.scalar(
        select(Batch).where(Batch.actor_id == actor, Batch.request_id == request_id)
    )
    if prior:
        if (
            prior.plan_id != plan_id
            or prior.versions.get("group") != group
            or prior.versions.get("estimate", {}).get("selection") != [i["key"] for i in items]
        ):
            raise invalid_input("提交标识已用于另一批次")
        return view(prior)
    scorer = json.loads(json.dumps(version_manifest()))
    gate = calibration.latest(session, actor, scorer) if release.split == "acceptance" else None
    current = estimates.calculate(session, actor, plan, scorer, _access, items)
    if gate:
        current["gate_id"] = str(gate.id)
    current["selection"] = [i["key"] for i in items]
    reviewed = estimates.check(session, actor, plan, request_id, preview_id, scorer, current)
    if reviewed["review_required"]:
        return reviewed
    batch = Batch(
        actor_id=actor,
        plan_id=plan_id,
        request_id=request_id,
        kind="independent" if release.split == "acceptance" else "development",
        versions={
            "system": plan.system_version,
            "commit": plan.code_commit,
            **(
                {
                    "gate_id": str(gate.id),
                    "gates": gate.config["rules"],
                    "diagnostic": gate.config["diagnostic"],
                }
                if gate
                else {}
            ),
            "spending_limit": str(plan.spending_limit),
            "manifest": release.manifest_hash,
            "release": str(release.id),
            "corpus": str(release.corpus_id),
            "scorer": scorer,
            "estimate": reviewed["estimate"],
            "group": group,
            "subset": len(items) < len(release.watches),
        },
    )
    if reason := _budget_reason(session, batch):
        batch.state = "paused"
        batch.pause_reason = reason
        batch.ticket = _ticket(session)
    else:
        _enqueue(session, batch)
    session.add(batch)
    session.flush()
    for index, item in enumerate(plan.items):
        if item not in items:
            continue
        if item["group"] == "diagnosis":
            session.execute(
                text("""
                INSERT INTO evaluation_version_reference(batch_id,report_version_id)
                SELECT :batch,id FROM report_version WHERE id=:source
            """),
                {"batch": batch.id, "source": UUID(item["source"])},
            )
        session.add(
            BatchCase(
                batch_id=batch.id,
                case_key=item["key"],
                case_version=release.manifest_hash,
                ordinal=index,
                metric_results={},
            )
        )
    audit.record(
        session,
        actor,
        "evaluation.submit",
        "evaluation_batch",
        batch.id,
        "提交评测",
        after={"state": batch.state},
    )
    return view(batch)


def resume(session, actor, batch_id, ticket):
    _lock(session)
    batch = session.get(Batch, batch_id)
    if not batch or batch.actor_id != actor:
        raise not_found()
    _access(session, actor, session.get(Plan, batch.plan_id))
    if batch.state != "paused" or batch.ticket != ticket:
        return view(batch)
    if reason := _budget_reason(session, batch):
        raise IdentityError(reason, "请先核实当前单价和可用额度", 409)
    _enqueue(session, batch)
    batch.blocked_ceiling = None
    audit.record(
        session, actor, "evaluation.resume", "evaluation_batch", batch.id, "原发起人手动恢复评测"
    )
    return view(batch)


def repair(session, actor, batch_id, case_id, metric, request_id):
    _lock(session)
    batch = session.get(Batch, batch_id, with_for_update=True)
    row = session.get(BatchCase, case_id)
    if not batch or batch.actor_id != actor or not row or row.batch_id != batch_id:
        raise not_found()
    _access(session, actor, session.get(Plan, batch.plan_id))
    info = batch.group_summary
    requests = info.get("repair_requests", {})
    target = {"case": str(case_id), "metric": metric}
    if str(request_id) in requests:
        if requests[str(request_id)] != target:
            raise invalid_input("补评请求标识已用于其他案例或指标")
        return view(batch)
    if (
        batch.state != "ended"
        or row.metric_results.get(metric, {}).get("status") != "scoring_failed"
    ):
        raise invalid_input("只能补评已结束批次的评分失败项")
    detail = session.get(CaseDetail, case_id)
    if (
        not detail
        or not detail.payload.get("run")
        or not detail.payload.get("reference")
        or not {"reference", "spans"} <= detail.payload["reference"].keys()
        or batch.versions["scorer"] != json.loads(json.dumps(version_manifest()))
    ):
        batch.group_summary = {**info, "blocked": "原始快照、基准或冻结评分配置不可用"}
        return {"blocked": batch.group_summary["blocked"]}
    _enqueue(session, batch)
    batch.ended_at = None
    row.finished_at = None
    batch.group_summary = {
        **info,
        "blocked": None,
        "repair": {"metric": metric, "id": str(request_id)},
        "repair_requests": {**requests, str(request_id): target},
    }
    audit.record(
        session,
        actor,
        "evaluation.repair",
        "evaluation_batch",
        batch.id,
        "仅补评缺失指标",
        after={"case": str(case_id), "metric": metric},
    )
    return view(batch)


def _finish(session, batch):
    plan = session.get(Plan, batch.plan_id)
    rows = session.scalars(select(BatchCase).where(BatchCase.batch_id == batch.id))
    cases = [
        {
            "id": r.id,
            "key": r.case_key,
            "group": plan.items[r.ordinal]["group"],
            "metrics": r.metric_results,
        }
        for r in rows
    ]
    batch.group_summary = {**batch.group_summary, "groups": summarize_groups(batch, cases)}
    if batch.kind == "independent":
        from app.modules.evaluation import human

        gates = batch.versions.get("gates", {})
        flow = batch.group_summary.get("workflow")
        if gates and not flow:
            flow = {"selected": human.sample(cases, gates), "expanded": {}, "candidates": {}}
        if flow:
            details = {
                str(d.case_result_id): d
                for d in session.scalars(
                    select(CaseDetail).where(
                        CaseDetail.case_result_id.in_([c["id"] for c in cases])
                    )
                )
            }
            human.update(batch, cases, details, flow)
        else:
            batch.pending_review = True
            batch.group_summary = {**batch.group_summary, "conclusion": "待冻结门槛"}
    batch.state = "ended"
    batch.ended_at = func.clock_timestamp()
    session.flush()
    _advance(session)


def _claim(worker):
    with session_scope() as session:
        _lock(session)
        batch = _advance(session)
        if not batch:
            return None
        if not worker.scalar(
            select(func.pg_try_advisory_xact_lock(func.hashtextextended(str(batch.id), 104)))
        ):
            return None
        row = session.scalar(
            select(BatchCase)
            .where(BatchCase.batch_id == batch.id, BatchCase.finished_at.is_(None))
            .order_by(BatchCase.ordinal)
            .limit(1)
        )
        if row is None:
            _finish(session, batch)
            return None
        plan = session.get(Plan, batch.plan_id)
        if batch.versions["scorer"] != json.loads(json.dumps(version_manifest())):
            _pause(session, batch, "configuration_changed")
            _advance(session)
            return None
        if row.started_at is None:
            row.started_at = func.clock_timestamp()
        retry = batch.group_summary.get("repair")
        snapshot = None
        if retry:
            detail = session.get(CaseDetail, row.id)
            if not detail or not detail.payload.get("reference"):
                _pause(session, batch, "input_unavailable")
                _advance(session)
                return None
            snapshot = detail.payload
        return Job(
            batch.id,
            batch.actor_id,
            row.id,
            batch.ticket,
            plan.release_id,
            UUID(batch.versions["corpus"]),
            plan.items[row.ordinal],
            Decimal(batch.versions["spending_limit"]),
            retry["metric"] if retry else None,
            UUID(retry["id"]) if retry else None,
            snapshot,
        )


def _guard(job):
    with session_scope() as session:
        _lock(session)
        batch = session.get(Batch, job.batch_id)
        if batch.state != "running" or batch.ticket != job.ticket:
            raise Interrupted()
        reason = _reason(session, batch)
        if reason:
            _pause(session, batch, reason)
            _advance(session)
    if reason:
        raise Interrupted()


def _complete(job, run, results, reference=None):
    if run.corpus_id != job.corpus_id or run.group != job.item["group"]:
        raise Interrupted("snapshot_mismatch")
    with session_scope() as session:
        _lock(session)
        batch = session.get(Batch, job.batch_id)
        row = session.get(BatchCase, job.case_id)
        if row.finished_at is not None:
            return
        row.finished_at = func.clock_timestamp()
        saved = {
            key: value.model_dump(mode="json", exclude={"details", "reason"})
            for key, value in results.items()
        }
        if job.metric:
            if (
                set(saved) != {job.metric}
                or row.metric_results[job.metric]["status"] != "scoring_failed"
            ):
                raise Interrupted()
            detail = session.get(CaseDetail, row.id)
            original = detail.payload
            history = [
                *original.get("repairs", []),
                {
                    "id": str(job.repair_id),
                    "metric": job.metric,
                    "prior": row.metric_results[job.metric],
                    "reason": original["reasons"].get(job.metric),
                    "details": original["details"].get(job.metric),
                },
            ]
            reasons = dict(original["reasons"])
            reasons.pop(job.metric, None)
            if results[job.metric].reason:
                reasons[job.metric] = results[job.metric].reason
            detail.payload = {
                **original,
                "reasons": reasons,
                "repairs": history,
                "details": {**original["details"], job.metric: results[job.metric].details},
            }
            row.metric_results = {**row.metric_results, **saved}
            batch.group_summary = {**batch.group_summary, "repair": None}
        else:
            row.metric_results = saved
            session.add(
                CaseDetail(
                    case_result_id=row.id,
                    payload={
                        "reference": reference,
                        "reasons": {k: v.reason for k, v in results.items() if v.reason},
                        "run": run.model_dump(mode="json"),
                        "details": {key: value.details for key, value in results.items()},
                    },
                )
            )
        session.flush()
        remaining = session.scalar(
            select(BatchCase.id)
            .where(BatchCase.batch_id == batch.id, BatchCase.finished_at.is_(None))
            .limit(1)
        )
        if not remaining and batch.state == "running" and batch.ticket == job.ticket:
            _finish(session, batch)


def run_next(evaluate):
    with session_scope() as worker:
        job = _claim(worker)
        if job is None:
            return False
        context = scheduled_job.set(job)
        try:
            _complete(job, *evaluate(job, lambda: _guard(job)))
        except (
            Interrupted,
            IdentityError,
            DispatchBlocked,
            ReviewBlocked,
            OSError,
            ValueError,
        ) as error:
            with session_scope() as session:
                _lock(session)
                batch = session.get(Batch, job.batch_id)
                if batch.state == "running" and batch.ticket == job.ticket:
                    reason = (
                        "source_access" if isinstance(error, IdentityError) else "input_unavailable"
                    )
                    if isinstance(error, (DispatchBlocked, ReviewBlocked)):
                        reason = str(error).split(":")[0]
                        blocked = error.__cause__ if isinstance(error, ReviewBlocked) else error
                        if isinstance(blocked, DispatchBlocked) and blocked.ceilings:
                            batch.blocked_ceiling = list(blocked.ceilings)
                    _pause(session, batch, reason)
                    _advance(session)
        finally:
            scheduled_job.reset(context)
        return True
