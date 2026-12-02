from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.modules.assets.quality_admin_models import DraftData, FieldCatalog, Snapshot, compile_rule
from app.modules.assets.quality_checks import Link, Required, fields_for
from app.modules.assets.quality_rule_tables import catalogs
from app.modules.assets.template_schema import RESTRICTED, TEMPLATES, AssetCode
from app.modules.assets.template_store import scopes, versions
from app.modules.identity.access import project_scope, readable_fields
from app.modules.identity.admin import lock_admin_changes
from app.modules.identity.errors import invalid_input, not_found
from app.modules.identity.models import ProjectField
from app.modules.identity.security import normalize_slug


@dataclass(frozen=True)
class FieldScope:
    asset: AssetCode
    version: str
    project: str
    permitted: set[str]
    catalog: FieldCatalog | None

    @property
    def active(self) -> set[str]:
        return self.permitted - set(self.catalog.retired if self.catalog else ())


def require_projects(session: Session, actor: UUID, codes: set[str]) -> None:
    allowed = project_scope(actor).subquery()
    if (
        set(
            session.scalars(select(allowed.c.project_code).where(allowed.c.project_code.in_(codes)))
        )
        != codes
    ):
        raise not_found()


def version_info(session: Session, actor: UUID, asset: AssetCode, snapshot: Snapshot):
    require_projects(session, actor, set(snapshot.project_codes))
    known = set(
        session.scalars(
            select(scopes.c.project_code).where(
                scopes.c.asset_code == asset,
                scopes.c.version == snapshot.version,
                scopes.c.project_code.in_(snapshot.project_codes),
            )
        )
    )
    if known != set(snapshot.project_codes):
        raise invalid_input("测试快照不可用或未包含所选项目")
    return session.execute(
        select(versions.c.digest, versions.c.dependencies).where(
            versions.c.asset_code == asset,
            versions.c.version == snapshot.version,
        )
    ).one()


def field_scopes(
    session: Session, actor: UUID, asset: AssetCode, snapshot: Snapshot
) -> list[FieldScope]:
    result = []
    for code in snapshot.project_codes:
        restricted = set(
            session.scalars(
                select(ProjectField.code).where(
                    ProjectField.project_code == code,
                    ProjectField.sensitivity == "restricted",
                )
            )
        )
        grants = readable_fields(session, actor, code)
        fields = set(TEMPLATES[asset].fields)
        allowed = (fields - (RESTRICTED | restricted)) | (fields & restricted & grants)
        catalog = session.scalar(
            select(catalogs.c.data).where(
                catalogs.c.asset == asset,
                catalogs.c.version == snapshot.version,
                catalogs.c.project_code == code,
            )
        )
        result.append(
            FieldScope(
                asset,
                snapshot.version,
                code,
                allowed,
                FieldCatalog.model_validate(catalog) if catalog else None,
            )
        )
    return result


def scope_pairs(session, actor, asset, data: DraftData):
    rule = compile_rule(asset, data.config)
    source, target, proof = [], [], []
    for snapshot in data.snapshots:
        info = version_info(session, actor, asset, snapshot)
        source.extend(field_scopes(session, actor, asset, snapshot))
        target_version, target_digest = None, None
        if isinstance(rule, Link):
            target_version = info.dependencies.get(rule.asset)
            if not target_version:
                raise invalid_input("测试快照缺少关联目标的配套版本")
            pinned = Snapshot(version=target_version, project_codes=snapshot.project_codes)
            target_digest = version_info(session, actor, rule.asset, pinned).digest
            target.extend(field_scopes(session, actor, rule.asset, pinned))
        proof.append(
            {
                "snapshot": snapshot.model_dump(),
                "digest": info.digest,
                "target_version": target_version,
                "target_digest": target_digest,
                "project_identifier_visibility": {
                    item.project: "project_id" in item.permitted
                    for item in source
                    if item.version == snapshot.version
                },
            }
        )
    return rule, source, target, proof


def validate_data(session, actor, asset, data):
    try:
        rule, source, target, proof = scope_pairs(session, actor, asset, data)
    except ValueError as exc:
        raise invalid_input(str(exc)) from exc
    operands = [(source, fields_for(rule))]
    if isinstance(rule, Link):
        operands.append((target, rule.target_keys))
    for scoped, fields in operands:
        for item in scoped:
            bad = sorted(set(fields) - item.active)
            if bad:
                raise invalid_input(f"字段已停用、未发布或无使用权限：{', '.join(bad)}")
    if (
        isinstance(rule, Required)
        and rule.placeholders
        and any(
            not item.catalog
            or set(rule.placeholders) - set(item.catalog.missing_values.get(rule.field, ()))
            for item in source
        )
    ):
        raise invalid_input("缺失占位词须来自各适用项目和版本的已发布字段字典")
    return rule, proof


def register_field_catalog(session: Session, catalog: FieldCatalog) -> None:
    lock_admin_changes(session)
    catalog.project_code = normalize_slug(catalog.project_code)
    fields = set(TEMPLATES[catalog.asset].fields)
    if any(
        field not in fields - set(catalog.retired)
        or field.endswith("_date")
        or field in {"approved_on", "size", "sequence_no"}
        for field in catalog.missing_values
    ):
        raise ValueError("缺失词表须绑定可用文本字段")
    for move in catalog.migrations:
        if move.old not in catalog.retired or set(move.targets) - (fields - set(catalog.retired)):
            raise ValueError("迁移记录须从停用字段指向已发布字段")
        exists = session.scalar(
            select(scopes.c.version).where(
                scopes.c.asset_code == catalog.asset,
                scopes.c.version == move.source_version,
                scopes.c.project_code == catalog.project_code,
            )
        )
        if not exists or move.source_version == catalog.version:
            raise ValueError("迁移记录须引用同项目的原资产版本")
    values = {
        "asset": catalog.asset,
        "version": catalog.version,
        "project_code": catalog.project_code,
        "data": catalog.model_dump(mode="json"),
    }
    result = session.execute(insert(catalogs).values(values).on_conflict_do_nothing())
    if not result.rowcount:
        old = session.scalar(
            select(catalogs.c.data).where(
                catalogs.c.asset == catalog.asset,
                catalogs.c.version == catalog.version,
                catalogs.c.project_code == catalog.project_code,
            )
        )
        if old != values["data"]:
            raise ValueError("该项目版本的字段目录已发布")
