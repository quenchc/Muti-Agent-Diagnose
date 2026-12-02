from datetime import date

import pytest
from pydantic import ValidationError


def interval(start, end):
    from app.modules.assets.delivery_models import BusinessPeriod

    return BusinessPeriod(start=start, end=end)


def coverage(start, end, *, state="verified"):
    from app.modules.assets.delivery_models import CoverageStatement

    return CoverageStatement(
        period=interval(start, end),
        source_as_of=end,
        status=state,
        source_ref="Source delivery export, section 2",
        verified_by="publisher-01",
    )


def record(no, due, completion=None, *, history=()):
    from app.modules.assets.delivery_models import DeliveryRecord

    return DeliveryRecord(
        milestone_no=str(no),
        first_commitment_date=due,
        actual_completion_date=completion,
        status="已完成" if completion else "进行中",
        history=history,
    )


def sample(tag, due, numerator, denominator):
    return [
        record(f"{tag}-{index}", due, due if index < numerator else None)
        for index in range(denominator)
    ]


def stats(period, projects, batch_as_of="2026-12-31"):
    from app.modules.assets.delivery import calculate
    from app.modules.assets.delivery_models import ProjectDelivery

    return calculate(
        period,
        date.fromisoformat(batch_as_of),
        {
            code: ProjectDelivery(
                records=records, coverage=statements, source_metrics=source_metrics
            )
            for code, (records, statements, source_metrics) in projects.items()
        },
    )


def counts(segment):
    return segment["on_time"], segment["due"], segment["rate_percent"]


def test_disjoint_common_coverage_has_separate_rates_and_no_full_period():
    request = interval("2026-10-01", "2026-10-31")
    evidence = [coverage("2026-10-01", "2026-10-10"), coverage("2026-10-21", "2026-10-31")]
    a_early = sample("a1", "2026-10-10", 3, 3)
    b_early = sample("b1", "2026-10-08", 1, 2)
    a_late = sample("a2", "2026-10-31", 4, 8)
    b_late = sample("b2", "2026-10-26", 2, 2)
    output = stats(
        request, {"A": (a_early + a_late, evidence, []), "B": (b_early + b_late, evidence, [])}
    )
    common = output["common"]
    assert [counts(segment) for segment in common["segments"]] == [(4, 5, 80), (6, 10, 60)]
    assert [segment["as_of"] for segment in common["segments"]] == [
        date(2026, 10, 10),
        date(2026, 10, 31),
    ]
    assert common["full_period"] is None
    assert common["gaps"] == [interval("2026-10-11", "2026-10-20")]
    assert common["project_codes"] == ["A", "B"]
    empty_first = stats(request, {"A": (a_late, evidence, []), "B": (b_late, evidence, [])})[
        "common"
    ]
    assert [counts(segment) for segment in empty_first["segments"]] == [(0, 0, None), (6, 10, 60)]
    assert empty_first["segments"][0]["message"] == "无可计算比例"


def test_common_period_recomputes_and_weights_counts_per_project():
    start, october, november = "2026-10-15", "2026-10-31", "2026-11-14"
    full, short = coverage(start, november), coverage(start, october)
    a = sample("a", october, 8, 10) + sample("nov", november, 2, 2)
    b = sample("b", october, 2, 5)
    result = stats(interval(start, november), {"A": (a, [full], []), "B": (b, [short], [])})
    assert counts(result["projects"]["A"]["full_period"]) == (10, 12, 83.3)
    assert result["projects"]["B"]["full_period"] is None
    assert result["projects"]["B"]["gaps"] == [interval("2026-11-01", november)]
    common = result["common"]["segments"][0]
    assert counts(common) == (10, 15, 66.7)
    assert common["as_of"] == date(2026, 10, 31)

    result = stats(
        interval(start, november),
        {
            "A": (a, [short], []),
            "B": (b, [coverage("2026-11-01", november)], []),
        },
    )
    assert result["common"] is None
    result = stats(interval(start, november), {"A": ([], [full], []), "B": ([], [short], [])})
    assert counts(result["common"]["segments"][0]) == (0, 0, None)


