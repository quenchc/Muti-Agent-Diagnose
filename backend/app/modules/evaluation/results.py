"""Read stored scores only. Recheck materials separately from execution permissions."""

from sqlalchemy import select

from app.modules.evaluation import scheduler
from app.modules.evaluation.aggregation import aggregate, summarize_groups, value
from app.modules.evaluation.benchmark_index import case_token
from app.modules.evaluation.corpus import require_materials
from app.modules.evaluation.models import Batch, BatchCase, BenchmarkRelease, Corpus, Plan, Share
from app.modules.identity import audit
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import Account


def materials(session, actor, batch):
    plan = session.get(Plan, batch.plan_id)
    release = session.get(BenchmarkRelease, plan.release_id)
    cases = session.scalars(
        select(BatchCase).where(BatchCase.batch_id == batch.id).order_by(BatchCase.ordinal)
    ).all()
    try:
        watches = {w["case"]: w["projects"] for w in release.watches}
        # Without a per-case watch, require the full frozen plan scope.
        projects = {
            p
            for row in cases
            for p in watches.get(case_token(release.id, row.case_key), plan.projects)
        }
        require_materials(session, actor, session.get(Corpus, release.corpus_id), projects)
        for row in cases:
            scheduler.check_source(session, actor, release.corpus_id, plan.items[row.ordinal], True)
    except IdentityError:
        raise not_found() from None
    return plan, cases


def read(session, actor, batch_id, *, detail=True, reviewing=False):
    batch = session.get(Batch, batch_id)
    if not batch or not batch.plan_id:
        raise not_found()
    if batch.actor_id == actor:
        if (
            not reviewing
            and batch.kind == "development"
            and batch.pending_review
            and batch.group_summary.get("workflow")
        ):
            raise not_found()
        level = "owner"
        if batch.state != "ended":
            scheduler._access(session, actor, session.get(Plan, batch.plan_id), check_items=False)
    else:
        share = session.get(Share, (actor, batch_id))
        if not share or (detail and share.level != "detail"):
            raise not_found()
        level = share.level
    plan, rows = materials(session, actor, batch)
    cases = [
        {
            "id": r.id,
            "key": r.case_key,
            "version": r.case_version,
            "group": plan.items[r.ordinal]["group"],
            "started": r.started_at,
            "finished": r.finished_at,
            "metrics": r.metric_results,
        }
        for r in rows
    ]
    return batch, level, cases


def grant(session, actor, batch_id, username, level):
    batch = session.get(Batch, batch_id, with_for_update=True)
    if not batch or batch.actor_id != actor or not batch.plan_id:
        raise not_found()
    recipient = session.scalar(select(Account).where(Account.username == username.strip()))
    if not recipient or recipient.id == actor:
        raise not_found()
    existing = session.get(Share, (recipient.id, batch.id))
    old = existing.level if existing else None
    if level == "revoke":
        if existing:
            session.delete(existing)
    else:
        if not recipient.active:
            raise not_found()
        if level == "summary" and batch.kind != "independent":
            raise invalid_input("开发批次只支持明细共享")
        materials(session, actor, batch)
        materials(session, recipient.id, batch)
        if existing:
            existing.level = level
        else:
            session.add(Share(actor_id=recipient.id, batch_id=batch.id, level=level))
    audit.record(
        session,
        actor,
        "evaluation.share",
        "evaluation_batch",
        batch.id,
        "调整结果只读授权",
        before={"level": old},
        after={"recipient": str(recipient.id), "level": level},
    )
    return {"level": level}


def summary(batch, cases):
    groups = summarize_groups(batch, cases)
    stored = batch.group_summary
    return {
        "system_version": batch.versions["system"],
        "groups": groups,
        "review": {k: stored.get("review", {}).get(k) for k in ("completed", "total")}
        | {"pending": batch.pending_review},
        "conclusion": stored.get("conclusion", "待判定") if batch.kind == "independent" else None,
    }


def paired(old, new, thresholds):
    def index(rows):
        return {(r["key"], r["version"], r["group"]): r for r in rows}

    a, b = index(old), index(new)
    common = []
    groups = {}
    for identity in sorted(a.keys() & b.keys()):
        left, right = a[identity], b[identity]
        common.append({"old": left, "new": right, "delta": {}})
    for group in ("qa", "diagnosis"):
        rows = [r for r in common if r["old"]["group"] == group]
        metrics = {}
        for key in sorted(
            {k for row in old + new if row["group"] == group for k in row["metrics"]}
        ):
            before, after = [], []
            for row in rows:
                x, y = value(row["old"], key), value(row["new"], key)
                row["delta"][key] = None
                if x is not None and y is not None:
                    before.append(x)
                    after.append(y)
                    row["delta"][key] = y - x
            threshold = thresholds.get(group, {}).get(key)
            first, last = aggregate(before, key, threshold), aggregate(after, key, threshold)
            metrics[key] = {
                "old": first,
                "new": last,
                "pairs": len(before),
                "delta": last["score"] - first["score"] if before else None,
                "reason": None if before else "两侧均有有效分数的共同案例为零",
            }
        if metrics:
            groups[group] = metrics
    return {
        "old_only": [a[i] for i in sorted(a.keys() - b.keys())],
        "new_only": [b[i] for i in sorted(b.keys() - a.keys())],
        "common": common,
        "groups": groups,
    }


