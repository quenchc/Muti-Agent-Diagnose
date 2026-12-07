from collections import defaultdict
from uuid import UUID

from pydantic import Field
from sqlalchemy import Text, and_, case, cast, column, func, literal, select, table
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Session

from app.modules.assets.delivery_models import Code, InputModel
from app.modules.assets.template_schema import LABELS, RESTRICTED, TEMPLATES, AssetCode
from app.modules.assets.template_store import records, scopes, versions
from app.modules.identity.access import can_access_project, project_scope, readable_field_scope
from app.modules.identity.errors import not_found
from app.modules.identity.models import ProjectField, ProjectGrant
from app.modules.identity.security import normalize_slug

MAX_PREVIEW = 10
configs = table("asset_preview_config", column("asset_code", Text), column("config", JSONB))


class PreviewRequest(InputModel):
    project_code: Code
    version: Code


class PreviewConfig(InputModel):
    columns: list[str]
    state_field: str | None = None
    state_order: list[str] = Field(default_factory=list)

    def validated_for(self, asset: AssetCode) -> "PreviewConfig":
        template = TEMPLATES[asset]
        if (
            not self.columns
            or len(self.columns) != len(set(self.columns))
            or set(self.columns) - set(template.fields)
        ):
            raise ValueError("固定预览列须来自资产模板，且不得重复")
        if self.state_field is None and self.state_order:
            raise ValueError("配置状态顺序前须选择状态字段")
        if self.state_field is not None and (
            self.state_field != template.state_field
            or len(self.state_order) != len(set(self.state_order))
            or set(self.state_order) - set(template.states)
        ):
            raise ValueError("状态字段及组间顺序须符合资产状态字典")
        return self


def save_preview_config(session: Session, asset: AssetCode, config: PreviewConfig) -> None:
    payload = config.validated_for(asset).model_dump()
    statement = insert(configs).values(asset_code=asset, config=payload)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[configs.c.asset_code],
            set_={"config": statement.excluded.config},
        )
    )


def _config(session: Session, asset: AssetCode) -> PreviewConfig:
    data = session.scalar(select(configs.c.config).where(configs.c.asset_code == asset))
    if data is not None:
        return PreviewConfig.model_validate(data).validated_for(asset)
    template = TEMPLATES[asset]
    return PreviewConfig(columns=list(template.preview), state_field=template.state_field)


def _project_access(account_id: UUID, project_code: str):
    return project_scope(account_id).where(ProjectGrant.project_code == project_code).exists()


def _field_permissions(account_id: UUID, project_code: str, fields: list[str]):
    restricted = (
        select(ProjectField.code)
        .where(
            ProjectField.project_code == project_code,
            ProjectField.sensitivity == "restricted",
        )
        .cte("restricted_fields")
    )
    readable = readable_field_scope(account_id, project_code).cte("readable_fields")
    declared = select(restricted.c.code)
    grants = select(readable.c.code)
    return (
        (
            (literal(field).in_(declared) & literal(field).in_(grants))
            if field in RESTRICTED
            else (literal(field).not_in(declared) | literal(field).in_(grants))
        ).label(f"read_{field}")
        for field in fields
    )


def list_asset_versions(
    session: Session, account_id: UUID, project_code: str, *, allow_quality_only: bool = False
) -> list[dict]:
    project_code = normalize_slug(project_code)
    if not can_access_project(session, account_id, project_code):
        raise not_found()
    statement = (
        select(scopes.c.asset_code, scopes.c.version)
        .select_from(scopes)
        .join(
            versions,
            and_(
                scopes.c.asset_code == versions.c.asset_code, scopes.c.version == versions.c.version
            ),
        )
        .where(
            scopes.c.project_code == project_code,
            _project_access(account_id, project_code),
            True if allow_quality_only else versions.c.quality_only.is_(False),
        )
        .order_by(scopes.c.asset_code, versions.c.imported_at.desc(), scopes.c.version)
    )
    visible = defaultdict(list)
    for asset, version in session.execute(statement):
        visible[asset].append(version)
    return [
        {"asset_code": asset, "label": TEMPLATES[asset].label, "versions": visible[asset]}
        for asset in TEMPLATES
        if asset in visible
    ]


def asset_preview_tool(
    session: Session,
    account_id: UUID,
    asset: AssetCode,
    request: PreviewRequest,
    *,
    sample_limit: int = MAX_PREVIEW,
    allow_quality_only: bool = False,
) -> dict:
    """The fixed read-only preview for both the workbench and agent tool callers."""
    if not 1 <= sample_limit <= MAX_PREVIEW:
        raise ValueError("预览上限须为 1 至 10 行")
    project_code = normalize_slug(request.project_code)
    config = _config(session, asset)
    fields = config.columns.copy()
    if config.state_field and config.state_field not in fields:
        fields.append(config.state_field)
    # Read permission flags, sample order, and projected values at one database snapshot.
    permissions = (
        select(*_field_permissions(account_id, project_code, fields))
        .select_from(
            scopes.join(
                versions,
                and_(
                    scopes.c.asset_code == versions.c.asset_code,
                    scopes.c.version == versions.c.version,
                ),
            )
        )
        .where(
            scopes.c.asset_code == asset,
            scopes.c.version == request.version,
            scopes.c.project_code == project_code,
            _project_access(account_id, project_code),
            True if allow_quality_only else versions.c.quality_only.is_(False),
        )
        .cte("preview_permissions")
    )
    values = func.jsonb_build_object(
        *(
            item
            for name in config.columns
            for item in (
                cast(literal(name), Text),
                case((permissions.c[f"read_{name}"], records.c.data[name])),
            )
        )
    )
    statement = select(
        *permissions.c, records.c.row_ref, values.label("visible_values")
    ).select_from(
        permissions.outerjoin(
            records,
            and_(
                records.c.asset_code == asset,
                records.c.version == request.version,
                records.c.project_code == project_code,
            ),
        )
    )
    if config.state_field:
        state = case(
            (permissions.c[f"read_{config.state_field}"], records.c.data[config.state_field].astext)
        )
        order = dict.fromkeys([*config.state_order, *TEMPLATES[asset].states])
        rank = case(
            {value: position for position, value in enumerate(order)}, value=state, else_=len(order)
        )
        turn = func.row_number().over(partition_by=state, order_by=records.c.row_no)
        statement = statement.order_by(turn, rank, state)
    rows = (
        session.execute(statement.order_by(records.c.row_no).limit(sample_limit)).mappings().all()
    )
    if not rows:
        raise not_found()
    visible = [name for name in config.columns if rows[0][f"read_{name}"]]
    grouped = config.state_field and rows[0][f"read_{config.state_field}"]
    return {
        "asset_code": asset,
        "version": request.version,
        "project_code": project_code,
        "sampling": "round_robin" if grouped else "stable_id",
        "columns": [{"code": code, "label": LABELS[code]} for code in visible],
        "rows": [
            {
                "row_ref": str(row["row_ref"]),
                "values": {name: row["visible_values"][name] for name in visible},
            }
            for row in rows
            if row["row_ref"] is not None
        ],
    }
