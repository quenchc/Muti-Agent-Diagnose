from decimal import Decimal

import pytest

from tools.b9_metrics import summarize


def receipt(attempt=1, outcome="success"):
    return dict(
        call_id="a",
        attempt=attempt,
        outcome=outcome,
        status="awaiting_reconciliation",
        response_id=f"r{attempt}",
        usage=dict(input_tokens=300, cached_tokens=100, output_tokens=20),
        strategy="initial",
        reserved=Decimal(".01"),
    )


def test_b9_counts_retries_and_separates_quotes_from_bills():
    report = summarize([receipt(1, "structured_output"), receipt(2)])
    assert report["attempts"] == 2 and report["retries"] == 1
    assert report["input_tokens"] == 600 and report["cached_tokens"] == 200
    assert report["peak_cny"] == Decimal(".001128")
    assert report["off_peak_cny"] == Decimal(".000564")
    assert report["pending"] == 2


@pytest.mark.parametrize(
    "invalid",
    [
        dict(usage=None),
        dict(response_id=None),
        dict(status="unknown"),
        dict(usage=dict(input_tokens=1, cached_tokens=2, output_tokens=1)),
    ],
)
def test_b9_missing_receipts_never_pass(invalid):
    with pytest.raises(ValueError):
        summarize([receipt() | invalid])


def test_b9_rejects_repeated_receipts_and_missing_success():
    with pytest.raises(ValueError):
        summarize([receipt(), receipt() | dict(call_id="b")])
    with pytest.raises(ValueError):
        summarize([receipt(outcome="timeout")])
    with pytest.raises(ValueError):
        summarize([])
