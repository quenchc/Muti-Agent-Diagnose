from time import monotonic

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError

from app.modules.assets.quality_admin_models import (
    DraftData,
    RequiredConfig,
    Snapshot,
    compile_rule,
)
from app.modules.assets.quality_checks import CheckLimit, Link, Target, evaluate, fields_for
from app.modules.assets.quality_rule_validation import version_info
from app.modules.assets.quality_service import ROW_LIMIT, TIME_LIMIT, _read_side
from app.modules.identity.errors import invalid_input, not_found


def run_comparison(session, actor, asset, data: DraftData, rule, previous: DraftData | None):
    old = compile_rule(asset, previous.config) if previous else None
    source_fields = tuple(
        dict.fromkeys((*fields_for(rule), *(fields_for(old) if old else ()), "project_id"))
    )
    deadline, remaining = monotonic() + TIME_LIMIT, ROW_LIMIT
    summaries, differences, actual = [], [], {}
    try:
        with session.begin_nested():
            timeout = session.scalar(select(func.current_setting("statement_timeout")))
            for snapshot in data.snapshots:
                projects = set(snapshot.project_codes)
                rows, accessible = _read_side(
                    session,
                    actor,
                    asset,
                    snapshot.version,
                    projects,
                    source_fields,
                    remaining,
                    deadline,
                )
                if set(accessible) != projects:
                    raise not_found()
                remaining -= len(rows)
                targets = {}
                pins = version_info(session, actor, asset, snapshot).dependencies
                for check in (old, rule):
                    if not isinstance(check, Link) or (check.asset, check.target_keys) in targets:
                        continue
                    pinned = pins.get(check.asset)
                    if not pinned:
                        raise invalid_input("对照快照缺少关联目标版本")
                    referenced = Snapshot(version=pinned, project_codes=snapshot.project_codes)
                    version_info(session, actor, check.asset, referenced)
                    other, fields = _read_side(
                        session,
                        actor,
                        check.asset,
                        pinned,
                        projects,
                        check.target_keys,
                        remaining,
                        deadline,
                    )
                    remaining -= len(other)
                    complete = {
                        code
                        for code, visible in fields.items()
                        if set(check.target_keys) <= visible
                    }
                    targets[check.asset, check.target_keys] = Target(other, complete)

                before, after = {}, {}

                def measure(check, outcomes):
                    target = (
                        targets[check.asset, check.target_keys] if isinstance(check, Link) else None
                    )
                    return evaluate(
                        check, rows, target=target, deadline=deadline, outcomes=outcomes
                    )

                prior = measure(old, before) if old else None
                proposed = measure(rule, after)
                actual.update(((snapshot.version, ref), state) for ref, state in after.items())
                changed = 0
                if old:
                    for row in sorted(rows, key=lambda item: (item.order, item.ref)):
                        if before[row.ref] != after[row.ref]:
                            changed += 1
                            if len(differences) < 10:
                                differences.append(
                                    {
                                        "version": snapshot.version,
                                        "row_ref": row.ref,
                                        "before": before[row.ref],
                                        "after": after[row.ref],
                                    }
                                )
                summaries.append(
                    {
                        "version": snapshot.version,
                        "current": prior,
                        "proposed": proposed,
                        "changed_records": changed,
                    }
                )
            session.execute(select(func.set_config("statement_timeout", timeout, True)))
    except CheckLimit as exc:
        raise invalid_input(str(exc)) from exc
    except DBAPIError as exc:
        reason = (
            "试运行超过执行时间上限"
            if getattr(exc.orig, "sqlstate", None) == "57014"
            else "试运行数据读取失败"
        )
        raise invalid_input(reason) from exc

    matches = []
    for item in data.samples:
        found = actual.get((item.version, str(item.row_ref)))
        matches.append(
            {**item.model_dump(mode="json"), "actual": found, "match": found == item.expected}
        )
    required = {"normal", "abnormal"} if previous is None else set()
    if previous is None and isinstance(data.config, RequiredConfig) and data.config.condition_field:
        required.add("not_applicable")
    missing = sorted(required - {item["expected"] for item in matches if item["match"]})
    return {
        "approved": not missing and all(item["match"] for item in matches),
        "missing_samples": missing,
        "matches": matches,
        "snapshots": summaries,
        "differences": differences,
    }
