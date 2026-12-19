"""B9 development run. Quote both tariffs, never settle a bill from an estimate."""

from decimal import Decimal

SOURCE = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
PEAK = (Decimal(".04"), Decimal(2), Decimal(8))
OFF_PEAK = tuple(rate / 2 for rate in PEAK)


def summarize(rows):
    ids = set()
    calls = {}
    inputs = cached = outputs = 0
    for row in rows:
        rid = row["response_id"]
        usage = row["usage"]
        if (
            not rid
            or rid in ids
            or not usage
            or row["status"] not in {"awaiting_reconciliation", "settled"}
        ):
            raise ValueError("missing, repeated or unresolved receipt")
        ids.add(rid)
        values = [usage.get(key) for key in ("input_tokens", "cached_tokens", "output_tokens")]
        if any(type(v) is not int or v < 0 for v in values) or values[1] > values[0]:
            raise ValueError("invalid usage")
        inputs += values[0]
        cached += values[1]
        outputs += values[2]
        calls.setdefault(row["call_id"], []).append(row)
    if not calls:
        raise ValueError("no live attempts")
    for attempts in calls.values():
        attempts.sort(key=lambda r: r["attempt"])
        if (
            len(attempts) > 3
            or [r["attempt"] for r in attempts] != list(range(1, len(attempts) + 1))
            or attempts[-1]["outcome"] != "success"
            or not attempts[-1]["strategy"]
            or any(r["outcome"] == "success" for r in attempts[:-1])
        ):
            raise ValueError("incomplete decision or duplicate execution")

    def cost(rates):
        return (cached * rates[0] + (inputs - cached) * rates[1] + outputs * rates[2]) / 1_000_000

    return dict(
        attempts=len(rows),
        decisions=len(calls),
        retries=len(rows) - len(calls),
        input_tokens=inputs,
        cached_tokens=cached,
        output_tokens=outputs,
        reserved_cny=sum(r["reserved"] for r in rows),
        peak_cny=cost(PEAK),
        off_peak_cny=cost(OFF_PEAK),
        pending=sum(r["status"] != "settled" for r in rows),
    )
