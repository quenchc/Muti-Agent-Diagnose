"""Read-only development batch observations for AC-P9-19 and T-35."""

import argparse
import json
from collections import Counter
from math import ceil, isfinite
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

from app.database import session_scope


def _check(value):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        raise ValueError("Expected a finite, non-negative measurement")
    return value


def _distribution(samples):
    values = sorted(_check(value) for value in samples)
    n = len(values)
    if not n:
        return None
    return {
        "n": n,
        "p50": values[ceil(n * 0.5) - 1],
        "p95": values[ceil(n * 0.95) - 1],
        "max": values[-1],
    }


def summarize(
    *, qa_first_s=(), qa_total_s=(), diagnosis_s=(), page_s=(), ram_gb=None, vram_gb=None
):
    data = {
        "qa_first_s": _distribution(qa_first_s),
        "qa_total_s": _distribution(qa_total_s),
        "diagnosis_s": _distribution(diagnosis_s),
        "page_s": _distribution(page_s),
        "ram_gb": None if ram_gb is None else _check(ram_gb),
        "vram_gb": None if vram_gb is None else _check(vram_gb),
    }
    over = []
    for key, stat, limit in (
        ("qa_total_s", "p95", 30),
        ("diagnosis_s", "max", 1200),
        ("ram_gb", None, 14),
        ("vram_gb", None, 5.5),
    ):
        value = data[key]
        if value is not None and (value[stat] if stat else value) > limit:
            over.append(key)
    return {**data, "missing": [k for k, v in data.items() if v is None], "over_reference": over}


# Join to the evaluated business objects. BatchCase timestamps measure scoring.
SOURCES = """
    SELECT d.payload->'run'->>'group' AS kind,
           d.payload->'run'->>'state' AS state,
           d.payload->'run'->>'source_id' AS source_id
    FROM evaluation_batch_case c JOIN evaluation_case_detail d ON d.case_result_id=c.id
    WHERE c.batch_id=:batch
"""
USAGE = """
    SELECT scope,status,count(*) AS attempts,count(usage) AS receipts,
           sum((usage->>'input_tokens')::bigint)::bigint AS input_tokens,
           sum((usage->>'cached_tokens')::bigint)::bigint AS cached_tokens,
           sum((usage->>'output_tokens')::bigint)::bigint AS output_tokens,
           sum(actual) AS settled_amount, sum(reserved) AS reserved_amount
    FROM model_call_ledger
    WHERE (scope='evaluation' AND task_or_batch_id=:batch_text)
       OR (scope='question' AND call_id::text IN
           (SELECT source_id FROM sources WHERE kind='qa'))
       OR (scope='diagnosis' AND task_or_batch_id IN
           (SELECT t.id::text FROM diagnosis_task t JOIN sources s
            ON t.execution_report_version_id::text=s.source_id WHERE s.kind='diagnosis'))
    GROUP BY scope,status ORDER BY scope,status
"""


def completed_seconds(samples):
    return [
        duration.total_seconds()
        for state, duration in samples
        if state == "completed" and duration is not None
    ]


def report(session, batch, **observations):
    params = {"batch": batch, "batch_text": str(batch)}
    quality = session.scalar(
        text("""
        SELECT group_summary->'groups' FROM evaluation_batch
        WHERE id=:batch AND kind='development' AND state='ended' AND detail_purged_at IS NULL
    """),
        params,
    )
    if not quality:
        raise ValueError("Expected a completed development batch with retained detail")
    rows = session.execute(
        text(f"""
        WITH sources AS ({SOURCES})
        SELECT s.kind, s.state, r.created_at-t.created_at AS duration
        FROM sources s LEFT JOIN report_version r ON s.kind='diagnosis' AND r.id::text=s.source_id
        LEFT JOIN diagnosis_task t ON t.execution_report_version_id=r.id
    """),
        params,
    ).all()
    usage = session.execute(text(f"WITH sources AS ({SOURCES}) " + USAGE), params)
    diagnoses = [(row.state, row.duration) for row in rows if row.kind == "diagnosis"]
    return {
        "batch": str(batch),
        "cases": dict(Counter(row.kind for row in rows)),
        "diagnosis_states": dict(Counter(state for state, _ in diagnoses)),
        "quality": quality,
        "api": [dict(row) for row in usage.mappings()],
        "performance": summarize(
            diagnosis_s=completed_seconds(diagnoses),
            **observations,
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=UUID)
    parser.add_argument("--observations", type=Path)
    args = parser.parse_args()
    extra = (
        json.loads(args.observations.read_text(encoding="utf-8-sig")) if args.observations else {}
    )
    with session_scope() as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        print(
            json.dumps(
                report(session, args.batch, **extra), ensure_ascii=False, default=str, indent=2
            )
        )


if __name__ == "__main__":
    main()
