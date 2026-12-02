from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import date
from itertools import takewhile

from app.modules.assets.delivery_models import (
    BusinessPeriod,
    DeliveryEvent,
    DeliveryRecord,
    GroupBy,
    ProjectDelivery,
    SourceMetric,
)

DEFINITION = {
    "period_basis": "effective_due_date",
    "as_of": "period_end",
    "denominator_basis": "due",
    "due_date_basis": "effective_commitment",
    "completion_date_basis": "actual_completion_date",
    "numerator": "本期应交且截至有效到期日已实际完成的交付项数。",
    "denominator": "本期有效到期且到期时仍应履行的交付项数，含逾期未交。",
    "due_date_source": "首次正式承诺及到期前获批的改期记录。",
    "completion_date_source": "交付明细的实际完成日。",
}


def _overlap(left: BusinessPeriod, right: BusinessPeriod) -> BusinessPeriod | None:
    start, end = max(left.start, right.start), min(left.end, right.end)
    if start <= end:
        return BusinessPeriod(start=start, end=end)
    return None


def _union(periods: Iterable[BusinessPeriod]) -> list[BusinessPeriod]:
    merged: list[BusinessPeriod] = []
    for period in sorted(periods, key=lambda item: item.start):
        if merged and period.start.toordinal() <= merged[-1].end.toordinal() + 1:
            previous = merged[-1]
            merged[-1] = BusinessPeriod(start=previous.start, end=max(previous.end, period.end))
        else:
            merged.append(period)
    return merged


def _gaps(period: BusinessPeriod, covered: Iterable[BusinessPeriod]) -> list[BusinessPeriod]:
    cursor, end = period.start.toordinal(), period.end.toordinal()
    gaps = []
    for window in _union(covered):
        overlap = _overlap(period, window)
        if overlap is None:
            continue
        start = overlap.start.toordinal()
        if cursor < start:
            gaps.append(
                BusinessPeriod(start=date.fromordinal(cursor), end=date.fromordinal(start - 1))
            )
        cursor = overlap.end.toordinal() + 1
    if cursor <= end:
        gaps.append(BusinessPeriod(start=date.fromordinal(cursor), end=period.end))
    return gaps


def _coverage(project: ProjectDelivery, period: BusinessPeriod, snapshot_date: date):
    verified, disputed, evidence = [], [], []
    for statement in project.coverage:
        overlap = _overlap(statement.period, period)
        if overlap is None:
            continue
        evidence.append(statement)
        if statement.status == "disputed":
            disputed.append(overlap)
        else:
            end = min(overlap.end, statement.source_as_of, snapshot_date)
            if overlap.start <= end:
                verified.append(BusinessPeriod(start=overlap.start, end=end))
    usable = [segment for window in _union(verified) for segment in _gaps(window, disputed)]
    return usable, evidence


def commitment_at(
    record: DeliveryRecord, cutoff: date
) -> tuple[date | None, DeliveryEvent | None, bool]:
    due = record.first_commitment_date
    if due is None:
        return None, None, True
    known = list(takewhile(lambda event: event.approved_on <= cutoff, record.history))
    cancellation = min(
        (
            event
            for event in known
            if event.cancellation_effective_date is not None
            and event.cancellation_effective_date <= cutoff
        ),
        key=lambda event: event.cancellation_effective_date,
        default=None,
    )
    cancelled_on = cancellation.cancellation_effective_date if cancellation else None
    for event in known:
        if event.event_type != "reschedule" or event.approved_on >= due:
            continue
        if cancelled_on is not None and event.approved_on >= cancelled_on:
            continue
        if event.previous_due_date != due:
            return None, cancellation, False
        assert event.new_due_date is not None
        due = event.new_due_date
    return due, cancellation, True


def _classify(
    record: DeliveryRecord, period: BusinessPeriod
) -> tuple[str, DeliveryEvent | None] | None:
    due, cancellation, resolved = commitment_at(record, period.end)
    if not resolved:
        return "unresolved", None
    if due is None:
        return "missing_plan", None
    cancelled_on = cancellation.cancellation_effective_date if cancellation else None
    if not period.start <= due <= period.end:
        return None
    if cancelled_on is not None and cancelled_on < due:
        return "cancelled", cancellation
    if record.status == "已取消" and all(event.event_type != "cancel" for event in record.history):
        return "unresolved", None
    if record.actual_completion_date is not None:
        return ("on_time" if record.actual_completion_date <= due else "not_on_time"), None
    if record.status == "已完成":
        return "unresolved_timeliness", None
    return "not_on_time", None


