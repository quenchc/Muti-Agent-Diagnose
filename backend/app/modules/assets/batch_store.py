from collections import Counter
from collections.abc import Collection
from datetime import date
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import Boolean, Date, DateTime, Text, Uuid, column, delete, func, or_, select, table
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.orm import Session

from app.modules.assets import delivery_store
from app.modules.assets.delivery import commitment_at
from app.modules.assets.delivery_models import (
    Code,
    DeliveryEvent,
    DeliveryRecord,
    InputModel,
    Reference,
)
from app.modules.assets.template_schema import AssetCode
from app.modules.assets.template_store import records, scopes, versions
from app.modules.identity.access import project_scope
from app.modules.identity.admin import lock_admin_changes
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.security import normalize_slug

manifests = table(
    "data_batch",
    column("batch_id", Text),
    column("title", Text),
    column("kind", Text),
    column("business_as_of", Date),
    column("restricted", Boolean),
    column("delivery_batch_id", Text),
    column("published_at", DateTime(timezone=True)),
)
projects = table("data_batch_project", column("batch_id", Text), column("project_code", Text))
assets = table(
    "data_batch_asset",
    column("batch_id", Text),
    column("asset_code", Text),
    column("version", Text),
    column("business_as_of", Date),
    column("source_ref", Text),
    column("complete_projects", ARRAY(Text)),
)
defaults = table(
    "data_batch_current", column("project_codes", ARRAY(Text)), column("batch_id", Text)
)
readers = table("data_batch_reader", column("batch_id", Text), column("account_id", Uuid))


def project_codes(values: Collection[str]) -> list[str]:
    return sorted({normalize_slug(code) for code in values})


class BatchAsset(InputModel):
    version: Code
    business_as_of: date
    source_ref: Reference
    complete_projects: list[Code] = Field(default_factory=list)

    @model_validator(mode="after")
    def normalize_projects(self) -> Self:
        self.complete_projects = project_codes(self.complete_projects)
        return self


class BatchPublication(InputModel):
    batch_id: Code
    title: Reference
    kind: Literal["ordinary", "anomaly"] = "ordinary"
    business_as_of: date
    restricted: bool = False
    project_codes: list[Code] = Field(min_length=1)
    assets: dict[AssetCode, BatchAsset] = Field(min_length=1)
    delivery_batch_id: Code | None = None

    @model_validator(mode="after")
    def normalize_projects(self) -> Self:
        self.project_codes = project_codes(self.project_codes)
        return self


def _template_rows(session, scope, asset, version):
    return session.execute(
        select(records.c.project_code, records.c.data).where(
            records.c.asset_code == asset,
            records.c.version == version,
            records.c.project_code.in_(scope),
        )
    )


def _check_delivery_evidence(session, data):
    if not data.delivery_batch_id:
        return
    milestone = data.assets.get("milestone")
    evidence_rows = session.execute(
        select(
            delivery_store.scopes.c.project_code,
            delivery_store.versions.c.snapshot_date,
            delivery_store.records.c.records,
        )
        .select_from(delivery_store.scopes)
        .join(
            delivery_store.versions,
            delivery_store.scopes.c.asset_version == delivery_store.versions.c.asset_version,
        )
        .join(
            delivery_store.records,
            (delivery_store.records.c.asset_version == delivery_store.scopes.c.asset_version)
            & (delivery_store.records.c.project_code == delivery_store.scopes.c.project_code),
        )
        .where(
            delivery_store.scopes.c.batch_id == data.delivery_batch_id,
            delivery_store.scopes.c.project_code.in_(data.project_codes),
        )
    ).all()
    verified = {
        row.project_code for row in evidence_rows if row.snapshot_date == data.business_as_of
    }
    if (
        not milestone
        or milestone.business_as_of != data.business_as_of
        or not set(data.project_codes) <= verified
    ):
        raise invalid_input("交付覆盖依据须与清单业务时点及项目范围一致")
    fields = (
        "milestone_no",
        "status",
        "first_commitment_date",
        "actual_completion_date",
        "effective_due_date",
        "cancellation_effective_date",
    )
    paired, events = Counter(), Counter()
    event_fields = tuple(DeliveryEvent.model_fields)
    for row in evidence_rows:
        for item in row.records:
            record = DeliveryRecord.model_validate(item)
            due, cancellation, resolved = commitment_at(record, data.business_as_of)
            if not resolved:
                raise invalid_input("交付覆盖依据包含无法核实的到期日链")
            item = {
                **item,
                "effective_due_date": due.isoformat() if due else None,
                "cancellation_effective_date": cancellation.cancellation_effective_date.isoformat()
                if cancellation
                else None,
            }
            paired[row.project_code, *(item.get(field) for field in fields)] += 1
            for event in item["history"]:
                events[
                    row.project_code,
                    record.milestone_no,
                    *(event.get(field) for field in event_fields),
                ] += 1
    source = _template_rows(session, data.project_codes, "milestone", milestone.version)
    if (
        Counter((project, *(item.get(field) for field in fields)) for project, item in source)
        != paired
    ):
        raise invalid_input("交付覆盖依据与所选里程碑版本的明细不一致")
    history = data.assets.get("delivery_history")
    if history and history.business_as_of == data.business_as_of:
        source = _template_rows(session, data.project_codes, "delivery_history", history.version)
        actual = Counter(
            (project, item["milestone_no"], *(item.get(field) for field in event_fields))
            for project, item in source
        )
    else:
        actual = Counter()
    if actual != events:
        raise invalid_input("交付覆盖依据与所选交付变更历史不一致")


