import json
from hashlib import sha256
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from app.modules.assets.quality_admin_models import DraftData, RuleConfig, compile_rule
from app.modules.assets.quality_checks import Link, fields_for
from app.modules.assets.quality_rule_tables import drafts, releases, trials
from app.modules.assets.quality_rule_trial import run_comparison
from app.modules.assets.quality_rule_validation import require_projects, scope_pairs, validate_data
from app.modules.assets.quality_rules import RULES
from app.modules.identity.access import has_permission
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.resources.access import require_read, scope_for
from app.modules.resources.models import DocumentVersion


def require_manager(session, actor: UUID):
    if not has_permission(session, actor, "publish_quality_rules"):
        raise not_found()


def list_rules(session, actor):
    items = []
    for row in session.execute(select(drafts).order_by(drafts.c.asset, drafts.c.code)).mappings():
        try:
            require_projects(session, actor, DraftData.model_validate(row["data"]).projects)
        except IdentityError:
            continue
        items.append({"asset": row["asset"], "code": row["code"], "head": row["head"]})
    return items


def _key(table, asset, code):
    return table.c.asset == asset, table.c.code == code


def _conflict(message="草稿修订已变化，请刷新后重试"):
    return IdentityError("draft_conflict", message, 409)


def _draft(session, actor, asset, code, *, locked=False):
    query = select(drafts).where(*_key(drafts, asset, code))
    row = session.execute(query.with_for_update() if locked else query).mappings().one_or_none()
    if row is not None:
        require_projects(session, actor, DraftData.model_validate(row["data"]).projects)
    return row


