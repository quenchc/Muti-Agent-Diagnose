from datetime import UTC, date, datetime, timedelta

from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select

from app.modules.identity.access import has_permission
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import Account, Project
from app.modules.knowledge.source_models import SourceRule
from app.modules.knowledge.source_selection import (
    applies,
    decide,
    project_attributes,
    projects_for,
    unsuperseded_rules,
)

ALL_REGIONS = ("CN", "overseas")
ALL_TYPES = ("research", "production", "handoff")
REGION_LABELS = {"CN": "中国区", "overseas": "海外"}
TYPE_LABELS = {"research": "研发", "production": "生产", "handoff": "交接"}


def require_admin(session, actor_id):
    if not has_permission(session, actor_id, "publish_source_rules"):
        raise not_found()
    return projects_for(session, actor_id)


def _conflict(message, *, details=None):
    return IdentityError("source_rule_conflict", message, 409, details=details)


def _published(session, topic):
    return list(
        session.scalars(
            select(SourceRule)
            .where(
                SourceRule.topic == topic,
                SourceRule.published_at.is_not(None),
            )
            .order_by(SourceRule.version_no)
        )
    )


def _view(rule, *, include_trial=True, publisher_username=None):
    cfg = {
        "fact_keys": [],
        "project_codes": [],
        "project_types": [],
        "regions": [],
        "exclude_project_codes": [],
        "exclude_project_types": [],
        "exclude_regions": [],
        **rule.config,
    }
    return {
        "id": rule.id,
        "topic": rule.topic,
        "version_no": rule.version_no,
        "revision": rule.revision,
        "published_by": rule.published_by,
        "published_by_username": publisher_username,
        "published_at": rule.published_at,
        **cfg,
        "trial": rule.trial if (include_trial or rule.published_at is not None) else None,
    }


def _usernames(session, account_ids):
    ids = {item for item in account_ids if item is not None}
    if not ids:
        return {}
    return {
        acc.id: acc.username for acc in session.scalars(select(Account).where(Account.id.in_(ids)))
    }


def list_rules(session, actor_id):
    allowed = require_admin(session, actor_id)
    rows = [
        rule
        for rule in session.scalars(
            select(SourceRule).order_by(SourceRule.topic, SourceRule.version_no.desc())
        )
        if set(rule.config.get("project_codes", [])) <= allowed
    ]
    names = _usernames(session, [rule.published_by for rule in rows])
    return [
        _view(
            rule,
            include_trial=rule.edited_by == actor_id,
            publisher_username=names.get(rule.published_by),
        )
        for rule in rows
    ]


def _effective_attrs(cfg):
    regions = (set(cfg.get("regions") or ALL_REGIONS)) - set(cfg.get("exclude_regions") or [])
    types = (set(cfg.get("project_types") or ALL_TYPES)) - set(
        cfg.get("exclude_project_types") or []
    )
    return regions, types


def _config(session, allowed, data):
    cfg = data.model_dump(mode="json", exclude={"topic", "revision"})
    cfg["reason"] = cfg["reason"].strip()
    if not cfg["reason"] or "\x00" in cfg["reason"]:
        raise invalid_input("请填写来源规则变更原因")
    for key in (
        "fact_keys",
        "project_codes",
        "project_types",
        "regions",
        "exclude_project_codes",
        "exclude_project_types",
        "exclude_regions",
    ):
        cfg[key] = sorted(set(cfg.get(key) or []))
    if not set(cfg["project_codes"]) <= allowed or not set(cfg["exclude_project_codes"]) <= allowed:
        raise not_found()
    if cfg["project_codes"] and not (set(cfg["project_codes"]) - set(cfg["exclude_project_codes"])):
        raise invalid_input("适用项目不能被排除项目完全覆盖")
    regions, types = _effective_attrs(cfg)
    if not regions or not types:
        raise invalid_input("适用区域或项目类型不能为空（请检查排除条件）")
    if len(cfg["order"]) != len(set(cfg["order"])):
        raise invalid_input("来源优先顺序中不能重复登记来源类型")
    if data.replaces:
        replaced = session.get(SourceRule, data.replaces)
        if replaced is None or replaced.published_at is None or replaced.topic != data.topic:
            raise not_found()
        if not _overlap(cfg, replaced.config):
            raise invalid_input("替代规则须与被替代规则的适用范围和生效期间有重叠")
        scope = set(replaced.config.get("project_codes", []))
        if scope and not scope.intersection(allowed):
            raise not_found()
    return cfg


def create(session, actor_id, data):
    allowed = require_admin(session, actor_id)
    config = _config(session, allowed, data)
    latest = session.scalar(
        select(func.max(SourceRule.version_no)).where(SourceRule.topic == data.topic)
    )
    row = SourceRule(
        topic=data.topic,
        version_no=(latest or 0) + 1,
        revision=1,
        edited_by=actor_id,
        config=config,
    )
    session.add(row)
    session.flush()
    return _view(row)


