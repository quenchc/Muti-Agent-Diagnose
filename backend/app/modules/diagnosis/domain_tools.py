"""Read-only B3 tools. The server owns projections, scope and the mapping rule."""

from collections import defaultdict
from typing import Literal

from sqlalchemy import select

from app.modules.assets import batch_tools
from app.modules.assets.mapping import resolve_project
from app.modules.assets.quality_admin_models import Snapshot
from app.modules.assets.quality_rule_validation import field_scopes
from app.modules.assets.template_schema import TEMPLATES, AssetCode
from app.modules.assets.template_store import records, scopes, versions
from app.modules.assets.templates import template_project_code
from app.modules.diagnosis.execution_types import AssetRef, ToolResult, ToolScope
from app.modules.diagnosis.schemas import Strict

MAPPING = "source_project_mapping"
KEYS = ("source_system", "source_project_no")
EXTRA_TOOLS = {"metadata", "mapping", "aggregate"}


class MetadataCall(Strict):
    tool: Literal["metadata"] = "metadata"
    asset: AssetCode


class MappingCall(Strict):
    tool: Literal["mapping"] = "mapping"
    asset: AssetCode
    rule_id: Literal["source_link"] = "source_link"


class AggregateCall(Strict):
    tool: Literal["aggregate"] = "aggregate"
    asset: Literal["milestone"] = "milestone"
    rule_id: Literal["project_delivery"] = "project_delivery"


def coverage(required, mappings):
    """Count distinct source keys, never rows, within one authorized snapshot."""
    targets = defaultdict(set)
    for system, code, project in required:
        targets[system, code].add(project)
    by_key = defaultdict(list)
    for row in mappings:
        by_key[row["source_system"], row["source_project_no"]].append(row)
    counts = dict(matched=0, missing=0, duplicates=0, invalid=0)
    for key, projects in targets.items():
        rows = by_key[key]
        if not all(key) or len(projects) != 1:
            reason = "invalid"
        elif not rows:
            reason = "missing"
        elif len(rows) > 1:
            reason = "duplicates"
        elif template_project_code(resolve_project(rows, *key)) not in projects:
            reason = "invalid"
        else:
            reason = "matched"
        counts[reason] += 1
    n = len(targets)
    return dict(**counts, required=n, percent=round(100 * counts["matched"] / n, 2) if n else None)


def _rows(session, manifest, asset, fields):
    version = manifest["assets"][asset]["version"]
    return session.execute(
        select(
            records.c.project_code, *(records.c.data[name].astext.label(name) for name in fields)
        ).where(
            records.c.asset_code == asset,
            records.c.version == version,
            records.c.project_code.in_(manifest["project_codes"]),
        )
    ).mappings()


def inspect_asset(session, actor, manifest, call):
    projects = manifest["project_codes"]
    asset = call.asset
    scope = ToolScope(project_codes=projects, data_batch_id=manifest["batch_id"], asset=asset)
    refs = []

    def incomplete(reason):
        return ToolResult(status="insufficient", scope=scope, limitations=[reason])

    for name in [asset, MAPPING] if isinstance(call, MappingCall) else [asset]:
        entry = manifest["assets"].get(name)
        if not entry or entry["business_as_of"] != manifest["business_as_of"]:
            return incomplete(f"{name} 缺少同批次同业务时点的登记依据")
        version = entry["version"]
        if name == asset:
            scope.asset_version = version
        available = set(
            session.scalars(
                select(scopes.c.project_code).where(
                    scopes.c.asset_code == name,
                    scopes.c.version == version,
                    scopes.c.project_code.in_(projects),
                )
            )
        )
        if available != set(projects):
            return incomplete(f"{name} 缺少范围内项目版本")
        refs.extend(AssetRef(project_code=p, asset=name, asset_version=version) for p in projects)
    if isinstance(call, MetadataCall):
        fields = [
            s.active
            for s in field_scopes(
                session, actor, asset, Snapshot(version=scope.asset_version, project_codes=projects)
            )
        ]
        scope.fields = sorted(set.intersection(*fields))
        if not scope.fields:
            return ToolResult(status="forbidden", scope=scope, limitations=["无共同可读字段"])
        data = {
            "fields": scope.fields,
            "restricted": set(scope.fields) != set(TEMPLATES[asset].fields),
        }
    elif isinstance(call, MappingCall):
        if MAPPING not in TEMPLATES[asset].parents:
            return incomplete("该资产没有登记源项目关联规则")
        dependencies = session.scalar(
            select(versions.c.dependencies).where(
                versions.c.asset_code == asset, versions.c.version == scope.asset_version
            )
        )
        mapping = manifest["assets"][MAPPING]
        if not dependencies or dependencies.get(MAPPING) != mapping["version"]:
            return incomplete("源资产与映射版本不匹配，不能跨版本混算")
        required_fields = (*KEYS, "project_id")
        mapping_fields = (*required_fields, "verification_status", "verification_ref")
        batch_tools.require_batch_fields(
            session, actor, manifest, {asset: required_fields, MAPPING: mapping_fields}
        )
        if any(
            not set(projects) <= set(manifest["assets"][name]["complete_projects"])
            for name in (asset, MAPPING)
        ):
            return incomplete("项目覆盖声明不足，不能确认完整分母")
        required = {
            (row["source_system"], row["source_project_no"], row["project_code"])
            for row in _rows(session, manifest, asset, KEYS)
        }
        if {p for _, _, p in required} != set(projects):
            return incomplete(
                "部分项目缺少必需编码，分母待确认" if required else "分母为空，覆盖率不适用"
            )
        data = coverage(required, _rows(session, manifest, MAPPING, mapping_fields))
        data["mapping_version"] = mapping["version"]
        if data["matched"] != data["required"]:
            return ToolResult(
                status="insufficient",
                scope=scope,
                data=data,
                evidence_refs=refs,
                limitations=["映射仅部分有效，不能认定完整覆盖"],
            )
    else:
        if not manifest.get("delivery_batch_id"):
            return ToolResult(
                status="no_result", scope=scope, limitations=["未登记可用的项目级交付聚合依据"]
            )
        batch_tools.require_batch_fields(
            session, actor, manifest, batch_tools.statistics_fields(manifest)
        )
        data = {
            "grain": "project",
            "metric": "delivery",
            "coverage_batch_id": manifest["delivery_batch_id"],
        }
    return ToolResult(status="ok", scope=scope, data=data, evidence_refs=refs)
