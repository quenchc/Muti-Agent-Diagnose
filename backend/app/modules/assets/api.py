from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from app.modules.assets.delivery_models import Code, StatRequest
from app.modules.assets.delivery_store import delivery_statistics
from app.modules.assets.preview import PreviewRequest, asset_preview_tool, list_asset_versions
from app.modules.assets.quality_service import QualityRequest, quality_check
from app.modules.assets.template_schema import AssetCode
from app.modules.identity.api import PREFIX, _operation, require_same_origin

router = APIRouter(prefix=PREFIX, dependencies=[Depends(require_same_origin)])


@router.get("/assets")
def assets(request: Request, project_code: Code):
    with _operation(request) as (session, actor):
        return list_asset_versions(session, actor.id, project_code)


@router.get("/assets/{asset}/preview")
def asset_preview(request: Request, asset: AssetCode, data: Annotated[PreviewRequest, Query()]):
    with _operation(request) as (session, actor):
        return asset_preview_tool(session, actor.id, asset, data)


@router.post("/assets/milestone/stats/on_time_delivery")
def on_time_delivery(request: Request, data: StatRequest):
    with _operation(request) as (session, actor):
        return delivery_statistics(session, actor.id, data)


@router.post("/assets/{asset}/dq-results")
def asset_quality(request: Request, asset: AssetCode, data: QualityRequest):
    with _operation(request) as (session, actor):
        return quality_check(session, actor.id, asset, data)
