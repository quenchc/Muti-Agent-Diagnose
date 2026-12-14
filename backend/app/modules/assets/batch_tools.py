from datetime import UTC
from uuid import uuid4

from pydantic import Field, ValidationError
from sqlalchemy import DateTime, Uuid, column, insert, literal, select, table
from sqlalchemy.dialects.postgresql import JSONB

from app.modules.assets import delivery_store
from app.modules.assets.delivery import calculate
from app.modules.assets.delivery_models import (
    Code,
    GroupBy,
    InputModel,
    ProjectDelivery,
    StatPeriod,
    StatRequest,
)
from app.modules.assets.preview import PreviewRequest, asset_preview_tool
from app.modules.assets.quality_admin_models import Snapshot
from app.modules.assets.quality_rule_validation import field_scopes
from app.modules.assets.quality_service import QualityRequest, quality_check
from app.modules.assets.template_schema import TEMPLATES
from app.modules.identity.errors import invalid_input, not_found
from app.modules.identity.security import normalize_slug

checks = table(
    "data_batch_check",
    column("id", Uuid),
    column("requirement_version_id", Uuid),
    column("checked_at", DateTime(timezone=True)),
    column("evidence", JSONB),
)
report_checks = table(
    "report_batch_check", column("report_version_id", Uuid), column("check_id", Uuid)
)


class BoundQualityRequest(InputModel):
    rule_id: Code
    rule_version: int | None = Field(default=None, strict=True, ge=1)


class BoundStatRequest(InputModel):
    period: StatPeriod
    group_by: GroupBy = "project"


def _source(manifest, asset):
    entry = manifest["assets"].get(asset) if manifest else None
    if not entry or entry["business_as_of"] != manifest["business_as_of"]:
        raise not_found()
    return entry


def require_batch_fields(session, actor, manifest, uses):
    for asset, fields in uses.items():
        entry = _source(manifest, asset)
        needed = set(fields)
        if not needed <= set(TEMPLATES[asset].fields):
            raise invalid_input("报告引用未登记的资产字段")
        snapshot = Snapshot(version=entry["version"], project_codes=manifest["project_codes"])
        if any(
            not needed <= scope.active for scope in field_scopes(session, actor, asset, snapshot)
        ):
            raise not_found()


def bound_preview(session, actor, manifest, asset, project_code):
    entry = _source(manifest, asset)
    project_code = normalize_slug(project_code)
    if project_code not in manifest["project_codes"]:
        raise not_found()
    result = asset_preview_tool(
        session,
        actor,
        asset,
        PreviewRequest(project_code=project_code, version=entry["version"]),
        allow_quality_only=manifest["kind"] == "anomaly",
    )
    return {
        **result,
        "data_batch_id": manifest["batch_id"],
        "business_as_of": manifest["business_as_of"],
    }


def bound_quality(session, actor, requirement_version_id, manifest, asset, data):
    entry = _source(manifest, asset)
    result = quality_check(
        session,
        actor,
        asset,
        QualityRequest(
            version=entry["version"],
            project_codes=manifest["project_codes"],
            **data.model_dump(),
        ),
        manifest=manifest,
    )
    check_id = uuid4()
    keys = (
        "asset_code",
        "asset_version",
        "target_asset",
        "target_version",
        "rule_id",
        "rule_version",
    )
    session.execute(
        insert(checks).values(
            id=check_id,
            requirement_version_id=requirement_version_id,
            checked_at=result["checked_at"],
            evidence={key: result[key] for key in keys if key in result},
        )
    )
    return {**result, "check_id": check_id}


def bind_report_checks(session, report_version_id, requirement_version_id, check_ids=None):
    source = select(checks.c.id).where(checks.c.requirement_version_id == requirement_version_id)
    if check_ids is not None:
        source = source.where(checks.c.id.in_(check_ids))
    selected = list(session.scalars(source))
    if check_ids is not None and set(selected) != set(check_ids):
        raise invalid_input("检查记录须属于当前报告的需求版本")
    if selected:
        session.execute(
            insert(report_checks).from_select(
                ("report_version_id", "check_id"),
                select(literal(report_version_id, Uuid), checks.c.id).where(
                    checks.c.id.in_(selected)
                ),
            )
        )


def check_history(session, report_version_id):
    rows = session.execute(
        select(checks.c.id, checks.c.checked_at, checks.c.evidence)
        .join(report_checks, report_checks.c.check_id == checks.c.id)
        .where(report_checks.c.report_version_id == report_version_id)
        .order_by(checks.c.checked_at, checks.c.id)
    )
    return [
        {"id": row.id, "checked_at": row.checked_at.astimezone(UTC), **row.evidence} for row in rows
    ]


def statistics_fields(manifest):
    uses = {
        "milestone": [
            "milestone_no",
            "first_commitment_date",
            "actual_completion_date",
            "status",
            "effective_due_date",
            "cancellation_effective_date",
        ]
    }
    history = manifest["assets"].get("delivery_history")
    if history and history["business_as_of"] == manifest["business_as_of"]:
        uses["delivery_history"] = [
            "milestone_no",
            "sequence_no",
            "event_type",
            "approved_on",
            "previous_due_date",
            "new_due_date",
            "cancellation_effective_date",
            "decision_ref",
        ]
    return uses


def bound_statistics(session, actor, manifest, data):
    entry = _source(manifest, "milestone")
    projects = manifest["project_codes"]
    evidence = manifest["delivery_batch_id"]
    request = StatRequest(
        batch_id=evidence or manifest["batch_id"], project_codes=projects, **data.model_dump()
    )
    try:
        period = request.business_period
    except ValidationError as exc:
        raise invalid_input("起始日期不能晚于结束日期") from exc
    if evidence:
        require_batch_fields(session, actor, manifest, statistics_fields(manifest))
        result = delivery_store.delivery_statistics(session, actor, request)
    else:
        result = calculate(
            period,
            manifest["business_as_of"],
            {code: ProjectDelivery(records=[]) for code in projects},
            data.group_by,
        )
    return {
        **result,
        "data_batch_id": manifest["batch_id"],
        "business_as_of": manifest["business_as_of"],
        "milestone_version": entry["version"],
        "coverage_batch_id": evidence,
    }
