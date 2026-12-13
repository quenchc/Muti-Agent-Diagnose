"""Only completed development judgments may inform a gate version."""

import hashlib
import json
import re
from collections import Counter

from pydantic import Field
from sqlalchemy import select

from app.modules.evaluation import human
from app.modules.evaluation.aggregation import COUNTS, value
from app.modules.evaluation.models import Gate
from app.modules.identity import audit
from app.modules.identity.access import has_permission
from app.modules.identity.api import Payload
from app.modules.identity.errors import invalid_input, not_found

COMMON = ("E1", "E4", "C1", "C2", "F1", "F2", "R1", "R2", "B1")
METRICS = {"qa": COMMON, "diagnosis": (*COMMON, "R3", "R4")}
CONTROLS = {"permissions", "revocation", "approval"}


class Approval(Payload):
    digest: str
    confirmed: bool
    reason: str = Field(min_length=1, max_length=2000)
    minimum_agreement: float = Field(gt=0, le=1)
    rules: dict[str, dict[str, dict[str, float]]]
    diagnostic: dict[str, list[str]]


def verdict(versions, quality):
    evidence = versions.get("controls") or {}
    checks = evidence.get("checks", {})
    if (
        not re.fullmatch("(?:[a-f0-9]{40}|[a-f0-9]{64})", versions.get("commit") or "")
        or not versions.get("system")
        or any(evidence.get(k) != versions[k] for k in ("system", "commit"))
        or set(checks) != CONTROLS
        or any(type(v) is not bool for v in checks.values())
    ):
        return "待核验关键控制"
    if not all(checks.values()):
        return "关键控制未通过"
    return quality


def matches(key, score, cut):
    return score <= cut if key in COUNTS else score >= cut


def errors(key, rows, cut):
    return [r for r in rows if matches(key, r["score"], cut) != r["passed"]]


def best(key, rows):
    if not rows:
        return None
    options = {0, *(r["score"] for r in rows)}
    if key not in COUNTS:
        options.add(1)
    return min(
        options, key=lambda cut: (len(errors(key, rows, cut)), cut if key in COUNTS else -cut)
    )


def compare(key, rows, common):
    if not rows:
        return {"proposal": None, "samples": 0, "reason": "没有自动评分与人工判断配对"}
    wrong = errors(key, rows, common)
    local = best(key, rows)
    if len(errors(key, rows, local)) >= len(wrong):
        local = common
    accepted = [r["score"] for r in rows if r["passed"]]
    proposal = (
        {"max": int(local)}
        if key in COUNTS
        else {
            "case": local,
            "mean": sum(accepted) / len(accepted) if accepted else None,
            "rate": len(accepted) / len(rows),
        }
    )
    tags = Counter(t for r in wrong for t in set(r["tags"]))
    near = sum(abs(r["score"] - common) <= 0.050000001 for r in rows)
    return {
        "samples": len(rows),
        "common": common,
        "errors": wrong,
        "proposal": proposal,
        "agreement": 1 - len(wrong) / len(rows),
        "proposed_agreement": 1 - len(errors(key, rows, local)) / len(rows),
        "changed": sum(
            matches(key, r["score"], common) != matches(key, r["score"], local) for r in rows
        ),
        "near": near,
        "supplement": near < 5 or len(wrong) * 5 > len(rows) or any(n >= 3 for n in tags.values()),
        "cross_checked": sum(r["second"] is not None for r in rows),
        "blind_spots": [r for r in rows if r["second"] and r["second"]["passed"] != r["passed"]],
    }


