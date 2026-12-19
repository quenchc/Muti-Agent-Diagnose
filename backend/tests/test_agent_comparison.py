import pytest

from app.modules.diagnosis.execution_types import CatalogCall
from app.modules.evaluation.aggregation import comparison_summary
from tools.b8 import evaluate, schedule


def test_complete_same_key_does_not_generate_coordination():
    row = evaluate("D01", 1, "C")
    observed = row["result"]
    assert observed["reuse"] and observed["coverage"] == "25/25"
    assert sum(t["tool"] == "mapping" for t in row["trace"]) == 1
    assert observed["requests"] == [] and observed["board"]["messages"] == []
    assert not observed["manual"]
    assert row["metrics"]["coverage"] == 1
    assert evaluate("D02", 1, "C")["result"]["requests"] == ["coverage"]


def test_missing_reviewer_blocks_reuse_after_checkpoint():
    row = evaluate("D07", 1, "C")
    observed = row["result"]
    assert observed["manual"] and not observed["reuse"]
    assert not observed["fit"]["candidates"]["bi"]["direct_reuse"]
    assert observed["board"]["plans"][0]["manual_review"]
    assert any("必审负责人" in gap for gap in observed["gaps"])
    assert row["metrics"]["coverage"] == 1


def test_counterbalanced_runs():
    runs = list(schedule(4))
    assert len(set(runs)) == len(runs) == 160
    for case in ("D01", "D10"):
        modes = [m for c, _, m in runs if c == case]
        assert set(modes[::4]) == {"A", "B", "B+", "C"}


@pytest.mark.parametrize("mode", ["A", "B", "B+", "C"])
def test_partial_coverage_is_not_approval(mode):
    row = evaluate("D10", 1, mode)
    assert row["state"] == "ok"
    assert row["cost_cny"] == row["attempts"] == 0
    assert row["trace"]
    if mode != "B":
        assert "mapping" in [t["tool"] for t in row["trace"]]
    if mode in ("A", "C"):
        assert row["metrics"]["coverage"] == 1
        assert row["result"]["roles"] == ["architecture_reviewer"]
        assert not row["result"]["reuse"]
        assert row["result"]["coverage"] == "23/25"
        assert row["result"]["revised"]
    if mode == "C":
        assert row["result"]["timeline"]


def test_missing_denominator_and_failed_runs(monkeypatch):
    from tools import b8

    def fail(req, invoke):
        invoke("assets", CatalogCall())
        raise RuntimeError("private")

    monkeypatch.setitem(b8.ADAPTERS, "A", fail)
    row = evaluate("D01", 1, "A")
    assert row["state"] == "failed" and "private" not in str(row)
    stats = comparison_summary([row])
    assert stats["failures"] == stats["tools"] == 1
    assert stats["coverage"] == 0
    assert stats["dependency"] is None
    assert stats["invalid_requests"] is None


def test_evidence_is_scoped_and_scores_are_recomputed():
    from app.modules.evaluation.results import comparison_metrics

    row = evaluate("D04", 1, "C")
    assert row["metrics"]["coverage"] == 1
    trace = row["trace"]
    change = next(t for t in trace if t["tool"] == "mapping")
    change["result"]["scope"]["data_batch_id"] = "another"
    assert comparison_metrics("D04", row["result"], trace)["coverage"] == 0
    change["result"]["scope"]["data_batch_id"] = "DEV01"
    for item in trace:
        if item["expert"] == "solutions":
            item["result"]["evidence_refs"] = []
    assert comparison_metrics("D04", row["result"], trace)["coverage"] == 0


def test_tool_limit_preserves_failed_attempt(monkeypatch):
    from tools import b8

    def looping(req, invoke):
        for _ in range(9):
            invoke("assets", CatalogCall())

    monkeypatch.setitem(b8.ADAPTERS, "A", looping)
    row = evaluate("D01", 1, "A")
    assert row["state"] == "limited"
    assert len(row["trace"]) == 9 and "result" not in row["trace"][-1]


@pytest.mark.parametrize("case", ["D05", "D08", "D09"])
def test_tool_call_alone_is_not_correct_dependency(case):
    row = evaluate(case, 1, "C")
    assert row["metrics"]["coverage"] == row["metrics"]["dependency"] == 1
    assert not row["result"]["reuse"]
    assert evaluate(case, 1, "B+")["metrics"]["dependency"] == 0
