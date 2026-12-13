"""Reprice verified evaluation runs at the current reservation tariff."""

import json
from collections import Counter, defaultdict
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import delete, func, select, text

from app.modules.evaluation.models import CostPreview, Plan
from app.modules.identity.errors import IdentityError, not_found
from app.modules.models import budget
from app.modules.models.ledger import MODEL_ID

MIN_CASES = 5
RATES = ("peak_cached", "peak_uncached", "peak_output")


def money(amount):
    return format(amount.normalize(), "f")


def summarize(counts, runs, price):
    groups = {}
    low = high = Decimal(0)
    for group, count in counts.items():
        if not count:
            continue
        samples = [(key, cost) for kind, key, cost in runs if kind == group]
        distinct = len({key for key, _ in samples})
        missing = max(0, MIN_CASES - distinct)
        row = {
            "selected": count,
            "cases": distinct,
            "runs": len(samples),
            "missing": missing,
            "low": None,
            "high": None,
        }
        if price and not missing:
            costs = [amount for _, amount in samples]
            lower, upper = min(costs), max(costs)
            row.update(low=money(lower), high=money(upper))
            low += lower * count
            high += upper * count
        groups[group] = row
    available = bool(price) and all(row["missing"] == 0 for row in groups.values())
    return {
        "groups": groups,
        "price": price,
        "low": money(low) if available else None,
        "high": money(high) if available else None,
    }


def _price(session):
    prices = budget.PRICES
    now = session.scalar(select(func.clock_timestamp()))
    row = (
        session.execute(
            select(prices)
            .where(prices.c.model == MODEL_ID, prices.c.effective_from <= now)
            .order_by(prices.c.effective_from.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    if not row or (row.effective_until and row.effective_until <= now):
        return None
    return {
        "id": row.id,
        "model": row.model,
        "effective_from": row.effective_from.isoformat(),
        "source": row.source_url,
        **{field: money(row[field]) for field in RATES},
    }


def _tokens(usage):
    if not isinstance(usage, dict):
        return None
    total, cached, output = (
        usage.get(field) for field in ("input_tokens", "cached_tokens", "output_tokens")
    )
    if (
        not all(type(value) is int and value >= 0 for value in (total, cached, output))
        or cached > total
    ):
        return None
    return cached, total - cached, output


def _runs(session, actor, scorer, price, access):
    rows = session.execute(
        text("""
        SELECT b.plan_id,c.id,c.ordinal,c.case_key,c.metric_results,l.status,l.usage,p.model
        FROM evaluation_batch b
        JOIN evaluation_batch_case c ON c.batch_id=b.id
        JOIN model_call_ledger l ON l.evaluation_case_id=c.id
            AND l.scope='evaluation' AND l.task_or_batch_id=b.id::text
        JOIN model_price p ON p.id=l.price_id
        WHERE b.actor_id=:actor AND b.versions->'scorer'=CAST(:scorer AS jsonb)
          AND c.finished_at IS NOT NULL AND b.detail_purged_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM model_call_ledger other
             WHERE other.scope='evaluation' AND other.task_or_batch_id=b.id::text
               AND other.evaluation_case_id IS NULL)
    """),
        {"actor": actor, "scorer": scorer},
    ).all()
    allowed = {}
    totals = defaultdict(Decimal)
    invalid = set()
    rates = [Decimal(price[key]) for key in RATES] if price else []
    for row in rows:
        if row.plan_id not in allowed:
            plan = session.get(Plan, row.plan_id)
            try:
                access(session, actor, plan)
            except IdentityError:
                plan = None
            allowed[row.plan_id] = plan
        plan = allowed[row.plan_id]
        if plan is None or row.ordinal is None or row.ordinal >= len(plan.items):
            continue
        tokens = _tokens(row.usage)
        if (
            row.status != "settled"
            or row.model != MODEL_ID
            or tokens is None
            or not row.metric_results
            or any(
                metric.get("status") not in {"ok", "not_applicable"}
                for metric in row.metric_results.values()
            )
        ):
            invalid.add(row.id)
            continue
        key = (row.id, plan.items[row.ordinal]["group"], row.case_key)
        totals[key] += sum(rate * value for rate, value in zip(rates, tokens)) / Decimal(1_000_000)
    return [(group, key, cost) for (run, group, key), cost in totals.items() if run not in invalid]


def calculate(session, actor, plan, scorer, access, items):
    counts = Counter(item["group"] for item in items)
    price = _price(session)
    runs = _runs(session, actor, json.dumps(scorer), price, access)
    result = summarize(counts, runs, price)
    result["limit"] = money(plan.spending_limit)
    if budget.permissions(session, actor)["manage_budget"]:
        month = budget.month_now(session)
        limit = budget._dispatch_limit(session, month, budget.monthly_limit(session, month))
        spent, held, _, _ = budget._totals(session, budget.LEDGER.c.month == month)
        result["monthly_available"] = money(max(Decimal(0), limit - spent - held))
    return result


def issue(session, actor, plan, request_id, scorer, estimate):
    session.execute(
        delete(CostPreview).where(
            CostPreview.actor_id == actor,
            (CostPreview.request_id == request_id)
            | (CostPreview.created_at < func.now() - text("interval '1 day'")),
        )
    )
    preview = CostPreview(
        id=uuid4(),
        actor_id=actor,
        plan_id=plan.id,
        request_id=request_id,
        scorer=scorer,
        estimate=estimate,
    )
    session.add(preview)
    session.flush()
    return {"preview_id": preview.id, "estimate": estimate}


def needs_review(old, new):
    if (old["high"] is None) != (new["high"] is None):
        return True
    if old["high"] is not None and new["high"] is not None:
        return Decimal(new["high"]) > Decimal(old["high"])
    if (old["price"] is None) != (new["price"] is None):
        return True
    return any(
        row["missing"] > old["groups"][group]["missing"] for group, row in new["groups"].items()
    )


def check(session, actor, plan, request_id, preview_id, scorer, current):
    preview = session.scalar(
        select(CostPreview).where(
            CostPreview.actor_id == actor,
            CostPreview.request_id == request_id,
            CostPreview.plan_id == plan.id,
        )
    )
    if (
        preview is None
        or preview.estimate.get("selection") != current.get("selection")
        or preview.estimate["groups"].keys() != current["groups"].keys()
    ):
        raise not_found()
    old = preview.estimate
    if (
        old.get("gate_id") != current.get("gate_id")
        or preview.scorer != scorer
        or needs_review(old, current)
    ):
        return {"review_required": True, **issue(session, actor, plan, request_id, scorer, current)}
    if preview.id != preview_id:
        visible = dict(old)
        if "monthly_available" not in current:
            visible.pop("monthly_available", None)
        return {"review_required": True, "preview_id": preview.id, "estimate": visible}
    session.delete(preview)
    return {"review_required": False, "estimate": old}


def charges(session, batch_id):
    ledger = budget.LEDGER.c
    actual, reserved, pending, _ = budget._totals(
        session, ledger.scope == "evaluation", ledger.task_or_batch_id == str(batch_id)
    )
    return {"actual": money(actual), "reserved": money(reserved), "pending": money(pending)}