def test_coverage_requires_scoped_evidence_and_blocks_known_omissions():
    start, end = "2026-10-15", "2026-11-14"
    request = interval(start, end)
    short = coverage(start, "2026-10-31")
    records = sample("a", "2026-10-31", 8, 10)
    result = stats(request, {"P017": (records, [], []), "P018": ([], [short], [])})
    assert result["projects"]["P017"]["segments"] == []
    assert result["projects"]["P017"]["gaps"] == [request]
    assert result["projects"]["P017"]["coverage_state"] == "unverified"

    with_omission = [short, coverage("2026-10-20", "2026-10-22", state="disputed")]
    project = stats(request, {"P017": (records, with_omission, [])})["projects"]["P017"]
    assert project["gaps"] == [interval("2026-10-20", "2026-10-22"), interval("2026-11-01", end)]
    assert counts(project["segments"][1]) == (8, 10, 80)
    assert project["coverage_evidence"][0].source_ref == short.source_ref


def test_complete_subperiod_is_reported_even_when_request_end_is_unverified():
    start, end = "2026-10-15", "2026-11-14"
    request = interval(start, end)
    short = coverage(start, "2026-10-31")
    records = sample("x", "2026-10-31", 8, 10)
    result = stats(request, {"A": (records, [short], [])})["projects"]["A"]
    assert counts(result["segments"][0]) == (8, 10, 80)
    assert result["full_period"] is None
    assert result["gaps"] == [interval("2026-11-01", end)]
    assert result["segments"][0]["as_of"] == date(2026, 10, 31)
    assert stats(request, {"A": (records, [], [])})["projects"]["A"]["segments"] == []
    empty = stats(request, {"A": ([], [short], [])})["projects"]["A"]["segments"][0]
    assert counts(empty) == (0, 0, None)
    assert empty["message"] == "无可计算比例"


def test_period_presets_and_inclusive_endpoints():
    from app.modules.assets.delivery_models import StatRequest

    def dates(period):
        return StatRequest(batch_id="batch-1", project_codes=["A"], period=period).business_period

    for preset, start, end in [
        ({"kind": "month", "year": 2028, "month": 2}, "2028-02-01", "2028-02-29"),
        ({"kind": "quarter", "year": 2026, "quarter": 4}, "2026-10-01", "2026-12-31"),
    ]:
        assert dates(preset) == dates({"kind": "custom", "start": start, "end": end})

    start, end = "2026-10-15", "2026-11-14"
    inputs = [
        record("outside", "2026-10-14"),
        record("start", start, start),
        record("end", end),
        record("outside2", "2026-11-15"),
    ]
    result = stats(interval(start, end), {"A": (inputs, [coverage(start, end)], [])})
    assert counts(result["projects"]["A"]["full_period"]) == (1, 2, 50)
    single = stats(interval(start, start), {"A": (inputs, [coverage(start, end)], [])})
    assert counts(single["projects"]["A"]["full_period"]) == (1, 1, 100)
    with pytest.raises(ValidationError, match="起始日期不能晚于结束日期"):
        dates({"kind": "custom", "start": end, "end": start})


def test_side_by_side_source_metric_reports_denominator_difference():
    from app.modules.assets.delivery_models import SourceMetric

    start, end = "2026-10-01", "2026-10-31"
    period = interval(start, end)
    metric = SourceMetric(
        system="RD",
        source_ref="RD delivery report, October",
        period=period,
        as_of=end,
        denominator_basis="completed",
        due_date_basis="effective_commitment",
        completion_date_basis="actual_completion_date",
        on_time=8,
        denominator=8,
    )
    result = stats(period, {"A": (sample("x", end, 8, 10), [coverage(start, end)], [metric])})
    project = result["projects"]["A"]
    assert counts(project["full_period"]) == (8, 10, 80)
    comparison = project["source_comparisons"][0]
    assert (comparison["on_time"], comparison["denominator"], comparison["rate_percent"]) == (
        8,
        8,
        100,
    )
    assert comparison["comparable"] is False
    assert comparison["differences"] == ["denominator_basis"]
    assert result["definition"]["period_basis"] == "effective_due_date"


