import json
from collections import deque
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Self
from uuid import uuid4

from pydantic import Field, model_validator
from sqlalchemy import Boolean, Integer, Text, Uuid, column, select, table
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Session

from app.modules.assets.delivery_models import Code, InputModel
from app.modules.assets.mapping import resolve_project
from app.modules.assets.template_schema import TEMPLATES, AssetCode
from app.modules.assets.templates import (
    TemplateError,
    TemplateRow,
    read_template,
    row_error,
    row_key,
    template_project_code,
)
from app.modules.identity.models import Project
from app.modules.identity.security import normalize_slug

versions = table(
    "asset_template_version",
    column("asset_code", Text),
    column("version", Text),
    column("source_file", Text),
    column("digest", Text),
    column("dependencies", JSONB),
    column("imported_at"),
    column("quality_only", Boolean),
)
scopes = table(
    "asset_template_scope",
    column("asset_code", Text),
    column("version", Text),
    column("project_code", Text),
)
records = table(
    "asset_template_row",
    column("asset_code", Text),
    column("version", Text),
    column("project_code", Text),
    column("row_no", Integer),
    column("row_ref", Uuid),
    column("source_line", Integer),
    column("data", JSONB),
)


class ImportManifest(InputModel):
    version: Code
    project_codes: Annotated[list[Code], Field(min_length=1)]
    files: Annotated[dict[AssetCode, str], Field(min_length=1)]
    references: dict[AssetCode, Code] = Field(default_factory=dict)

    @model_validator(mode="after")
    def distinct_sources(self) -> Self:
        if self.files.keys() & self.references.keys():
            raise ValueError("同一资产须选择本次模板或已登记版本")
        return self


def _check_relationships(
    assets: dict[AssetCode, list[TemplateRow]], imported, project_codes
) -> None:
    indexes = {
        asset: {row_key(TEMPLATES[asset], row): row.data for row in entries}
        for asset, entries in assets.items()
    }
    for asset, entries in imported.items():
        for row in entries:
            project = template_project_code(row.data["project_id"])
            if project is not None and project not in project_codes:
                raise row_error(asset, row.source_line, "项目不在登记范围内")
            _check_row(asset, row, indexes)


def _check_row(asset: AssetCode, row: TemplateRow, indexes: dict) -> None:
    data = row.data
    project = template_project_code(data["project_id"])
    if asset == "source_project_mapping" and project is not None:
        target = indexes.get("project", {}).get((project,))
        if target is None or target["project_type"] != data["project_type"]:
            raise row_error(asset, row.source_line, "映射引用的项目或项目类型无法核对")
        if (data["source_system"], target["project_type"]) in (
            ("RD", "production"),
            ("PROD", "research"),
        ):
            raise row_error(asset, row.source_line, "源系统与项目类型不匹配")
    if asset in {"milestone", "research_task", "production_batch", "quality_record"}:
        source = data["source_system"], data["source_project_no"]
        mapping = indexes.get("source_project_mapping", {}).get(source)
        if mapping is None or template_project_code(resolve_project([mapping], *source)) != project:
            raise row_error(asset, row.source_line, "缺少同项目的已核实映射")
        if (
            asset == "research_task"
            and source[0] != "RD"
            or asset in {"production_batch", "quality_record"}
            and source[0] != "PROD"
        ):
            raise row_error(asset, row.source_line, "资产与源系统不匹配")
    if asset == "quality_record" and (project, data["batch_no"]) not in indexes.get(
        "production_batch", {}
    ):
        raise row_error(asset, row.source_line, "未找到同项目的生产批次")
    if asset == "delivery_history" and (project, data["milestone_no"]) not in indexes.get(
        "milestone", {}
    ):
        raise row_error(asset, row.source_line, "未找到同项目的里程碑")


def _references(
    session: Session, refs: dict[AssetCode, str], available: dict[AssetCode, str]
) -> dict[AssetCode, list[TemplateRow]]:
    related = {}
    pending = deque(refs.items())
    while pending:
        asset, version = pending.popleft()
        if asset in related:
            continue
        scope = (
            versions.c.asset_code == asset,
            versions.c.version == version,
            versions.c.quality_only.is_(False),
        )
        dependencies = session.scalar(select(versions.c.dependencies).where(*scope))
        if dependencies is None:
            raise TemplateError(f"未找到配套资产版本 {asset}/{version}")
        for parent, parent_version in dependencies.items():
            if available.setdefault(parent, parent_version) != parent_version:
                raise TemplateError(
                    f"配套版本冲突，{asset}/{version} 依赖 {parent}/{parent_version}"
                )
            pending.append((parent, parent_version))
        related[asset] = [
            TemplateRow(line, data)
            for line, data in session.execute(
                select(records.c.source_line, records.c.data).where(
                    records.c.asset_code == asset,
                    records.c.version == version,
                )
            )
        ]
    return related


def register_asset_version(
    session, asset, version, path, rows, project_codes, dependencies, *, quality_only=False
):
    data = {
        "projects": project_codes,
        "dependencies": dependencies,
        "records": [{"line": row.source_line, "data": row.data} for row in rows],
    }
    digest = sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    created = session.scalar(
        insert(versions)
        .values(
            asset_code=asset,
            version=version,
            source_file=path.name,
            digest=digest,
            dependencies=dependencies,
            quality_only=quality_only,
        )
        .on_conflict_do_nothing(index_elements=[versions.c.asset_code, versions.c.version])
        .returning(versions.c.version)
    )
    if created is None:
        stored = session.execute(
            select(versions.c.digest, versions.c.quality_only).where(
                versions.c.asset_code == asset,
                versions.c.version == version,
            )
        ).one()
        if stored != (digest, quality_only):
            raise TemplateError(f"{asset} 版本 {version} 已登记且内容不同")
        return
    identity = {"asset_code": asset, "version": version}
    session.execute(insert(scopes), [{**identity, "project_code": code} for code in project_codes])
    if rows:
        session.execute(
            insert(records),
            [
                {
                    **identity,
                    "project_code": template_project_code(row.data["project_id"]),
                    "row_no": number,
                    "row_ref": uuid4(),
                    "source_line": row.source_line,
                    "data": row.data,
                }
                for number, row in enumerate(rows, start=1)
            ],
        )


def import_templates(session: Session, manifest: ImportManifest, base_dir: Path) -> dict[str, int]:
    """Validate fixed-template files and register one immutable version of each supplied asset."""
    paths = {asset: base_dir / source for asset, source in manifest.files.items()}
    imported = {asset: read_template(asset, path) for asset, path in paths.items()}
    selected = {normalize_slug(code) for code in manifest.project_codes}
    project_codes = sorted(selected)
    with session.begin_nested():
        registered = set(session.scalars(select(Project.code).where(Project.code.in_(selected))))
        if registered != selected:
            raise TemplateError("登记范围包含尚未创建的工作台项目")
        available = manifest.references | dict.fromkeys(imported, manifest.version)
        related = _references(session, manifest.references, available)
        _check_relationships(related | imported, imported, selected)
        for asset, rows in sorted(imported.items()):
            template = TEMPLATES[asset]
            pins = {parent: available[parent] for parent in template.parents if parent in available}
            ordered = sorted(rows, key=lambda row: row_key(template, row))
            register_asset_version(
                session, asset, manifest.version, paths[asset], ordered, project_codes, pins
            )
    return {asset: len(rows) for asset, rows in imported.items()}
