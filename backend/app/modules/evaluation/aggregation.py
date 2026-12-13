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
