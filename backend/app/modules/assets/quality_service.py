from datetime import UTC, datetime
from time import monotonic
from uuid import UUID

from pydantic import Field
from sqlalchemy import Text, and_, case, cast, func, literal, null, select, union_all
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.modules.assets.delivery_models import Code, InputModel
from app.modules.assets.quality_admin_models import DraftData, compile_rule
from app.modules.assets.quality_checks import (
    CheckLimit,
    Link,
    QualityRow,
    Target,
    check_time,
    evaluate,
    fields_for,
)
from app.modules.assets.quality_rule_tables import catalogs, releases
from app.modules.assets.quality_rules import RULE_VERSION, RULES
from app.modules.assets.template_schema import RESTRICTED, AssetCode
from app.modules.assets.template_store import records, scopes, versions
from app.modules.identity.access import project_scope, readable_field_scope
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import ProjectField
from app.modules.identity.security import normalize_slug

ROW_LIMIT = 200_000
TIME_LIMIT = 60
BATCH_PROJECT_LINK = Link(("project_id",), "project", ("project_id",))


class QualityRequest(InputModel):
    version: Code
    rule_id: Code
    project_codes: list[Code] = Field(min_length=1)
    rule_version: int | None = Field(default=None, strict=True, ge=1)


def _published_rule(session, asset, request, projects):
    frozen = RULES[asset].get(request.rule_id)
    if frozen is not None and request.rule_version is None:
        return frozen, RULE_VERSION
    query = select(releases.c.version, releases.c.data).where(
        releases.c.asset == asset,
        releases.c.code == request.rule_id,
    )
    if request.rule_version is not None:
        query = query.where(releases.c.version == request.rule_version)
    release = session.execute(query.order_by(releases.c.version.desc()).limit(1)).first()
    if release is None:
        raise not_found()
    data = DraftData.model_validate(release.data)
    if not projects <= data.projects:
        raise not_found()
    return compile_rule(asset, data.config), f"v{release.version}"


def _validate_operands(session, asset, version, projects, names, placeholders=None):
    found = list(
        session.scalars(
            select(catalogs.c.data).where(
                catalogs.c.asset == asset,
                catalogs.c.version == version,
                catalogs.c.project_code.in_(projects),
            )
        )
    )
    if any(set(names).intersection(record["retired"]) for record in found):
        raise invalid_input("所选资产版本含已停用字段，请使用匹配的规则版本")
    if placeholders and (
        len(found) != len(projects)
        or any(
            set(placeholders) - set(record.get("missing_values", {}).get(names[0], ()))
            for record in found
        )
    ):
        raise invalid_input("所选资产版本的缺失词表与规则不配套")


def _field_allowed(account_id: UUID, field: str):
    restricted = (
        select(ProjectField.id)
        .where(
            ProjectField.project_code == scopes.c.project_code,
            ProjectField.code == field,
            ProjectField.sensitivity == "restricted",
        )
        .correlate(scopes)
        .exists()
    )
    readable = (
        readable_field_scope(account_id, scopes.c.project_code)
        .where(
            ProjectField.code == field,
        )
        .correlate(scopes)
        .exists()
    )
    return (restricted & readable if field in RESTRICTED else ~restricted | readable).label(field)


def _set_deadline(session: Session, deadline: float) -> None:
    check_time(deadline)
    session.execute(
        select(
            func.set_config(
                "statement_timeout", str(max(1, int((deadline - monotonic()) * 1000))), True
            )
        )
    )


