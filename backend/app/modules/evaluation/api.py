from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from app.modules.evaluation import estimates, gates, human, results, scheduler
from app.modules.evaluation.models import Batch, CaseDetail, Plan, Share
from app.modules.identity import security
from app.modules.identity.access import has_permission
from app.modules.identity.api import (
    PREFIX,
    Payload,
    _expected_account,
    _operation,
    require_same_origin,
)
from app.modules.identity.errors import IdentityError, not_found
from app.modules.identity.models import Account

router = APIRouter(prefix=f"{PREFIX}/evaluation", dependencies=[Depends(require_same_origin)])


class Selection(Payload):
    plan_id: UUID
    request_id: UUID
    case_keys: list[str] | None = None
    group: Literal["qa", "diagnosis"] | None = None


class Submission(Selection):
    preview_id: UUID


class Resume(Payload):
    ticket: int


@router.get("/access")
def access(request: Request):
    with _operation(request) as (session, actor):
        allowed = has_permission(session, actor.id, "start_evaluation")
        return {
            "visible": allowed
            or bool(
                session.scalar(select(Share.batch_id).where(Share.actor_id == actor.id).limit(1))
            )
            or bool(session.scalar(select(Batch.id).where(Batch.actor_id == actor.id).limit(1)))
        }


@router.get("/batches")
def index(request: Request):
    with _operation(request) as (session, actor):
        allowed = has_permission(session, actor.id, "start_evaluation")
        plans = []
        if allowed:
            for plan in session.scalars(select(Plan).where(Plan.actor_id == actor.id)):
                try:
                    release = scheduler._access(session, actor.id, plan, check_items=False)
                except IdentityError:
                    continue
                plans.append(
                    {
                        "id": plan.id,
                        "release": release.id,
                        "split": release.split,
                        "system_version": plan.system_version,
                        "count": len(plan.items),
                        "items": [{"key": i["key"], "group": i["group"]} for i in plan.items]
                        if release.split == "development"
                        else [],
                        "groups": sorted({item["group"] for item in plan.items}),
                        "limit": str(plan.spending_limit.normalize()),
                    }
                )
        batches = session.scalars(
            select(Batch).where(Batch.actor_id == actor.id).order_by(Batch.ticket.desc())
        ).all()
        visible = [{**scheduler.view(b), "level": "owner", "kind": b.kind} for b in batches]
        for share in session.scalars(select(Share).where(Share.actor_id == actor.id)):
            try:
                batch, level, _ = results.read(session, actor.id, share.batch_id, detail=False)
            except IdentityError:
                continue
            visible.append(
                {
                    "id": batch.id,
                    "system_version": batch.versions["system"],
                    "level": level,
                    "kind": batch.kind,
                }
            )
        return {
            "allowed": allowed,
            "plans": plans,
            "batches": visible,
        }


@router.post("/batches/preview")
def preview(request: Request, data: Selection):
    with _operation(request) as (session, actor):
        security.verify_account_context(actor, _expected_account(request))
        return scheduler.preview(
            session, actor.id, data.plan_id, data.request_id, data.group, data.case_keys
        )


@router.post("/batches")
def submit(request: Request, data: Submission):
    with _operation(request) as (session, actor):
        security.verify_account_context(actor, _expected_account(request))
        return scheduler.submit(
            session,
            actor.id,
            data.plan_id,
            data.request_id,
            data.preview_id,
            data.group,
            data.case_keys,
        )


@router.post("/batches/{batch_id}/resume")
def resume(request: Request, batch_id: UUID, data: Resume):
    with _operation(request) as (session, actor):
        security.verify_account_context(actor, _expected_account(request))
        return scheduler.resume(session, actor.id, batch_id, data.ticket)