def _get_release(session, actor, asset, code, number):
    row = (
        session.execute(
            select(releases).where(*_key(releases, asset, code), releases.c.version == number)
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise not_found()
    data = DraftData.model_validate(row["data"])
    require_projects(session, actor, data.projects)
    return data


def _working(session, actor, asset, code, revision):
    row = _draft(session, actor, asset, code, locked=True)
    if row is None:
        raise not_found()
    if row["revision"] != revision:
        raise _conflict()
    return row, DraftData.model_validate(row["data"])


def save_draft(session, actor, asset, code, request):
    require_projects(session, actor, request.data.projects)
    if code in RULES[asset]:
        raise invalid_input("请使用独立规则编号，已冻结的内置规则保留原版本")
    if request.revision == 0:
        created = session.scalar(
            insert(drafts)
            .values(
                asset=asset,
                code=code,
                revision=1,
                data=request.data.model_dump(mode="json"),
                edited_by=actor,
            )
            .on_conflict_do_nothing()
            .returning(drafts.c.revision)
        )
        if created is None:
            if _draft(session, actor, asset, code) is None:
                raise not_found()
            raise _conflict()
        return 1
    row, data = _working(session, actor, asset, code, request.revision)
    _require_explicit_replacement(session, actor, asset, data, request.data)
    return _save(session, actor, row, request.data)


def _save(session, actor, row, data, **edits):
    revision = row["revision"] + 1
    session.execute(
        update(drafts)
        .where(*_key(drafts, row["asset"], row["code"]))
        .values(
            revision=revision,
            data=data.model_dump(mode="json"),
            edited_by=actor,
            **edits,
        )
    )
    return revision


def copy_history(session, actor, asset, code, request):
    row, data = _working(session, actor, asset, code, request.revision)
    historical = _get_release(session, actor, asset, code, request.historical_version)
    copied = data.model_copy(
        update={"config": historical.config, "description": historical.description}
    )
    _require_explicit_replacement(session, actor, asset, data, copied)
    return _save(session, actor, row, copied, copied_from=request.historical_version, changes=[])


def _fingerprint(session, actor, asset, row, data):
    rule, proof = validate_data(session, actor, asset, data)
    previous_proof = []
    if row["head"]:
        previous = _get_release(session, actor, asset, row["code"], row["head"])
        comparison = data.model_copy(update={"config": previous.config})
        old, source, target, previous_proof = scope_pairs(session, actor, asset, comparison)
        if any(set(fields_for(old)) - scope.permitted for scope in source) or (
            isinstance(old, Link)
            and any(set(old.target_keys) - scope.permitted for scope in target)
        ):
            raise invalid_input("当前权限不足以核对现行版本的字段")
    payload = {
        "configuration": data.model_dump(mode="json", exclude={"description"}),
        "proof": proof,
        "previous_proof": previous_proof,
        "compared_version": row["head"],
        "copied_from": row["copied_from"],
        "replacement_revision": max((change["revision"] for change in row["changes"]), default=0),
        "asset": asset,
    }
    return rule, sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def trial_draft(session, actor, asset, code, request):
    row, data = _working(session, actor, asset, code, request.revision)
    rule, fingerprint = _fingerprint(session, actor, asset, row, data)
    old = _get_release(session, actor, asset, code, row["head"]) if row["head"] else None
    report = run_comparison(session, actor, asset, data, rule, old)
    trial_id = uuid4()
    session.execute(
        insert(trials).values(
            id=trial_id,
            asset=asset,
            code=code,
            revision=row["revision"],
            fingerprint=fingerprint,
            data=data.model_dump(mode="json"),
            approved=report["approved"],
            result=report,
            created_by=actor,
        )
    )
    return {
        "trial_id": trial_id,
        "revision": row["revision"],
        "compared_version": row["head"] or None,
        **report,
    }


def _trial_row(session, asset, code, trial_id):
    return (
        session.execute(select(trials).where(*_key(trials, asset, code), trials.c.id == trial_id))
        .mappings()
        .one_or_none()
    )


def publish_draft(session, actor, asset, code, request):
    row, data = _working(session, actor, asset, code, request.revision)
    _, fingerprint = _fingerprint(session, actor, asset, row, data)
    trial = _trial_row(session, asset, code, request.trial_id)
    if trial is None or not trial["approved"] or trial["fingerprint"] != fingerprint:
        raise _conflict("执行依据或样本已变化，发布前请重新通过试运行")
    _check_evidence(session, actor, row["changes"])
    number = row["head"] + 1
    session.execute(
        insert(releases).values(
            asset=asset,
            code=code,
            version=number,
            draft_revision=row["revision"],
            data=data.model_dump(mode="json"),
            changes=row["changes"],
            copied_from=row["copied_from"],
            trial_id=request.trial_id,
            released_by=actor,
        )
    )
    revision = _save(session, actor, row, data, head=number, copied_from=None, changes=[])
    return {
        "version": number,
        "revision": revision,
        "trial_id": request.trial_id,
        "trial_revision": trial["revision"],
        "description_diff": _description_diff(trial, data),
    }


def _description_diff(trial, data):
    original = trial["data"]["description"]
    return {"before": original, "after": data.description} if original != data.description else None


def _check_evidence(session, actor, changes):
    for change in changes:
        require_projects(session, actor, set(change.get("projects", ())))
        if change.get("document_version_id"):
            document = session.get(DocumentVersion, UUID(change["document_version_id"]))
            if document is None:
                raise not_found()
            require_read(session, actor, scope_for(session, document))


def _visible_changes(session, actor, changes):
    visible = []
    for change in changes:
        try:
            _check_evidence(session, actor, [change])
        except IdentityError:
            continue
        visible.append(change)
    return visible


def _rules_by_side(asset, data):
    rule = compile_rule(asset, data.config)
    return {
        "source": fields_for(rule),
        "target": rule.target_keys if isinstance(rule, Link) else (),
    }


def _require_explicit_replacement(session, actor, asset, previous, proposed):
    try:
        old = _rules_by_side(asset, previous)
        new = _rules_by_side(asset, proposed)
        removed = {side: set(old[side]) - set(new[side]) for side in old}
        if not any(removed.values()):
            return
        _, prior_source, prior_target, _ = scope_pairs(session, actor, asset, previous)
        _, source, target, _ = scope_pairs(session, actor, asset, proposed)
    except ValueError as exc:
        raise invalid_input(str(exc)) from exc
    for side, scopes in (("source", prior_source + source), ("target", prior_target + target)):
        if any(
            item.catalog and removed[side].intersection(item.catalog.retired) for item in scopes
        ):
            raise invalid_input("停用字段须通过明确的替换操作并记录选择依据")


def _field_replacements(session, actor, asset, code, row, data):
    rule, source, target, _ = scope_pairs(session, actor, asset, data)
    original = row["copied_from"] or row["head"]
    prior = _get_release(session, actor, asset, code, original) if original else None
    prior_scopes = {"source": {}, "target": {}}
    if prior:
        _, previous_source, previous_target, _ = scope_pairs(session, actor, asset, prior)
        for side, scopes in (("source", previous_source), ("target", previous_target)):
            for scope in scopes:
                prior_scopes[side].setdefault(scope.project, set()).add(scope.version)
    result = []
    for side, scopes, fields in (
        ("source", source, fields_for(rule)),
        ("target", target, rule.target_keys if isinstance(rule, Link) else ()),
    ):
        for old in dict.fromkeys(fields):
            if not any(scope.catalog and old in scope.catalog.retired for scope in scopes):
                continue
            candidates = set.intersection(*(scope.active for scope in scopes))
            evidence = []
            for scope in scopes:
                expected = prior_scopes[side].get(scope.project)
                moves = [
                    move
                    for move in (scope.catalog.migrations if scope.catalog else [])
                    if move.old == old
                    and old in scope.permitted
                    and expected is not None
                    and move.source_version in expected
                ]
                if len(moves) == 1 and len(moves[0].targets) == 1:
                    evidence.append(
                        {
                            **moves[0].model_dump(),
                            "project_code": scope.project,
                            "target_version": scope.version,
                        }
                    )
            suggested = {item["targets"][0] for item in evidence}
            unique = (
                next(iter(suggested))
                if len(evidence) == len(scopes) and len(suggested) == 1
                else None
            )
            replacement = unique if unique in candidates else None
            result.append(
                {
                    "side": side,
                    "old": old,
                    "suggested": replacement,
                    "candidates": sorted(candidates),
                    "evidence": evidence if replacement else [],
                    "message": None if replacement else "缺少唯一适用的迁移依据，请手动选定字段",
                }
            )
    return result


def replace_field(session, actor, asset, code, request):
    row, data = _working(session, actor, asset, code, request.revision)
    option = next(
        (
            item
            for item in _field_replacements(session, actor, asset, code, row, data)
            if item["old"] == request.old and item["side"] == request.side
        ),
        None,
    )
    if option is None or request.new not in option["candidates"]:
        raise invalid_input("替代字段未发布、已停用或无使用权限")
    if request.suggested and option["suggested"] != request.new:
        raise invalid_input("迁移依据已变化，请重新核对建议")
    if not request.suggested and not request.reason:
        raise invalid_input("手动替换须填写业务理由")
    config = data.config.model_dump()
    keys = (
        ("field", "condition_field", "keys", "scope")
        if request.side == "source"
        else ("target_keys",)
    )
    for key in keys:
        value = config.get(key)
        if isinstance(value, list):
            config[key] = [request.new if item == request.old else item for item in value]
        elif value == request.old:
            config[key] = request.new
    changed = data.model_copy(update={"config": TypeAdapter(RuleConfig).validate_python(config)})
    try:
        compile_rule(asset, changed.config)
    except ValueError as exc:
        raise invalid_input(str(exc)) from exc
    note = {
        **request.model_dump(mode="json", exclude={"revision"}),
        "actor_id": str(actor),
        "projects": sorted(data.projects),
        "revision": row["revision"] + 1,
        "evidence": option["evidence"] if request.suggested else [],
    }
    _check_evidence(session, actor, [note])
    return _save(session, actor, row, changed, changes=row["changes"] + [note])


def inspect_draft(session, actor, asset, code):
    row = _draft(session, actor, asset, code)
    if row is None:
        return {
            "draft": None,
            "history": [],
            "differences": {},
            "trial": None,
            "validation": [],
            "replacements": [],
        }
    data = DraftData.model_validate(row["data"])
    history = []
    current = None
    for item in session.execute(
        select(releases).where(*_key(releases, asset, code)).order_by(releases.c.version.desc())
    ).mappings():
        historical = DraftData.model_validate(item["data"])
        try:
            require_projects(session, actor, historical.projects)
        except IdentityError:
            continue
        history.append(
            {
                "version": item["version"],
                "copied_from": item["copied_from"],
                "trial_id": item["trial_id"],
                "released_at": item["released_at"],
            }
        )
        if item["version"] == row["head"]:
            current = historical.config.model_dump()
    config = data.config.model_dump()
    differences = (
        {
            key: {"before": current.get(key), "after": config.get(key)}
            for key in sorted(current.keys() | config.keys())
            if current.get(key) != config.get(key)
        }
        if current is not None
        else {}
    )
    issues, replacement, trial_view = [], [], None
    try:
        replacement = _field_replacements(session, actor, asset, code, row, data)
        _, fingerprint = _fingerprint(session, actor, asset, row, data)
        trial = (
            session.execute(
                select(trials)
                .where(*_key(trials, asset, code), trials.c.fingerprint == fingerprint)
                .order_by(trials.c.created_at.desc(), trials.c.id.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        if trial:
            trial_view = {
                "id": trial["id"],
                "revision": trial["revision"],
                "approved": trial["approved"],
                "description_diff": _description_diff(trial, data),
                **trial["result"],
            }
    except (IdentityError, ValueError) as exc:
        issues.append(str(exc))
    return {
        "draft": {**row, "changes": _visible_changes(session, actor, row["changes"])},
        "history": history,
        "differences": differences,
        "trial": trial_view,
        "validation": issues,
        "replacements": replacement,
    }


def release_detail(session, actor, asset, code, number):
    data = _get_release(session, actor, asset, code, number)
    release = (
        session.execute(
            select(releases).where(*_key(releases, asset, code), releases.c.version == number)
        )
        .mappings()
        .one()
    )
    trial = _trial_row(session, asset, code, release["trial_id"])
    evidence = None
    context = {
        "head": number - 1,
        "code": code,
        "copied_from": release["copied_from"],
        "changes": release["changes"],
    }
    try:
        _, fingerprint = _fingerprint(session, actor, asset, context, data)
        if trial is not None and trial["fingerprint"] == fingerprint:
            evidence = {
                "id": trial["id"],
                "revision": trial["revision"],
                "description_diff": _description_diff(trial, data),
                **trial["result"],
            }
    except IdentityError:
        pass
    return {
        **release,
        "changes": _visible_changes(session, actor, release["changes"]),
        "trial": evidence,
    }