def _read_side(session, account, asset, version, projects, fields, budget, deadline):
    grants = project_scope(account).subquery()
    permissions = (
        select(scopes.c.project_code, *(_field_allowed(account, name) for name in fields))
        .select_from(scopes.join(grants, scopes.c.project_code == grants.c.project_code))
        .where(
            scopes.c.asset_code == asset,
            scopes.c.version == version,
            scopes.c.project_code.in_(projects),
        )
        .cte("quality_scope")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    payload = func.jsonb_build_object(
        *(
            part
            for name in fields
            for part in (
                cast(literal(name), Text),
                case((permissions.c[name], records.c.data[name])),
            )
        )
    ).label("payload")
    records_to_check = (
        select(*permissions.c, records.c.row_ref, records.c.row_no, records.c.source_line, payload)
        .select_from(
            permissions.join(
                records,
                and_(
                    records.c.asset_code == asset,
                    records.c.version == version,
                    records.c.project_code == permissions.c.project_code,
                ),
            )
        )
        .limit(budget + 1)
    )
    selected_scopes = select(
        *permissions.c,
        *(
            null().label(name)
            for name in (
                "row_ref",
                "row_no",
                "source_line",
                "payload",
            )
        ),
    )
    lookup = union_all(selected_scopes, records_to_check)
    _set_deadline(session, deadline)
    available = {}
    rows = []
    for item in session.execute(lookup).mappings():
        check_time(deadline)
        project = item["project_code"]
        allowed = available.setdefault(project, frozenset(name for name in fields if item[name]))
        if item["row_ref"] is not None:
            if len(rows) == budget:
                raise CheckLimit("检查超过 200,000 行扫描上限")
            rows.append(
                QualityRow(
                    str(item["row_ref"]),
                    project,
                    item["row_no"],
                    item["source_line"],
                    {name: item["payload"][name] for name in allowed},
                )
            )
    return rows, available


def quality_check(
    session: Session,
    account_id: UUID,
    asset: AssetCode,
    request: QualityRequest,
    *,
    manifest: dict | None = None,
) -> dict:
    deadline = monotonic() + TIME_LIMIT
    projects = {normalize_slug(code) for code in request.project_codes}
    if (
        manifest
        and asset == "milestone"
        and request.rule_id == "project_link"
        and request.rule_version is None
    ):
        rule, rule_version = BATCH_PROJECT_LINK, "m03-b6-v1"
    else:
        rule, rule_version = _published_rule(session, asset, request, projects)
    scope = {
        "asset_code": asset,
        "asset_version": request.version,
        "project_codes": sorted(projects),
        "rule_id": request.rule_id,
        "rule_version": rule_version,
        "checked_at": datetime.now(UTC),
    }
    if isinstance(rule, Link):
        scope["target_asset"] = rule.asset
    if manifest:
        scope.update(data_batch_id=manifest["batch_id"], business_as_of=manifest["business_as_of"])
    try:
        with session.begin_nested():
            timeout = session.scalar(select(func.current_setting("statement_timeout")))
            grants = project_scope(account_id).subquery()
            _set_deadline(session, deadline)
            authorized = set(
                session.scalars(
                    select(scopes.c.project_code)
                    .join(grants, scopes.c.project_code == grants.c.project_code)
                    .where(
                        scopes.c.asset_code == asset,
                        scopes.c.version == request.version,
                        scopes.c.project_code.in_(projects),
                    )
                )
            )
            if authorized != projects:
                raise not_found()
            if rule_version != RULE_VERSION:
                _validate_operands(
                    session,
                    asset,
                    request.version,
                    projects,
                    fields_for(rule),
                    getattr(rule, "placeholders", ()),
                )
            _set_deadline(session, deadline)
            source = session.execute(
                select(
                    versions.c.dependencies, versions.c.source_file, versions.c.quality_only
                ).where(
                    versions.c.asset_code == asset,
                    versions.c.version == request.version,
                )
            ).one()
            scope.update(source_file=source.source_file, quality_only=source.quality_only)
            fields = tuple(dict.fromkeys((*fields_for(rule), "project_id")))
            rows, accessible = _read_side(
                session, account_id, asset, request.version, projects, fields, ROW_LIMIT, deadline
            )
            if set(accessible) != projects:
                raise not_found()
            target, target_version = None, None
            if isinstance(rule, Link):
                target_projects = projects
                if manifest is None:
                    target_version = source.dependencies.get(rule.asset)
                else:
                    entry = manifest["assets"].get(rule.asset)
                    if not entry:
                        scope["target_limitation"] = "companion_missing"
                    elif entry["business_as_of"] != manifest["business_as_of"]:
                        scope["target_limitation"] = "business_as_of_mismatch"
                    else:
                        target_version = entry["version"]
                        target_projects = set(entry["complete_projects"]) & projects
                if target_version and rule_version != RULE_VERSION:
                    try:
                        _validate_operands(
                            session, rule.asset, target_version, projects, rule.target_keys
                        )
                    except IdentityError:
                        if manifest is None:
                            raise
                        scope["target_limitation"] = "target_fields_unavailable"
                        target_version = None
                if target_version:
                    target_rows, scope_fields = _read_side(
                        session,
                        account_id,
                        rule.asset,
                        target_version,
                        projects,
                        rule.target_keys,
                        ROW_LIMIT - len(rows),
                        deadline,
                    )
                    complete = {
                        code
                        for code, allowed in scope_fields.items()
                        if code in target_projects and set(rule.target_keys) <= allowed
                    }
                    target = Target(target_rows, complete)
            result = evaluate(rule, rows, target=target, deadline=deadline)
            session.execute(select(func.set_config("statement_timeout", timeout, True)))
            check_time(deadline)
            return {
                **scope,
                "status": "limited" if result["limitations"] else "completed",
                "summary": result,
                "target_version": target_version,
                "reason": None,
            }
    except CheckLimit as exc:
        return {**scope, "status": "incomplete", "summary": None, "reason": str(exc)}
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "57014":
            return {
                **scope,
                "status": "incomplete",
                "summary": None,
                "reason": "检查超过执行时间上限",
            }
        return {**scope, "status": "failed", "summary": None, "reason": "数据读取失败"}