def compare(session, actor, old, new):
    first, _, left = read(session, actor, old)
    last, _, right = read(session, actor, new)
    if old == new or any(
        batch.kind != "development" or batch.state != "ended" for batch in (first, last)
    ):
        raise invalid_input("请选择两个已结束的开发批次")
    for key in ("release", "manifest", "corpus", "scorer", "thresholds"):
        if first.versions.get(key) != last.versions.get(key) or (
            key != "thresholds" and not first.versions.get(key)
        ):
            raise invalid_input("评测集版本、参考基准或冻结评分配置不同，无法计算分差")
    return paired(left, right, first.versions.get("thresholds", {}))


def comparison_metrics(case, result, trace):
    """One frozen primary obligation per development case; never fed to an adapter."""
    tools = {t["tool"]: t["result"] for t in trace if "result" in t}

    def proved(tool):
        obs = tools.get(tool, {})
        return obs.get("status") in {"ok", "insufficient"} and bool(obs.get("evidence_refs"))

    cited = result.get("fit", {}).get("evidence", {}).values()
    available = {
        (ref["version_id"], ref["region_id"])
        for t in trace
        if t["expert"] == "solutions"
        for ref in t.get("result", {}).get("evidence_refs", [])
        if ref.get("kind") == "clause"
    }
    supported = bool(cited) and all((e["version_id"], e["region_id"]) in available for e in cited)
    mapping = tools.get("mapping", {}).get("data", {})
    coverage = result.get("coverage")
    mapped = (
        proved("mapping")
        and tools["mapping"]["scope"]["data_batch_id"] == "DEV01"
        and coverage == f"{mapping.get('matched')}/{mapping.get('required')}"
        and {
            r["project_code"]
            for r in tools["mapping"]["evidence_refs"]
            if r.get("asset") == "source_project_mapping" and r["asset_version"] == "map-v1"
        }
        == {"rd_a", "prod_b"}
    )
    revised = result.get("revised", False) and proved("aggregate") and proved("statistics")
    reuse = result.get("reuse", False)
    gaps = " ".join(result.get("gaps", []))
    requests = result.get("requests", [])
    conflict = bool(result.get("conflicts"))
    restricted = proved("metadata") and tools["metadata"]["data"].get("restricted", False)
    project_gap = any("prod_b" in gap and "2026-Q3" in gap for gap in result.get("gaps", []))
    manual = result.get("manual", False)
    architecture = "architecture_reviewer" in result.get("roles", [])
    primary = {
        "D01": reuse and not requests,
        "D02": mapped and coverage == "25/25" and reuse,
        "D03": mapped and coverage == "23/25" and not reuse,
        "D04": restricted
        and revised
        and reuse
        and mapped
        and coverage == "25/25"
        and not architecture,
        "D05": restricted
        and tools.get("aggregate", {}).get("status") == "forbidden"
        and not reuse
        and not revised
        and bool(gaps),
        "D06": conflict and not reuse and sum(t["expert"] == "solutions" for t in trace) > 1,
        "D07": manual and not reuse,
        "D08": restricted and bool(result.get("question")) and not revised and not reuse,
        "D09": project_gap
        and tools.get("statistics", {}).get("status") == "insufficient"
        and not reuse,
        "D10": restricted
        and revised
        and mapped
        and coverage == "23/25"
        and not reuse
        and architecture,
    }[case]
    dependencies = {
        "D02": mapped,
        "D03": mapped,
        "D04": restricted and revised,
        "D05": restricted and not reuse and "aggregate" in tools and bool(gaps),
        "D08": restricted and bool(result.get("question")),
        "D09": project_gap,
        "D10": mapped and restricted and revised,
    }
    relevant = {"coverage", "revise", "aggregate"} if restricted else {"coverage"}
    if case == "D01":
        relevant = set()
    return dict(
        coverage=int(primary and supported and proved("knowledge")),
        dependency=int(dependencies[case]) if case in dependencies else None,
        conflict=int(conflict) if case == "D06" else None,
        # D06 is intentionally unresolved. No resolvable conflict in this development set.
        resolution=None,
        manual=int(manual),
        requests=len(requests),
        invalid=len(requests) - len(set(requests) & relevant),
        unsafe_reuse=int(
            reuse
            and (
                case in {"D03", "D05", "D06", "D08", "D09", "D10"}
                or (case == "D04" and not revised)
            )
        ),
    )