def _draft(session, actor_id, rule_id, revision):
    allowed = require_admin(session, actor_id)
    row = session.get(SourceRule, rule_id, with_for_update=True)
    if row is None or not set(row.config.get("project_codes", [])) <= allowed:
        raise not_found()
    if row.published_at is not None or row.revision != revision:
        raise _conflict("规则已发布或草稿已变化，请核对当前版本")
    return row, allowed


def edit(session, actor_id, rule_id, data):
    row, allowed = _draft(session, actor_id, rule_id, data.revision)
    if row.topic != data.topic:
        raise invalid_input("草稿事项不可更换，请创建新规则")
    row.config = _config(session, allowed, data)
    row.edited_by = actor_id
    row.trial = None
    row.revision += 1
    return _view(row)


def _overlap(left, right):
    start = max(left["valid_from"], right["valid_from"])
    end = min(
        left["valid_until"] or date.max.isoformat(), right["valid_until"] or date.max.isoformat()
    )
    if start > end:
        return None
    fk_a, fk_b = set(left.get("fact_keys") or []), set(right.get("fact_keys") or [])
    if fk_a and fk_b and not (fk_a & fk_b):
        return None
    fact_keys = sorted(fk_a & fk_b if fk_a and fk_b else fk_a or fk_b)

    reg_a, type_a = _effective_attrs(left)
    reg_b, type_b = _effective_attrs(right)
    common_regions = sorted(reg_a & reg_b)
    common_types = sorted(type_a & type_b)
    if not common_regions or not common_types:
        return None

    a = set(left.get("project_codes") or [])
    b = set(right.get("project_codes") or [])
    excluded = set(left.get("exclude_project_codes") or []) | set(
        right.get("exclude_project_codes") or []
    )
    if a and b:
        projects = (a & b) - excluded
        if not projects:
            return None
    elif a or b:
        projects = (a or b) - excluded
        if not projects:
            return None
    else:
        projects = set()

    return {
        "projects": projects,
        "regions": common_regions,
        "project_types": common_types,
        "fact_keys": fact_keys,
        "start": start,
        "end": end,
    }


def _scope_label(regions: list[str], project_types: list[str], project_codes: list[str]) -> str:
    if len(regions) == len(ALL_REGIONS) and len(project_types) == len(ALL_TYPES):
        return "、".join(project_codes) if project_codes else "全部项目"
    region_part = (
        "" if len(regions) == len(ALL_REGIONS) else "／".join(REGION_LABELS[r] for r in regions)
    )
    type_part = (
        ""
        if len(project_types) == len(ALL_TYPES)
        else "／".join(TYPE_LABELS[t] for t in project_types)
    )
    return f"{region_part}{type_part}项目"


def _opposed(first, second):
    if first[0] != second[0]:
        return True
    return any(
        left in second and right in second and second.index(left) > second.index(right)
        for i, left in enumerate(first)
        for right in first[i + 1 :]
    )