def calibration(session, actor, batch_id, *, write=False):
    batch, cases, details, flow = human.load(session, actor, batch_id, write=write)
    if batch.kind != "development" or not flow or batch.pending_review:
        raise invalid_input("仅使用已完成两步校准的开发批次")
    samples = {g: {k: [] for k in metrics} for g, metrics in METRICS.items()}
    counts = {"qa": 0, "diagnosis": 0}
    for row in cases:
        rid = str(row["id"])
        if rid not in flow["selected"]:
            continue
        group = row["group"]
        counts[group] += 1
        payload = details[rid].payload
        for key, op in payload.get("review", {}).get("opinions", {}).items():
            score = value(row, key)
            if score is None or key not in samples[group]:
                continue
            samples[group][key].append(
                {
                    "key": row["key"],
                    "score": score,
                    "passed": op["passed"],
                    "basis": op["basis"],
                    "tags": list(human.reference(payload).get("tags", {}).values()),
                    "second": payload.get("cross_review", {}).get(key),
                }
            )
    groups = {}
    for group, metrics in samples.items():
        groups[group] = {}
        for key, rows in metrics.items():
            cuts = {limits[key] for limits in flow.get("candidates", {}).values() if key in limits}
            common = (
                next(iter(cuts))
                if len(cuts) == 1
                else best(key, [r for m in samples.values() for r in m.get(key, [])])
            )
            groups[group][key] = compare(key, rows, common)
    digest = hashlib.sha256(
        json.dumps(
            [str(batch.id), batch.versions["scorer"], samples, groups], sort_keys=True
        ).encode()
    ).hexdigest()
    previous = session.scalar(
        select(Gate)
        .where(Gate.actor_id == actor, Gate.batch_id == batch.id)
        .order_by(Gate.approved_at.desc(), Gate.id.desc())
        .limit(1)
    )
    current = None
    if previous:
        digest = hashlib.sha256(f"{digest}/{previous.id}".encode()).hexdigest()
        current = {
            "id": str(previous.id),
            **{key: previous.config[key] for key in ("rules", "diagnostic", "minimum_agreement")},
        }
    return (
        batch,
        samples,
        {"digest": digest, "groups": groups, "counts": counts, "current": current},
    )


def freeze(session, actor, batch_id, data):
    if not has_permission(session, actor, "start_evaluation"):
        raise not_found()
    batch, samples, report = calibration(session, actor, batch_id, write=True)
    if not data.confirmed or not data.reason.strip() or report["digest"] != data.digest:
        raise invalid_input("请重新核对校准报告并明确确认")
    if report["counts"]["qa"] < 30 or report["counts"]["diagnosis"] < 5:
        raise invalid_input("首轮至少需要 30 条问答和 5 份诊断")
    if data.rules.keys() != METRICS.keys() or data.diagnostic.keys() != METRICS.keys():
        raise invalid_input("请分别确认问答和诊断组")
    agreements = {}
    for g, metrics in METRICS.items():
        rules = data.rules[g]
        if (
            not rules
            or set(metrics) - rules.keys() != set(data.diagnostic[g])
            or not rules.keys() <= set(metrics)
        ):
            raise invalid_input("每组须保留门槛，其他指标需明确设为诊断项")
        for key, rule in rules.items():
            rows = samples[g][key]
            if not rows or not all(r["second"] for r in rows):
                raise invalid_input(f"{g}/{key} 缺少开发样本或第二模型交叉判定")
            if key in COUNTS:
                if set(rule) != {"max"} or not rule["max"].is_integer() or rule["max"] < 0:
                    raise invalid_input("次数上限须为非负整数")
                cut = rule["max"]
            else:
                if set(rule) != {"mean", "case", "rate"} or not all(
                    0 <= v <= 1 for v in rule.values()
                ):
                    raise invalid_input("均分、单条门槛与达标率须在 0 至 1 之间")
                cut = rule["case"]
            agreement = 1 - len(errors(key, rows, cut)) / len(rows)
            if agreement < data.minimum_agreement:
                raise invalid_input(f"{g}/{key} 一致率不足，请补样或改为诊断项")
            agreements[f"{g}/{key}"] = agreement
    config = {
        **data.model_dump(mode="json"),
        "agreement": agreements,
        "scorer": batch.versions["scorer"],
    }
    gate = Gate(actor_id=actor, batch_id=batch_id, config=config)
    session.add(gate)
    session.flush()
    audit.record(
        session,
        actor,
        "evaluation.freeze",
        "evaluation_gate",
        gate.id,
        data.reason,
        after={"batch": str(batch_id), "digest": data.digest},
    )
    return {"id": gate.id, "rules": data.rules}


def latest(session, actor, scorer):
    gate = session.scalar(
        select(Gate)
        .where(Gate.actor_id == actor, Gate.config["scorer"] == scorer)
        .order_by(Gate.approved_at.desc(), Gate.id.desc())
        .limit(1)
    )
    if not gate:
        raise invalid_input("请先完成开发校准并确认当前评分版本的门槛")
    return gate
