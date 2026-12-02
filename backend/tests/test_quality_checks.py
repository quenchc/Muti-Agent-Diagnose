from collections import Counter

import pytest


def row(no, project="a", **values):
    from app.modules.assets.quality_checks import QualityRow

    return QualityRow(str(no), project, no, no + 1, values)


def test_required_uses_declared_placeholders_and_condition():
    from app.modules.assets.quality_checks import Required, evaluate

    data = [
        row(1, state="done", finish=None),
        row(2, state="open", finish=None),
        row(3, state="done", finish=""),
        row(4, state="done", finish="  "),
        row(5, state="done", finish="未知"),
    ]
    for tokens, abnormal in [((), 3), (("未知",), 4)]:
        result = evaluate(Required("finish", "state", ("done",), tokens), data)
        assert (result["applicable"], result["verifiable"], result["abnormal"]) == (4, 4, abnormal)


def test_rate_uses_verifiable_rows_and_distinguishes_empty_results():
    from app.modules.assets.quality_checks import Required, evaluate

    rule = Required("date")
    rows = [row(i, date=None) for i in range(4)] + [row(i, date="set") for i in range(4, 80)]
    rows += [row(i) for i in range(80, 100)]
    result = evaluate(rule, rows)
    assert tuple(
        result[k] for k in ("applicable", "verifiable", "unverifiable", "abnormal", "rate_percent")
    ) == (100, 80, 20, 4, 5)
    for data, state, percent in [
        ([], "no_applicable", None),
        ([row(1)], "no_verifiable", None),
        ([row(1, date="set")], "computed", 0),
    ]:
        outcome = evaluate(rule, data)
        assert (outcome["rate_status"], outcome["rate_percent"]) == (state, percent)


def test_duplicate_samples_are_paired_before_filling_and_scoped_by_key():
    from app.modules.assets.quality_checks import Unique, evaluate

    count = 0
    data = []
    for key, size in [("M01", 12), ("M02", 2), ("M03", 2)]:
        for _ in range(size):
            count += 1
            data.append(row(count, project_id="a", key=key))
    rule = Unique(("key",), ("project_id",))
    result = evaluate(rule, data + [row(30, "b", project_id="b", key="M01")])
    assert (result["duplicate_groups"], result["abnormal"], result["extra_occurrences"]) == (
        3,
        16,
        13,
    )
    assert Counter(item["values"]["key"] for item in result["samples"]) == {
        "M01": 6,
        "M02": 2,
        "M03": 2,
    }
    assert [item["row_ref"] for item in result["samples"]][:6] == ["1", "2", "13", "14", "15", "16"]
    six = evaluate(rule, [row(i, project_id="a", key=f"M{i // 2}") for i in range(12)])
    assert six["duplicate_groups"] == 6 and six["abnormal"] == 12 and len(six["samples"]) == 10


def test_required_samples_rotate_projects_and_ignore_preview_limits():
    from app.modules.assets.quality_checks import Required, evaluate

    data = [row(i, "a", project_id="a", finish=None) for i in range(18)]
    data += [row(i, "b", project_id="b", finish=None) for i in range(3)]
    data += [row(0, "c", project_id="c", finish=None)]
    data += [row(i, "c", project_id="c", finish="ok") for i in range(1, 79)]
    result = evaluate(Required("finish"), data)
    assert (result["abnormal"], result["verifiable"], result["rate_percent"]) == (22, 100, 22)
    assert [item["project_code"] for item in result["samples"]][:3] == ["a", "b", "c"]
    assert Counter(item["project_code"] for item in result["samples"]) == {"a": 6, "b": 3, "c": 1}
    assert evaluate(Required("finish"), list(reversed(data))) == result


def test_link_uses_same_project_and_unreadable_target_is_unverifiable():
    from app.modules.assets.quality_checks import Link, Target, evaluate

    rule = Link(("batch",), "production_batch", ("batch",))
    targets = Target([row(1, "b", batch="B01"), row(1, "a", batch="B02")], {"a", "b"})
    result = evaluate(
        rule,
        [
            row(2, "a", batch="B01"),
            row(3, "a", batch="B02"),
            row(4, "c", batch="B01"),
            row(5, "a", batch=None),
        ],
        target=targets,
    )
    assert (result["abnormal"], result["verifiable"], result["unverifiable"]) == (1, 2, 2)
    assert result["samples"][0]["row_ref"] == "2"


def test_state_dictionary_keeps_mapping_gap_separate_from_invalid_and_unknown():
    from app.modules.assets.quality_checks import State, evaluate

    rule = State("state", "system", "dictionary-1", {"RD": {"待客户确认": None, "已完成": "done"}})
    result = evaluate(
        rule,
        [
            row(1, state="待客户确认", system="RD"),
            row(2, state="非法", system="RD"),
            row(3, state="非法", system="OTHER"),
            row(4, state="已完成", system="RD"),
        ],
    )
    assert (result["mapping_gaps"], result["abnormal"], result["unverifiable"]) == (1, 1, 1)
    assert result["samples"][0]["row_ref"] == "2"
    assert result["dictionary_version"] == "dictionary-1"
    assert {item["code"] for item in result["guidance"]} == {
        "source_invalid",
        "mapping_gap",
        "dictionary_unavailable",
    }


def test_deadline_is_enforced_without_partial_success(monkeypatch):
    from app.modules.assets import quality_checks as checks

    monkeypatch.setattr(checks, "monotonic", lambda: 10)
    with pytest.raises(checks.CheckLimit):
        checks.evaluate(checks.Required("date"), [row(1, date="ok")], deadline=9)


def test_hidden_unique_key_isolated_to_its_known_project_scope():
    from app.modules.assets.quality_checks import evaluate
    from app.modules.assets.quality_rules import RULES

    rule = RULES["research_task"]["unique"]
    result = evaluate(
        rule,
        [
            row(1, "a", project_id="a"),
            row(2, "b", project_id="b", task_no="R01"),
            row(3, "b", project_id="b", task_no="R02"),
        ],
    )
    assert (result["verifiable"], result["unverifiable"], result["rate_percent"]) == (2, 1, 0)
