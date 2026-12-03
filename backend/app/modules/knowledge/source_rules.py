from datetime import UTC, date, datetime, timedelta

from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select

from app.modules.identity.access import has_permission
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import Project
from app.modules.knowledge.source_models import SourceRule
from app.modules.knowledge.source_selection import applies, decide, projects_for, unsuperseded_rules


def require_admin(session, actor_id):
    if not has_permission(session, actor_id, "publish_source_rules"):
        raise not_found()
    return projects_for(session, actor_id)


def _conflict(message):
    return IdentityError("source_rule_conflict", message, 409)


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


def _view(rule, *, include_trial=True):
    return {
        "id": rule.id,
        "topic": rule.topic,
        "version_no": rule.version_no,
        "revision": rule.revision,
        "published_by": rule.published_by,
        "published_at": rule.published_at,
        **rule.config,
        "trial": rule.trial if include_trial else None,
    }


def list_rules(session, actor_id):
    allowed = require_admin(session, actor_id)
    return [
        _view(rule, include_trial=rule.edited_by == actor_id)
        for rule in session.scalars(
            select(SourceRule).order_by(SourceRule.topic, SourceRule.version_no.desc())
        )
        if set(rule.config["project_codes"]) <= allowed
    ]


def _config(session, allowed, data):
    cfg = data.model_dump(mode="json", exclude={"topic", "revision"})
    cfg["reason"] = cfg["reason"].strip()
    if not cfg["reason"] or "\x00" in cfg["reason"]:
        raise invalid_input("请填写来源规则变更原因")
    cfg["project_codes"] = sorted(set(cfg["project_codes"]))
    if not set(cfg["project_codes"]) <= allowed:
        raise not_found()
    if len(cfg["order"]) != len(set(cfg["order"])):
        raise invalid_input("来源优先顺序中不能重复登记来源类型")
    if data.replaces:
        replaced = session.get(SourceRule, data.replaces)
        if replaced is None or replaced.published_at is None or replaced.topic != data.topic:
            raise not_found()
        if not _overlap(cfg, replaced.config):
            raise invalid_input("替代规则须与被替代规则的项目范围和生效期间有重叠")
        scope = set(replaced.config["project_codes"])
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
    if row is None or not set(row.config["project_codes"]) <= allowed:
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
    a, b = set(left["project_codes"]), set(right["project_codes"])
    if a and b and not a.intersection(b):
        return None
    projects = a & b if a and b else a or b
    start = max(left["valid_from"], right["valid_from"])
    end = min(
        left["valid_until"] or date.max.isoformat(), right["valid_until"] or date.max.isoformat()
    )
    return (projects, start, end) if start <= end else None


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
    all_projects = set(session.scalars(select(Project.code)))
    found = []
    for other in published:
        overlap = _overlap(row.config, other.config)
        if (
            overlap is None
            or row.config["priority"] != other.config["priority"]
            or not _opposed(row.config["order"], other.config["order"])
        ):
            continue
        projects, start, end = overlap
        dates = {start}
        for candidate in published:
            dates.add(candidate.config["valid_from"])
            until = candidate.config["valid_until"]
            if until is not None and until < date.max.isoformat():
                dates.add((date.fromisoformat(until) + timedelta(days=1)).isoformat())
        dates = sorted(day for day in dates if start <= day <= end)
        # The wildcard keeps a global conflict detectable before any project has been registered.
        examples = [
            (project, day)
            for project in sorted(projects or all_projects | {"*"})
            for day in dates
            if other in unsuperseded_rules([*published, row], project, day)
        ]
        if not examples:
            continue
        visible = [(project, day) for project, day in examples if project in allowed]
        reveal = not other.config["project_codes"] or set(other.config["project_codes"]) <= allowed
        found.append(
            {
                "rule_id": other.id if reveal else None,
                "rule_version": other.version_no if reveal else None,
                "project_codes": sorted({project for project, _ in visible}),
                "global": not projects,
                "valid_from": start,
                "valid_until": None if end == date.max.isoformat() else end,
                "example": {"project_code": visible[0][0], "as_of": visible[0][1]}
                if visible
                else None,
            }
        )
    return found


def _preview(session, actor_id, row, samples, allowed):
    differences = []
    for sample in samples:
        if sample.project_code not in allowed:
            raise not_found()
        if sample.topic != row.topic or not applies(
            row.config, sample.project_code, sample.as_of.isoformat()
        ):
            raise invalid_input("试运行样例须在草稿的事项、项目和生效期间内")
        before = decide(session, actor_id, sample, sample.as_of)
        after = decide(session, actor_id, sample, sample.as_of, proposal=row)
        differences.append(
            {"sample": sample.model_dump(mode="json"), "before": before, "after": after}
        )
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
        raise _conflict("草稿存在同级反向优先顺序，请核对试运行列出的规则和重叠范围")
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
        after={"topic": row.topic, "version_no": row.version_no},
    )
    return _view(row)