def publish_batch(session: Session, data: BatchPublication) -> None:
    lock_admin_changes(session)
    if session.scalar(select(manifests.c.batch_id).where(manifests.c.batch_id == data.batch_id)):
        raise IdentityError("data_batch_exists", "批次清单已发布，请另建新批次", 409)
    selected = set(data.project_codes)
    own_source = False
    for asset, entry in data.assets.items():
        matching = versions.c.asset_code == asset, versions.c.version == entry.version
        registered = session.execute(select(versions.c.quality_only).where(*matching)).first()
        if registered is None or (registered.quality_only and data.kind == "ordinary"):
            raise invalid_input("批次引用未登记的资产版本，或普通批次引用了命名异常版本")
        covered = set(
            session.scalars(
                select(scopes.c.project_code).where(
                    scopes.c.asset_code == asset, scopes.c.version == entry.version
                )
            )
        )
        if not set(entry.complete_projects) <= selected & covered or not selected & covered:
            raise invalid_input("资产版本缺少所声明的项目范围")
        own_source |= selected <= covered and entry.business_as_of == data.business_as_of
    if not own_source:
        raise invalid_input("至少一项资产版本须覆盖所选项目及批次业务时点")
    _check_delivery_evidence(session, data)
    session.execute(
        insert(projects),
        [{"batch_id": data.batch_id, "project_code": project} for project in data.project_codes],
    )
    session.execute(
        insert(assets),
        [
            {"batch_id": data.batch_id, "asset_code": asset, **entry.model_dump()}
            for asset, entry in data.assets.items()
        ],
    )
    session.execute(
        insert(manifests).values(**data.model_dump(exclude={"project_codes", "assets"}))
    )


def _covering(selected):
    return (
        select(projects.c.batch_id)
        .where(projects.c.project_code.in_(selected))
        .group_by(projects.c.batch_id)
        .having(func.count() == len(selected))
    )


def set_current_batch(session: Session, scope: Collection[str], batch_id: str | None) -> None:
    lock_admin_changes(session)
    selected = project_codes(scope)
    if not selected:
        raise invalid_input("设置当前批次须明确项目范围")
    if batch_id is None:
        session.execute(delete(defaults).where(defaults.c.project_codes == selected))
        return
    if not session.scalar(
        select(manifests.c.batch_id).where(
            manifests.c.batch_id == batch_id,
            manifests.c.kind == "ordinary",
            manifests.c.batch_id.in_(_covering(selected)),
        )
    ):
        raise invalid_input("当前批次须为覆盖所选项目的已发布普通批次")
    stmt = insert(defaults).values(project_codes=selected, batch_id=batch_id)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[defaults.c.project_codes], set_={"batch_id": batch_id}
        )
    )