def test_delivery_history_is_replayed_at_the_cutoff_and_missing_dates_stay_partial():
    from app.modules.assets.delivery_models import DeliveryEvent

    def move(approved, new_due, seq=1, previous="2026-11-30"):
        return DeliveryEvent(
            sequence_no=seq,
            event_type="reschedule",
            approved_on=approved,
            previous_due_date=previous,
            new_due_date=new_due,
            decision_ref=f"r-{seq}",
        )

    def cancel(effective):
        return DeliveryEvent(
            sequence_no=1,
            event_type="cancel",
            approved_on="2026-11-26",
            cancellation_effective_date=effective,
            decision_ref="c-1",
        )

    end = "2026-11-30"
    november, december = interval("2026-11-01", end), interval("2026-12-01", "2026-12-31")
    verified = [coverage("2026-11-01", "2026-12-31")]
    entries = [
        record("moved", end, "2026-12-05", history=[move("2026-11-25", "2026-12-05")]),
        record("late-move", end, "2026-12-05", history=[move("2026-12-01", "2026-12-05")]),
        record("cancel", end, history=[cancel("2026-11-28")]),
        record("late-cancel", end, history=[cancel("2026-12-01")]),
        record("due-day-move", end, history=[move(end, "2026-12-05")]),
    ]
    first = stats(november, {"A": (entries, verified, [])})["projects"]["A"]["full_period"]
    second = stats(december, {"A": (entries, verified, [])})["projects"]["A"]["full_period"]
    assert counts(first) == (0, 3, 0)
    assert first["cancelled_before_due"] == 1
    assert counts(second) == (1, 1, 100)

    unknown = [record(f"u{index}", None) for index in range(3)]
    full = sample("done", end, 8, 10) + unknown
    partial = stats(november, {"A": (full, verified, [])})["projects"]["A"]["full_period"]
    assert counts(partial) == (8, 10, 80)
    assert partial["unresolved"] == 3 and partial["partial"] is True
    no_due = stats(november, {"A": (unknown, verified, [])})["projects"]["A"]["full_period"]
    assert counts(no_due) == (0, 0, None)
    assert no_due["unresolved"] == 3 and no_due["message"] == "无可计算比例"


def test_formally_cancelled_delivery_keeps_its_due_period_after_later_amendment():
    from app.modules.assets.delivery_models import DeliveryEvent

    def changed(number, approval):
        return record(
            number,
            "2026-11-30",
            history=[
                DeliveryEvent(
                    sequence_no=1,
                    event_type="cancel",
                    approved_on="2026-11-01",
                    cancellation_effective_date="2026-11-10",
                    decision_ref="c-1",
                ),
                DeliveryEvent(
                    sequence_no=2,
                    event_type="reschedule",
                    approved_on=approval,
                    previous_due_date="2026-11-30",
                    new_due_date="2026-12-05",
                    decision_ref="r-2",
                ),
            ],
        )

    entries = [changed("move-while-open", "2026-11-05"), changed("move-after-cancel", "2026-11-20")]
    projects = {"A": (entries, [coverage("2026-11-01", "2026-12-31")], [])}
    for month, end, excluded in [
        ("11", "30", "move-after-cancel"),
        ("12", "31", "move-while-open"),
    ]:
        period = interval(f"2026-{month}-01", f"2026-{month}-{end}")
        value = stats(period, projects)["projects"]["A"]["full_period"]
        assert value["cancelled_before_due"] == 1
        assert value["cancellation_evidence"][0]["milestone_no"] == excluded


def test_missing_actual_completion_keeps_known_due_count_and_withholds_rate():
    from app.modules.assets.delivery_models import DeliveryRecord

    start, end = "2026-11-01", "2026-11-30"
    missing_actual = DeliveryRecord(
        milestone_no="M2",
        first_commitment_date=end,
        status="已完成",
    )
    projects = {"A": ([record("M1", end, end), missing_actual], [coverage(start, end)], [])}
    result = stats(interval(start, end), projects)["projects"]["A"]["full_period"]
    assert counts(result) == (1, 2, None)
    assert result["missing_plan"] == 0
    assert result["unresolved_timeliness"] == 1


def test_reschedule_cannot_make_a_new_commitment_effective_before_approval():
    from app.modules.assets.delivery_models import DeliveryEvent

    details = {
        "sequence_no": 1,
        "event_type": "reschedule",
        "approved_on": "2026-11-10",
        "previous_due_date": "2026-12-15",
        "decision_ref": "r-1",
    }
    with pytest.raises(ValidationError, match="新承诺日不能早于改期批准日"):
        DeliveryEvent(**details, new_due_date="2026-10-31")
    assert DeliveryEvent(**details, new_due_date="2026-11-12").new_due_date == date(2026, 11, 12)