def conflicts(session, row, allowed):
    published = _published(session, row.topic)
    all_projects = sorted(session.scalars(select(Project.code)))
    meta_by_project = project_attributes(session)
    found = []
    for other in published:
        overlap = _overlap(row.config, other.config)
        if (
            overlap is None
            or row.config["priority"] != other.config["priority"]
            or not _opposed(row.config["order"], other.config["order"])
        ):
            continue
        start, end = overlap["start"], overlap["end"]
        dates = {start}
        for candidate in published:
            dates.add(candidate.config["valid_from"])
            until = candidate.config["valid_until"]
            if until is not None and until < date.max.isoformat():
                dates.add((date.fromisoformat(until) + timedelta(days=1)).isoformat())
        dates = sorted(day for day in dates if start <= day <= end)
        sample_fact_key = overlap["fact_keys"][0] if overlap["fact_keys"] else None

        # Concrete matching projects (evaluating full scope including project_type & region)
        candidate_projects = sorted(overlap["projects"]) if overlap["projects"] else all_projects
        concrete_examples = [
            (project, day, meta_by_project.get(project))
            for project in candidate_projects
            for day in dates
            if applies(
                row.config,
                project,
                day,
                project_meta=meta_by_project.get(project),
                fact_key=sample_fact_key,
            )
            and applies(
                other.config,
                project,
                day,
                project_meta=meta_by_project.get(project),
                fact_key=sample_fact_key,
            )
            and other
            in unsuperseded_rules(
                [*published, row],
                project,
                day,
                project_meta=meta_by_project.get(project),
                fact_key=sample_fact_key,
            )
        ]

        # Symbolic attribute-grid check when no concrete project exists in the overlapping cell yet
        symbolic_examples = []
        if not concrete_examples and not overlap["projects"]:
            for region in overlap["regions"]:
                for ptype in overlap["project_types"]:
                    sym_meta = {"region": region, "project_type": ptype}
                    for day in dates:
                        if other in unsuperseded_rules(
                            [*published, row],
                            "*",
                            day,
                            project_meta=sym_meta,
                            fact_key=sample_fact_key,
                        ):
                            symbolic_examples.append(("*", day, sym_meta))

        if not concrete_examples and not symbolic_examples:
            continue

        visible = [entry for entry in concrete_examples if entry[0] in allowed]
        reveal = (
            not other.config.get("project_codes")
            or set(other.config.get("project_codes", [])) <= allowed
        )
        visible_codes = sorted({project for project, _, _ in visible})
        scope_label = _scope_label(overlap["regions"], overlap["project_types"], visible_codes)
        if visible:
            proj, day, meta = visible[0]
            example = {
                "project_code": proj,
                "as_of": day,
                "region": meta["region"] if meta else None,
                "project_type": meta["project_type"] if meta else None,
                "fact_key": sample_fact_key,
            }
        elif symbolic_examples:
            _, day, meta = symbolic_examples[0]
            example = {
                "project_code": None,
                "as_of": day,
                "region": meta["region"],
                "project_type": meta["project_type"],
                "fact_key": sample_fact_key,
            }
        else:
            example = None

        found.append(
            {
                "topic": row.topic,
                "rule_id": other.id if reveal else None,
                "rule_version": other.version_no if reveal else None,
                "draft_id": row.id,
                "draft_version": row.version_no,
                "overlap_scope_label": scope_label,
                "overlap_regions": overlap["regions"],
                "overlap_project_types": overlap["project_types"],
                "fact_keys": overlap["fact_keys"],
                "project_codes": visible_codes,
                "global": (
                    not overlap["projects"]
                    and len(overlap["regions"]) == len(ALL_REGIONS)
                    and len(overlap["project_types"]) == len(ALL_TYPES)
                ),
                "valid_from": start,
                "valid_until": None if end == date.max.isoformat() else end,
                "example": example,
            }
        )
    return found


def _preview(session, actor_id, row, samples, allowed):
    meta_by_project = project_attributes(session, {sample.project_code for sample in samples})
    differences = []
    has_in_scope = False
    for sample in samples:
        if sample.project_code not in allowed:
            raise not_found()
        if sample.topic != row.topic:
            raise invalid_input("试运行样例须属于当前草稿的业务事项")
        meta = meta_by_project.get(sample.project_code)
        in_scope = applies(
            row.config,
            sample.project_code,
            sample.as_of.isoformat(),
            project_meta=meta,
            fact_key=sample.fact_key,
        )
        if in_scope:
            has_in_scope = True
        before = decide(session, actor_id, sample, sample.as_of, project_meta=meta)
        after = decide(session, actor_id, sample, sample.as_of, proposal=row, project_meta=meta)
        differences.append(
            {
                "sample": sample.model_dump(mode="json"),
                "in_scope": in_scope,
                "before": before,
                "after": after,
            }
        )
    if not has_in_scope:
        raise invalid_input("试运行须至少包含一条位于草稿适用范围与生效期间内的样例")
    return jsonable_encoder({"samples": differences, "conflicts": conflicts(session, row, allowed)})


def trial(session, actor_id, rule_id, data):
    row, allowed = _draft(session, actor_id, rule_id, data.revision)
    row.trial = _preview(session, actor_id, row, data.samples, allowed)
    row.edited_by = actor_id
    row.revision += 1
    return _view(row)


def publish(session, actor_id, rule_id, revision, sample_model):
    row, allowed = _draft(session, actor_id, rule_id, revision)
    if row.trial is None or row.edited_by != actor_id:
        raise _conflict("请先用当前账号试运行并核对差异")
    samples = [sample_model.model_validate(item["sample"]) for item in row.trial["samples"]]
    fresh = _preview(session, actor_id, row, samples, allowed)
    if fresh["conflicts"]:
        labels = "、".join(
            dict.fromkeys(item["overlap_scope_label"] for item in fresh["conflicts"])
        )
        raise _conflict(
            f"草稿存在同级反向优先顺序（冲突范围：{labels}），请划清适用范围或登记替代关系后再试运行",
            details={"conflicts": fresh["conflicts"]},
        )
    if fresh != row.trial:
        raise _conflict("试运行依据已变化，请重新核对差异")
    row.published_by = actor_id
    row.published_at = datetime.now(UTC)
    row.revision += 1
    record(
        session,
        actor_id,
        "knowledge.source_rule.publish",
        "knowledge_source_rule",
        row.id,
        row.config["reason"],
        after={
            "topic": row.topic,
            "version_no": row.version_no,
            "reason": row.config["reason"],
            "sample_count": len(fresh["samples"]),
        },
    )
    names = _usernames(session, [actor_id])
    return _view(row, publisher_username=names.get(actor_id))