def set_batch_access(session: Session, batch_id: str, actor: UUID, readable: bool) -> None:
    lock_admin_changes(session)
    if (
        session.scalar(select(manifests.c.restricted).where(manifests.c.batch_id == batch_id))
        is not True
    ):
        raise invalid_input("只有受限批次可配置单独的读取权限")
    if readable:
        session.execute(
            insert(readers).values(batch_id=batch_id, account_id=actor).on_conflict_do_nothing()
        )
    else:
        session.execute(
            delete(readers).where(readers.c.batch_id == batch_id, readers.c.account_id == actor)
        )


def _readable(session, actor, scope):
    selected = set(scope)
    grants = project_scope(actor).subquery()
    authorized = set(
        session.scalars(select(grants.c.project_code).where(grants.c.project_code.in_(selected)))
    )
    if not selected or authorized != selected:
        raise not_found()
    consent = select(readers.c.batch_id).where(readers.c.account_id == actor)
    return select(
        manifests.c.batch_id,
        manifests.c.title,
        manifests.c.kind,
        manifests.c.business_as_of,
        manifests.c.delivery_batch_id,
    ).where(
        manifests.c.batch_id.in_(_covering(selected)),
        or_(
            ~manifests.c.restricted,
            manifests.c.batch_id.in_(consent),
        ),
    )


def batch_selection(session, actor, scope, chosen=None, *, include_anomalies=False) -> dict:
    query = _readable(session, actor, scope)
    if not include_anomalies:
        query = query.where(or_(manifests.c.kind == "ordinary", manifests.c.batch_id == chosen))
    rows = session.execute(
        query.order_by(manifests.c.business_as_of.desc(), manifests.c.batch_id)
    ).mappings()
    choices = {
        row["batch_id"]: {k: v for k, v in row.items() if k != "delivery_batch_id"} for row in rows
    }
    current = session.scalar(
        select(defaults.c.batch_id).where(defaults.c.project_codes == project_codes(scope))
    )
    return {
        "current": choices.get(current),
        "selected": choices.get(chosen),
        "selection_unavailable": chosen is not None and chosen not in choices,
        "options": [row for row in choices.values() if row["kind"] == "ordinary"],
        "anomalies": [row for row in choices.values() if row["kind"] == "anomaly"]
        if include_anomalies
        else [],
    }


def require_selection(session, actor, scope, batch_id) -> None:
    query = _readable(session, actor, scope).where(manifests.c.batch_id == batch_id)
    if batch_id is None or session.execute(query).first() is None:
        raise IdentityError(
            "data_batch_reselect", "所选批次不可用，请刷新后重新选择可读取的批次", 409
        )


def newer_batch(session, actor, scope, batch_id):
    published = select(manifests.c.published_at).where(manifests.c.batch_id == batch_id)
    row = (
        session.execute(
            _readable(session, actor, scope)
            .where(
                manifests.c.kind == "ordinary",
                manifests.c.published_at > published.scalar_subquery(),
            )
            .order_by(manifests.c.published_at.desc(), manifests.c.batch_id)
            .limit(1)
        )
        .mappings()
        .first()
    )
    return {key: value for key, value in row.items() if key != "delivery_batch_id"} if row else None


def read_manifest(session, actor, scope, batch_id) -> dict:
    batch = (
        session.execute(_readable(session, actor, scope).where(manifests.c.batch_id == batch_id))
        .mappings()
        .first()
    )
    if batch is None:
        raise not_found()
    visible = (
        select(scopes.c.project_code)
        .where(
            scopes.c.asset_code == assets.c.asset_code,
            scopes.c.version == assets.c.version,
            scopes.c.project_code.in_(scope),
        )
        .exists()
    )
    entries = session.execute(
        select(assets).where(assets.c.batch_id == batch_id, visible).order_by(assets.c.asset_code)
    ).mappings()
    return {
        **batch,
        "project_codes": sorted(scope),
        "assets": {
            row["asset_code"]: {
                "version": row["version"],
                "business_as_of": row["business_as_of"],
                "source_ref": row["source_ref"],
                "complete_projects": sorted(set(row["complete_projects"]) & set(scope)),
            }
            for row in entries
        },
    }
