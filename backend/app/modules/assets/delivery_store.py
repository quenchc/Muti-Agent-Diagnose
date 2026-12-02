import hashlib
import json
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import Date, Text, and_, column, select, table
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Session

from app.modules.assets.delivery import calculate
from app.modules.assets.delivery_models import DeliveryPublication, ProjectDelivery, StatRequest
from app.modules.identity.access import project_scope
from app.modules.identity.errors import invalid_input, not_found

versions = table(
    "delivery_asset_version",
    column("asset_version", Text),
    column("snapshot_date", Date),
    column("digest", Text),
)
records = table(
    "delivery_asset_project",
    column("asset_version", Text),
    column("project_code", Text),
    column("records", JSONB),
)
batches = table(
    "delivery_stat_batch",
    column("batch_id", Text),
    column("asset_version", Text),
    column("digest", Text),
)
scopes = table(
    "delivery_stat_scope",
    column("batch_id", Text),
    column("asset_version", Text),
    column("project_code", Text),
    column("evidence", JSONB),
)


class PublicationConflict(ValueError):
    pass


def _digest(data: dict) -> str:
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _register(session, target, key, values) -> bool:
    created = session.scalar(
        insert(target).values(values).on_conflict_do_nothing(index_elements=[key]).returning(key)
    )
    if created is not None:
        return True
    stored = session.scalar(select(target.c.digest).where(key == values[key.key]))
    if stored != values["digest"]:
        raise PublicationConflict(f"{key.key} {values[key.key]} 已登记且内容不同")
    return False


def publish_delivery_batch(session: Session, publication: DeliveryPublication) -> bool:
    """Register source evidence and a versioned batch from the local maintenance entry point."""
    asset_version, batch_id = publication.asset_version, publication.batch_id
    payload = publication.model_dump(mode="json")
    by_project = {
        code: sorted(rows, key=lambda row: row["milestone_no"])
        for code, rows in payload["records_by_project"].items()
    }
    new_version = _register(
        session,
        versions,
        versions.c.asset_version,
        {
            "asset_version": asset_version,
            "snapshot_date": publication.snapshot_date,
            "digest": _digest({"snapshot_date": payload["snapshot_date"], "records": by_project}),
        },
    )
    if new_version:
        session.execute(
            insert(records),
            [
                {"asset_version": asset_version, "project_code": code, "records": rows}
                for code, rows in sorted(by_project.items())
            ],
        )
    new_batch = _register(
        session,
        batches,
        batches.c.batch_id,
        {
            "batch_id": batch_id,
            "asset_version": asset_version,
            "digest": _digest({"asset_version": asset_version, "scope": payload["scope"]}),
        },
    )
    if new_batch:
        session.execute(
            insert(scopes),
            [
                {
                    "batch_id": batch_id,
                    "asset_version": asset_version,
                    "project_code": code,
                    "evidence": scope,
                }
                for code, scope in sorted(payload["scope"].items())
            ],
        )
    return new_batch


def delivery_statistics(session: Session, account_id: UUID, request: StatRequest) -> dict:
    try:
        period = request.business_period
    except ValidationError as exc:
        raise invalid_input("起始日期不能晚于结束日期") from exc
    selected = set(request.project_codes)
    allowed = project_scope(account_id).subquery()
    rows = session.execute(
        select(
            scopes.c.project_code,
            scopes.c.evidence,
            records.c.records,
            versions.c.snapshot_date,
            versions.c.asset_version,
        )
        .select_from(scopes)
        .join(allowed, scopes.c.project_code == allowed.c.project_code)
        .join(
            records,
            and_(
                scopes.c.asset_version == records.c.asset_version,
                scopes.c.project_code == records.c.project_code,
            ),
        )
        .join(versions, versions.c.asset_version == scopes.c.asset_version)
        .where(scopes.c.batch_id == request.batch_id, scopes.c.project_code.in_(selected))
    ).all()
    if {row.project_code for row in rows} != selected:
        raise not_found()
    projects = {
        row.project_code: ProjectDelivery(records=row.records, **row.evidence) for row in rows
    }
    return {
        "batch_id": request.batch_id,
        "asset_version": rows[0].asset_version,
        **calculate(period, rows[0].snapshot_date, projects, request.group_by),
    }
