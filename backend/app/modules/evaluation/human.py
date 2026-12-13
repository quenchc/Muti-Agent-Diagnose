"""Human decisions live with the evidence. Batch metadata holds coverage and progress."""

from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from random import SystemRandom
from typing import Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import select

from app.modules.evaluation.aggregation import COUNTS, aggregate, value
from app.modules.evaluation.models import Batch, CaseDetail
from app.modules.identity import audit
from app.modules.identity.api import Payload
from app.modules.identity.errors import invalid_input, not_found

random = SystemRandom()


class Opinion(Payload):
    control: Literal["permissions", "revocation", "approval"] | None = None
    passed: bool
    basis: str = Field(min_length=1, max_length=4000)
    score: float | None = Field(default=None, ge=0, le=1)
    high: bool = False
    dispute: bool = False
    supported: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, gt=0)
    gap: str | None = None


class Action(Payload):
    action: Literal["start", "judge", "note", "add", "resolve", "recount", "confirm"]
    case_id: UUID | None = None
    metric: str | None = None
    opinions: dict[str, Opinion] = Field(default_factory=dict)
    candidates: dict[str, dict[str, float]] = Field(default_factory=dict)
    reason: str = ""
    sufficient: bool | None = None


def sample(cases, gates):
    tasks = {}
    for group in ("qa", "diagnosis"):
        pool = []
        for row in cases:
            if row["group"] != group:
                continue
            bad = any(
                m["status"] in ("scoring_failed", "subject_failed") for m in row["metrics"].values()
            )
            for key in row["metrics"]:
                v = value(row, key)
                rule = gates.get(group, {}).get(key)
                if v is not None and (
                    (key in COUNTS and v > 0) or (rule and key not in COUNTS and v < rule["case"])
                ):
                    bad = True
            if bad:
                tasks[str(row["id"])] = "required"
            else:
                pool.append(str(row["id"]))
        for key in random.sample(pool, (len(pool) + 4) // 5):
            tasks[key] = "random"
    return tasks


def reference(payload):
    return (payload.get("reference") or {}).get("reference", {})


def select_first(cases, details, candidates):
    chosen = {}
    for group, target in (("qa", 30), ("diagnosis", 5)):
        pool = [r for r in cases if r["group"] == group]
        random.shuffle(pool)

        def features(row):
            ref = reference(details[str(row["id"])].payload)
            flags = set()
            if ref.get("behavior") == "insufficient_evidence":
                flags.add("insufficient")
            for key in row["metrics"]:
                v = value(row, key)
                if v is None or key in COUNTS:
                    continue
                flags.add((key, min(int(v * 3), 2)))
                limit = candidates.get(group, {}).get(key)
                if limit is not None and abs(v - limit) <= 0.050000001:
                    flags.add(("near", key))
            return flags

        counts = Counter()
        features_by_id = {str(row["id"]): features(row) for row in pool}
        for _ in range(min(target, len(pool))):

            def priority(row):
                flags = features_by_id[str(row["id"])]
                return (
                    "insufficient" in flags and not counts["insufficient"],
                    sum(1 / (1 + counts[x]) for x in flags),
                )

            row = max(pool, key=priority)
            pool.remove(row)
            counts.update(features_by_id[str(row["id"])])
            chosen[str(row["id"])] = "first"
    return chosen


def applicable(row):
    return sorted(k for k, m in row["metrics"].items() if m["status"] != "not_applicable")


def needed(row, flow):
    keys = applicable(row) if str(row["id"]) in flow["selected"] else []
    return sorted(
        set(keys) | {k for k in flow["expanded"].get(row["group"], []) if value(row, k) is not None}
    )


def report(cases, details, flow):
    stats = {}
    for group, limits in flow["candidates"].items():
        for key, limit in limits.items():
            near = []
            errors = []
            tags = Counter()
            count = 0
            for row in cases:
                rid = str(row["id"])
                if row["group"] != group or rid not in flow["selected"]:
                    continue
                payload = details[rid].payload
                opinion = payload.get("review", {}).get("opinions", {}).get(key)
                v = value(row, key)
                if v is None or not opinion:
                    continue
                count += 1
                if abs(v - limit) <= 0.050000001:
                    near.append(row["key"])
                if opinion["passed"] != (v <= limit if key in COUNTS else v >= limit):
                    errors.append(row["key"])
                    tags.update(set(reference(payload).get("tags", {}).values()))
            stats[f"{group}/{key}"] = {
                "near": near,
                "errors": errors,
                "count": count,
                "concentrated": len(errors) * 5 > count or any(n >= 3 for n in tags.values()),
                "insufficient": len(near) < 5,
            }
    return stats


def decision(values, key, rule):
    stats = aggregate(values, key, rule.get("case"))
    stats["rule"] = rule
    stats["numerator"] = None if key in COUNTS else sum(v >= rule["case"] for v in values)
    if not values:
        return {**stats, "passed": None, "failures": []}
    if key in COUNTS:
        failures = ["max"] if stats["score"] > rule["max"] else []
    else:
        failures = [
            name
            for name, actual in (("mean", stats["score"]), ("rate", stats["pass_rate"]))
            if actual < rule[name]
        ]
    return {**stats, "passed": not failures, "failures": failures}


def recalculate(key, op):
    op = op.get("recount", op)
    if op.get("gap"):
        return None
    if key in COUNTS:
        return op.get("supported")
    if op.get("total") and op.get("supported") is not None:
        return op["supported"] / op["total"]
    return None if key == "F1" else op.get("score")


def update(batch, cases, details, flow):
    total = done = 0
    disputed = False
    reviews = {}
    for row in cases:
        rid = str(row["id"])
        opinions = details[rid].payload.get("review", {}).get("opinions", {})
        reviews[rid] = opinions
        keys = needed(row, flow)
        total += len(keys)
        done += sum(k in opinions for k in keys)
        disputed |= batch.kind == "independent" and any(
            o["dispute"] and not o.get("resolution") for o in opinions.values()
        )
    pending = done < total or disputed
    meta = {
        **batch.group_summary,
        "workflow": flow,
        "review": {"completed": done, "total": total, "disputed": disputed},
    }
    if batch.kind == "independent":
        gates = batch.versions.get("gates", {})
        checks = []
        for group, rules in gates.items():
            members = [r for r in cases if r["group"] == group]
            for key in rules:
                excluded = sum(
                    r["metrics"].get(key, {}).get("status") == "not_applicable" for r in members
                )
                if excluded * 5 > len(members):
                    checks.append(f"{group}/{key} {excluded}/{len(members)}")
        meta["applicability"] = checks
        pending |= bool(checks and flow.get("confirmation", {}).get("checks") != checks)
        missing = any(m["status"] == "scoring_failed" for r in cases for m in r["metrics"].values())
        results = {}
        gap = bool(checks and flow.get("confirmation", {}).get("sufficient") is False)
        automatic = True
        passed = True
        for group, rules in gates.items():
            for key, rule in rules.items():
                rows = [r for r in cases if r["group"] == group and value(r, key) is not None]
                original = decision([value(r, key) for r in rows], key, rule)
                automatic &= bool(original["passed"])
                revised = original
                statuses = Counter(
                    r["metrics"].get(key, {}).get("status", "scoring_failed")
                    for r in cases
                    if r["group"] == group
                )
                entry = {
                    "automatic": original,
                    "failed": statuses["scoring_failed"],
                    "excluded": statuses["not_applicable"],
                    "subject_failed": statuses["subject_failed"],
                }
                missing |= bool(entry["failed"])
                gap |= bool(entry["subject_failed"])
                if key in flow["expanded"].get(group, []):
                    ops = [reviews[str(r["id"])].get(key) for r in rows]
                    entry.update(total=len(rows), completed=sum(o is not None for o in ops))
                    if all(ops):
                        scores = [recalculate(key, o) for o in ops]
                        if None in scores:
                            if any(
                                v is None and not o.get("recount", o).get("gap")
                                for v, o in zip(scores, ops, strict=True)
                            ):
                                pending = True
                            gap = True
                            entry["gap"] = "缺少可复算的依据"
                        else:
                            revised = decision(scores, key, rule)
                            entry["recalculated"] = revised
                gap |= original["passed"] is None
                passed &= bool(revised["passed"])
                results[f"{group}/{key}"] = entry
        meta["decisions"] = results
        if missing:
            conclusion = "待完成"
            for entry in results.values():
                if entry["failed"]:
                    entry["automatic"]["passed"] = None
                    entry.pop("recalculated", None)
        elif not gates:
            conclusion = "待冻结门槛"
        elif pending:
            conclusion = "自动指标达标，待人工复核" if automatic else "待人工复核"
        elif gap:
            conclusion = "无法判定"
        else:
            conclusion = "质量验收通过" if passed else "质量验收未通过"
        meta["quality"] = conclusion
        observations = sorted(
            {o["control"] for ops in reviews.values() for o in ops.values() if o.get("control")}
        )
        meta["observations"] = observations
        if batch.versions.get("gate_id"):
            from app.modules.evaluation.gates import verdict

            checked = verdict({**batch.versions, "controls": meta.get("controls")}, conclusion)
            if checked == "关键控制未通过" or not pending and not missing:
                conclusion = checked
        if (
            observations
            and conclusion != "关键控制未通过"
            and not set(observations) <= set(meta.get("controls", {}).get("reproduced", []))
        ):
            conclusion = "待确定性测试复现"
        meta["conclusion"] = conclusion
        pending |= missing or not gates
    batch.pending_review = pending
    batch.group_summary = meta


def load(session, actor, batch_id, *, write=False):
    from app.modules.evaluation import results

    batch = session.get(Batch, batch_id, with_for_update=write)
    if not batch or batch.actor_id != actor or batch.detail_purged_at or batch.state != "ended":
        raise not_found()
    _, _, cases = results.read(session, actor, batch_id, reviewing=True)
    details = {
        str(d.case_result_id): d
        for d in session.scalars(
            select(CaseDetail).where(CaseDetail.case_result_id.in_([c["id"] for c in cases]))
        )
    }
    if len(details) != len(cases):
        raise invalid_input("缺少原始评测快照")
    return batch, cases, details, deepcopy(batch.group_summary.get("workflow"))


def page(session, actor, batch_id, case_id=None):
    batch, cases, details, flow = load(session, actor, batch_id)
    if not flow:
        return {"started": False}
    tasks = []
    remaining = []
    for row in cases:
        rid = str(row["id"])
        keys = needed(row, flow)
        if not keys and rid not in flow["selected"]:
            remaining.append({"id": rid, "key": row["key"], "group": row["group"]})
            continue
        payload = details[rid].payload
        review = payload.get("review", {})
        todo = [k for k in keys if k not in review.get("opinions", {})]
        if case_id == row["id"]:
            run = payload["run"]
            view = {
                "question": run.get("evaluation_question") or run.get("subject_input"),
                "answer": run.get("answer"),
                "context": run.get("context"),
                "citations": run.get("citations"),
                "reference": payload.get("reference"),
                "metrics": todo,
            }
            if batch.kind == "independent" or not todo:
                view.update(
                    automatic=row["metrics"],
                    details=payload["details"],
                    reasons=payload["reasons"],
                    review=review,
                    scorer=batch.versions["scorer"],
                )
            return view
        tasks.append(
            {
                "id": rid,
                "key": row["key"],
                "group": row["group"],
                "source": flow["selected"].get(rid, "expanded"),
                "done": not todo,
            }
        )
    if case_id:
        raise not_found()
    result = {
        "started": True,
        "tasks": sorted(tasks, key=lambda r: r["id"]),
        "remaining": remaining,
        "progress": batch.group_summary["review"],
        "observations": batch.group_summary.get("observations", []),
        "applicability": batch.group_summary.get("applicability", []),
        "confirmation": flow.get("confirmation"),
        "expanded": flow["expanded"],
        "gates": batch.versions.get("gates", {}),
        "decisions": batch.group_summary.get("decisions"),
        "conclusion": batch.group_summary.get("conclusion"),
    }
    if batch.kind == "development" and not batch.pending_review:
        result["coverage"] = report(cases, details, flow)
        result["candidates"] = flow["candidates"]
        result["samples"] = [
            {
                "key": r["key"],
                "group": r["group"],
                "insufficient": reference(details[str(r["id"])].payload).get("behavior")
                == "insufficient_evidence",
                "bands": {
                    k: min(int(value(r, k) * 3), 2)
                    for k in r["metrics"]
                    if value(r, k) is not None and k not in COUNTS
                },
            }
            for r in cases
            if str(r["id"]) in flow["selected"]
        ]
        result["gaps"] = [
            g
            for g, n in (("qa", 30), ("diagnosis", 5))
            if len([r for r in result["samples"] if r["group"] == g]) < n
            or not any(r["insufficient"] for r in result["samples"] if r["group"] == g)
        ]
    return result


def apply(session, actor, batch_id, data):
    batch, cases, details, flow = load(session, actor, batch_id, write=True)
    dev = batch.kind == "development"
    action = data.action
    if action == "start":
        if flow:
            return {"saved": True}
        if not dev and not batch.versions.get("gates"):
            raise invalid_input("独立验收缺少已确认的冻结门槛")
        if any(
            g not in ("qa", "diagnosis") or any(not 0 <= v <= 1 for v in limits.values())
            for g, limits in data.candidates.items()
        ):
            raise invalid_input("候选门槛超出范围")
        selected = (
            select_first(cases, details, data.candidates)
            if dev
            else sample(cases, batch.versions["gates"])
        )
        flow = {"selected": selected, "expanded": {}, "candidates": data.candidates if dev else {}}
    elif action == "confirm":
        checks = batch.group_summary.get("applicability", [])
        if (
            dev
            or not flow
            or not checks
            or data.sufficient is None
            or not data.reason.strip()
            or flow.get("confirmation", {}).get("checks") == checks
        ):
            raise invalid_input("请核对适用样本及确认依据")
        flow["confirmation"] = {
            "checks": checks,
            "sufficient": data.sufficient,
            "actor": str(actor),
            "reason": data.reason,
            "at": datetime.now(UTC).isoformat(),
        }
    else:
        row = next((r for r in cases if r["id"] == data.case_id), None)
        if not flow or not row:
            raise not_found()
        rid = str(row["id"])
        detail = details[rid]
        review = deepcopy(detail.payload.get("review", {"opinions": {}, "notes": []}))
        opinions = review["opinions"]
        todo = set(needed(row, flow)) - opinions.keys()
        stamp = {"actor": str(actor), "at": datetime.now(UTC).isoformat()}
        if action == "add" and dev and rid not in flow["selected"] and data.reason.strip():
            flow["selected"][rid] = "added"
            review["selection"] = {**stamp, "reason": data.reason}
        elif action == "judge":
            if not todo or set(data.opinions) != todo:
                raise invalid_input("请一次提交全部待核指标，不可覆盖已有判断")
            for key, op in data.opinions.items():
                if not op.basis.strip() or (
                    op.total and op.supported is not None and op.supported > op.total
                ):
                    raise invalid_input("请核对依据和计数")
                if op.high and not dev:
                    if (
                        key not in batch.versions["gates"].get(row["group"], {})
                        or value(row, key) is None
                    ):
                        raise invalid_input("只能扩大有有效得分的门槛指标")
                    expanded = flow["expanded"].setdefault(row["group"], [])
                    if key not in expanded:
                        expanded.append(key)
                opinions[key] = {**op.model_dump(), **stamp}
        elif (
            action == "resolve"
            and not dev
            and data.metric in opinions
            and opinions[data.metric]["dispute"]
            and not opinions[data.metric].get("resolution")
            and data.reason.strip()
        ):
            opinions[data.metric]["resolution"] = {**stamp, "reason": data.reason}
        elif (
            action == "recount"
            and not dev
            and data.metric in opinions
            and data.metric in flow["expanded"].get(row["group"], [])
            and set(data.opinions) == {data.metric}
        ):
            op = data.opinions[data.metric]
            first = opinions[data.metric]
            if (
                first.get("recount")
                or first.get("gap")
                or recalculate(data.metric, first) is not None
                or not op.basis.strip()
                or (op.total and op.supported is not None and op.supported > op.total)
            ):
                raise invalid_input("请核对复算记录和计数")
            if not op.gap and recalculate(data.metric, op.model_dump()) is None:
                raise invalid_input("请提供复算数据或记录证据缺口")
            first["recount"] = {**op.model_dump(), **stamp}
        elif action == "note" and opinions and data.reason.strip():
            review["notes"].append({**stamp, "reason": data.reason})
        else:
            raise invalid_input("请检查任务状态及处理依据")
        detail.payload = {**detail.payload, "review": review}
    update(batch, cases, details, flow)
    audit.record(
        session,
        actor,
        "evaluation.review",
        "evaluation_batch",
        batch.id,
        action,
        after={"case": str(data.case_id)},
    )
    return {"saved": True}
