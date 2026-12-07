from decimal import Decimal
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from app.modules.diagnosis.schemas import Strict
from app.modules.identity.api import PREFIX, _operation, require_same_origin
from app.modules.models import budget

router = APIRouter(prefix=f"{PREFIX}/admin/budget", dependencies=[Depends(require_same_origin)])

Amount = Annotated[Decimal, Field(ge=0, max_digits=28, decimal_places=12, allow_inf_nan=False)]
Rate = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=6, allow_inf_nan=False)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Month = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-(?:0[1-9]|1[0-2])$")]


class LimitChange(Strict):
    limit: Amount
    expected_limit: Amount
    reason: Reason


class MonthlyChange(LimitChange):
    month: Month


class Settlement(Strict):
    actual: Amount
    evidence: Reason


class Price(Strict):
    source_url: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
    effective_from: AwareDatetime
    effective_until: AwareDatetime | None = None
    peak_cached: Rate
    peak_uncached: Rate
    peak_output: Rate
    off_peak_cached: Rate
    off_peak_uncached: Rate
    off_peak_output: Rate
    reason: Reason

    @model_validator(mode="after")
    def verify_price(self):
        url = urlsplit(self.source_url)
        if url.scheme != "https" or url.netloc != "api-docs.deepseek.com" or not url.path:
            raise ValueError("填写 DeepSeek 官方价格文档的 HTTPS 链接")
        if self.effective_until and self.effective_until <= self.effective_from:
            raise ValueError("单价失效时间须晚于生效时间")
        if not (
            self.peak_cached <= self.peak_uncached
            and self.off_peak_cached <= min(self.peak_cached, self.off_peak_uncached)
            and self.off_peak_uncached <= self.peak_uncached
            and self.off_peak_output <= self.peak_output
        ):
            raise ValueError("缓存命中及空闲单价须符合报价关系")
        return self


@router.get("/access")
def read_access(request: Request):
    with _operation(request) as (session, actor):
        return budget.permissions(session, actor.id)


@router.get("")
def read_budget(
    request: Request, month: Month | None = None, offset: Annotated[int, Query(ge=0)] = 0
):
    with _operation(request) as (session, actor):
        return budget.overview(session, actor.id, month, offset)


@router.patch("")
def update_budget(request: Request, data: MonthlyChange):
    with _operation(request, admin_write=True) as (session, actor):
        return budget.set_monthly(session, actor.id, data)


@router.get("/diagnoses/{task_id}")
def read_task(request: Request, task_id: UUID):
    with _operation(request) as (session, actor):
        return budget.read_task(session, actor.id, task_id)


@router.patch("/diagnoses/{task_id}")
def update_task(request: Request, task_id: UUID, data: LimitChange):
    with _operation(request, admin_write=True) as (session, actor):
        return budget.raise_limit(session, actor.id, task_id, data)


@router.post("/reconcile/{call_id}/{attempt}")
def reconcile(
    request: Request, call_id: UUID, attempt: Annotated[int, Path(ge=1, le=3)], data: Settlement
):
    with _operation(request, admin_write=True) as (session, actor):
        return budget.settle(session, actor.id, call_id, attempt, data)


@router.post("/prices", status_code=201)
def register_price(request: Request, data: Price):
    with _operation(request, admin_write=True) as (session, actor):
        return budget.add_price(session, actor.id, data)