def _percentage(numerator: int, denominator: int) -> float | None:
    return round(100 * numerator / denominator, 1) if denominator else None


def _totals(outcomes: Counter) -> dict:
    on_time = outcomes["on_time"]
    unresolved_timeliness = outcomes["unresolved_timeliness"]
    due = on_time + outcomes["not_on_time"] + unresolved_timeliness
    missing_plan = outcomes["missing_plan"]
    unresolved = missing_plan + outcomes["unresolved"] + unresolved_timeliness
    message = None
    if due == 0:
        message = "无可计算比例"
    elif unresolved_timeliness:
        message = "完成日期待核实"
    elif unresolved:
        message = "部分统计"
    return {
        "on_time": on_time,
        "due": due,
        "rate_percent": None if unresolved_timeliness else _percentage(on_time, due),
        "cancelled_before_due": outcomes["cancelled"],
        "missing_plan": missing_plan,
        "unresolved_timeliness": unresolved_timeliness,
        "unresolved": unresolved,
        "partial": unresolved > 0,
        "message": message,
    }


def _measure(period: BusinessPeriod, projects: Mapping[str, ProjectDelivery], group_by: GroupBy):
    outcomes: Counter[str] = Counter()
    grouped: dict[str, Counter[str]] = defaultdict(Counter)
    cancellations = []
    for project_code, project in projects.items():
        for record in project.records:
            result = _classify(record, period)
            if result is None:
                continue
            outcome, event = result
            outcomes[outcome] += 1
            if group_by == "status":
                grouped[record.status][outcome] += 1
            if event is not None:
                cancellations.append(
                    {
                        "project_code": project_code,
                        "milestone_no": record.milestone_no,
                        "approved_on": event.approved_on,
                        "effective_on": event.cancellation_effective_date,
                        "decision_ref": event.decision_ref,
                    }
                )
    return {
        "period": period,
        "as_of": period.end,
        **_totals(outcomes),
        "status_groups": {status: _totals(items) for status, items in sorted(grouped.items())},
        "cancellation_evidence": cancellations,
    }


def _summarize(period, segments, projects, group_by):
    gaps = _gaps(period, segments)
    measured = [_measure(segment, projects, group_by) for segment in segments]
    state = "verified" if not gaps else "partial" if measured else "unverified"
    return {
        "coverage_state": state,
        "coverage_message": None if not gaps else "覆盖待核实",
        "full_period": measured[0] if not gaps else None,
        "segments": measured,
        "gaps": gaps,
    }


def _source_comparison(source: SourceMetric, requested: BusinessPeriod, full_period: dict | None):
    differences = [
        field
        for field in ("denominator_basis", "due_date_basis", "completion_date_basis")
        if getattr(source, field) != DEFINITION[field]
    ]
    if source.period != requested:
        differences.append("period")
    if source.as_of != requested.end:
        differences.append("as_of")
    if full_period is None or full_period["partial"]:
        differences.append("verified_scope")
    return {
        **source.model_dump(),
        "rate_percent": _percentage(source.on_time, source.denominator),
        "comparable": not differences,
        "differences": differences,
        "message": "来源口径或可核实范围不同，无法直接比较" if differences else None,
    }


def calculate(
    period: BusinessPeriod,
    snapshot_date: date,
    projects: Mapping[str, ProjectDelivery],
    group_by: GroupBy = "project",
) -> dict:
    combined = [period]
    summaries = {}
    for code, project in sorted(projects.items()):
        available, evidence = _coverage(project, period, snapshot_date)
        summary = _summarize(period, available, {code: project}, group_by)
        summaries[code] = {
            **summary,
            "coverage_evidence": evidence,
            "source_comparisons": [
                _source_comparison(source, period, summary["full_period"])
                for source in project.source_metrics
                if _overlap(source.period, period)
            ],
        }
        combined = _union(
            overlap
            for current in combined
            for segment in available
            if (overlap := _overlap(current, segment)) is not None
        )
    common = None
    if len(projects) > 1 and combined:
        common = {
            "project_codes": sorted(projects),
            **_summarize(period, combined, projects, group_by),
        }
    return {
        "period": period,
        "snapshot_date": snapshot_date,
        "group_by": group_by,
        "status_group_basis": "batch_snapshot_status" if group_by == "status" else None,
        "definition": DEFINITION.copy(),
        "projects": summaries,
        "common": common,
    }
