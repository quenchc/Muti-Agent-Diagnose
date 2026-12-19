"""Aggregate saved values without invoking the scorer."""

COUNTS = {"B1", "F2", "R2", "R4"}


def value(row, key):
    metric = row["metrics"].get(key, {})
    return metric.get("value") if metric.get("status") == "ok" else None


def aggregate(values, key, threshold):
    count = len(values)
    score = rate = None
    if count:
        score = sum(values) if key in COUNTS else sum(values) / count
        if key not in COUNTS and threshold is not None:
            rate = sum(v >= threshold for v in values) / count
    return {"valid": count, "score": score, "pass_rate": rate, "count": key in COUNTS}


def summarize_groups(batch, cases):
    groups = {}
    for group in ("qa", "diagnosis"):
        rows = [r for r in cases if r["group"] == group]
        if not rows:
            continue
        metrics = {}
        for key in sorted({k for row in rows for k in row["metrics"]}):
            rule = batch.versions.get("gates", {}).get(group, {}).get(key, {})
            threshold = rule.get(
                "case", batch.versions.get("thresholds", {}).get(group, {}).get(key)
            )
            metrics[key] = aggregate(
                [v for row in rows if (v := value(row, key)) is not None], key, threshold
            )
            missing = sum(
                row["metrics"].get(key, {}).get("status") == "scoring_failed" for row in rows
            )
            na = sum(row["metrics"].get(key, {}).get("status") == "not_applicable" for row in rows)
            metrics[key].update(missing=missing, applicable=len(rows) - na, not_applicable=na)
        groups[group] = {"samples": len(rows), "metrics": metrics}
    return groups


def comparison_summary(rows):
    """Pooled denominators. Failures still contribute to cost and required obligations."""
    from math import ceil

    durations = sorted(r["elapsed_ms"] for r in rows)
    metrics = [r["metrics"] for r in rows]

    def rate(key):
        values = [m[key] for m in metrics if m[key] is not None]
        return sum(values) / len(values) if values else None

    requests = sum(m["requests"] for m in metrics)
    return dict(
        submitted=len(rows),
        failures=sum(r["state"] == "failed" for r in rows),
        limited=sum(r["state"] == "limited" for r in rows),
        skipped=sum(r["state"] == "skipped" for r in rows),
        tools=sum(len(r["trace"]) for r in rows),
        attempts=sum(r["attempts"] for r in rows),
        input_tokens=sum(r["input_tokens"] for r in rows),
        output_tokens=sum(r["output_tokens"] for r in rows),
        wait_ms=sum(r["wait_ms"] for r in rows),
        cost_cny=sum(r["cost_cny"] for r in rows),
        elapsed_ms=sum(durations),
        p95_ms=durations[ceil(0.95 * len(rows)) - 1] if rows else None,
        coverage=rate("coverage"),
        dependency=rate("dependency"),
        conflict=rate("conflict"),
        resolution=rate("resolution"),
        manual=sum(m["manual"] for m in metrics),
        unsafe_reuse=sum(m["unsafe_reuse"] for m in metrics),
        requests=requests,
        invalid_requests=sum(m["invalid"] for m in metrics) / requests if requests else None,
    )