@router.get("/batches/{batch_id}")
def detail(request: Request, batch_id: UUID):
    with _operation(request) as (session, actor):
        batch, level, cases = results.read(session, actor.id, batch_id, detail=False)
        response = results.summary(batch, cases)
        if level == "summary":
            return response
        response.update(
            cases=cases,
            purged=batch.detail_purged_at is not None,
            label="独立验收"
            if batch.kind == "independent"
            else "开发集子集"
            if batch.versions.get("subset", batch.versions.get("group"))
            else "开发集",
            decisions=batch.group_summary.get("decisions"),
            blocked=batch.group_summary.get("blocked"),
            gate_id=batch.versions.get("gate_id"),
            observations=batch.group_summary.get("observations", []),
            commit=batch.versions.get("commit"),
            controls=batch.group_summary.get("controls"),
            diagnostic=batch.versions.get("diagnostic"),
            gates=batch.versions.get("gates"),
            scorer=batch.versions.get("scorer"),
            thresholds=batch.versions.get("thresholds"),
        )
        if level == "owner":
            estimate = dict(batch.versions.get("estimate") or {})
            if not has_permission(session, actor.id, "manage_budget"):
                estimate.pop("monthly_available", None)
            shares = session.execute(
                select(Account.username, Share.level)
                .join(Share, Share.actor_id == Account.id)
                .where(Share.batch_id == batch.id)
            )
            response.update(
                batch=scheduler.view(batch),
                estimate=estimate or None,
                charges=estimates.charges(session, batch_id),
                shares=[dict(r._mapping) for r in shares],
            )
        return response


class Sharing(Payload):
    username: str
    level: Literal["detail", "summary", "revoke"]


@router.post("/batches/{batch_id}/share")
def share(request: Request, batch_id: UUID, data: Sharing):
    with _operation(request) as (session, actor):
        security.verify_account_context(actor, _expected_account(request))
        return results.grant(session, actor.id, batch_id, data.username, data.level)


@router.get("/batches/{batch_id}/cases/{case_id}")
def case(request: Request, batch_id: UUID, case_id: UUID):
    with _operation(request) as (session, actor):
        batch, _, cases = results.read(session, actor.id, batch_id)
        if not any(row["id"] == case_id for row in cases):
            raise not_found()
        detail = session.get(CaseDetail, case_id)
        return {
            "purged": batch.detail_purged_at is not None,
            "payload": detail.payload if detail else None,
        }


@router.get("/batches/{batch_id}/compare/{other}")
def compare(request: Request, batch_id: UUID, other: UUID):
    with _operation(request) as (session, actor):
        return results.compare(session, actor.id, batch_id, other)


@router.get("/batches/{batch_id}/review")
def review(request: Request, batch_id: UUID):
    with _operation(request) as (session, actor):
        return human.page(session, actor.id, batch_id)


@router.get("/batches/{batch_id}/review/{case_id}")
def reviewing(request: Request, batch_id: UUID, case_id: UUID):
    with _operation(request) as (session, actor):
        return human.page(session, actor.id, batch_id, case_id)


@router.post("/batches/{batch_id}/review")
def submit_review(request: Request, batch_id: UUID, data: human.Action):
    with _operation(request) as (session, actor):
        security.verify_account_context(actor, _expected_account(request))
        return human.apply(session, actor.id, batch_id, data)


class Repair(Payload):
    case_id: UUID
    metric: str
    request_id: UUID


@router.post("/batches/{batch_id}/repair")
def repair(request: Request, batch_id: UUID, data: Repair):
    with _operation(request) as (session, actor):
        security.verify_account_context(actor, _expected_account(request))
        return scheduler.repair(
            session, actor.id, batch_id, data.case_id, data.metric, data.request_id
        )


@router.get("/batches/{batch_id}/calibration")
def calibration(request: Request, batch_id: UUID):
    with _operation(request) as (session, actor):
        return gates.calibration(session, actor.id, batch_id)[2]


@router.post("/batches/{batch_id}/freeze")
def freeze(request: Request, batch_id: UUID, data: gates.Approval):
    with _operation(request) as (session, actor):
        security.verify_account_context(actor, _expected_account(request))
        scheduler._lock(session)
        return gates.freeze(session, actor.id, batch_id, data)
