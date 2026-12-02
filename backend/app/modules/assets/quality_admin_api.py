from fastapi import APIRouter, Depends, Request

from app.modules.assets import quality_rule_admin as service
from app.modules.assets.delivery_models import Code
from app.modules.assets.quality_admin_models import (
    CopyDraft,
    DraftAction,
    PublishDraft,
    ReplaceField,
    ReviseDraft,
    Snapshot,
    condition_states,
)
from app.modules.assets.quality_rule_validation import field_scopes, version_info
from app.modules.assets.template_schema import LABELS, TEMPLATES, AssetCode
from app.modules.identity.api import PREFIX, _operation, require_same_origin
from app.modules.identity.errors import invalid_input

router = APIRouter(
    prefix=PREFIX + "/admin/quality-rules", dependencies=[Depends(require_same_origin)]
)


@router.get("")
def index(request: Request):
    with _operation(request) as (session, actor):
        service.require_manager(session, actor.id)
        return service.list_rules(session, actor.id)


@router.get("/options")
def options(
    request: Request,
    asset: AssetCode,
    version: Code,
    project_code: Code,
    target_asset: AssetCode | None = None,
):
    with _operation(request) as (session, actor):
        service.require_manager(session, actor.id)
        selected = Snapshot(version=version, project_codes=[project_code])
        info = version_info(session, actor.id, asset, selected)
        scope = field_scopes(session, actor.id, asset, selected)[0]
        target_fields = []
        if target_asset:
            target_version = info.dependencies.get(target_asset)
            if target_asset not in TEMPLATES[asset].parents or not target_version:
                raise invalid_input("所选测试快照缺少关联目标")
            target = Snapshot(version=target_version, project_codes=selected.project_codes)
            version_info(session, actor.id, target_asset, target)
            target_scope = field_scopes(session, actor.id, target_asset, target)[0]
            target_fields = [
                {"code": name, "label": LABELS[name]} for name in sorted(target_scope.active)
            ]
        return {
            "fields": [{"code": name, "label": LABELS[name]} for name in sorted(scope.active)],
            "states": condition_states(asset),
            "state_field": TEMPLATES[asset].state_field,
            "target_fields": target_fields,
            "targets": TEMPLATES[asset].parents,
            "missing_values": {
                name: values
                for name, values in (scope.catalog.missing_values.items() if scope.catalog else ())
                if name in scope.active
            },
        }


@router.get("/{asset}/{code}")
def detail(request: Request, asset: AssetCode, code: Code):
    with _operation(request) as (session, actor):
        service.require_manager(session, actor.id)
        return service.inspect_draft(session, actor.id, asset, code)


@router.get("/{asset}/{code}/releases/{number}")
def release(request: Request, asset: AssetCode, code: Code, number: int):
    with _operation(request) as (session, actor):
        service.require_manager(session, actor.id)
        return service.release_detail(session, actor.id, asset, code, number)


@router.put("/{asset}/{code}/draft")
def revise(request: Request, asset: AssetCode, code: Code, payload: ReviseDraft):
    with _operation(request, admin_write=True) as (session, actor):
        service.require_manager(session, actor.id)
        return {"revision": service.save_draft(session, actor.id, asset, code, payload)}


@router.post("/{asset}/{code}/copy")
def copy(request: Request, asset: AssetCode, code: Code, payload: CopyDraft):
    with _operation(request, admin_write=True) as (session, actor):
        service.require_manager(session, actor.id)
        return {"revision": service.copy_history(session, actor.id, asset, code, payload)}


@router.post("/{asset}/{code}/replace")
def replace(request: Request, asset: AssetCode, code: Code, payload: ReplaceField):
    with _operation(request, admin_write=True) as (session, actor):
        service.require_manager(session, actor.id)
        return {"revision": service.replace_field(session, actor.id, asset, code, payload)}


@router.post("/{asset}/{code}/trial")
def trial(request: Request, asset: AssetCode, code: Code, payload: DraftAction):
    with _operation(request, admin_write=True) as (session, actor):
        service.require_manager(session, actor.id)
        return service.trial_draft(session, actor.id, asset, code, payload)


@router.post("/{asset}/{code}/publish")
def publish(request: Request, asset: AssetCode, code: Code, payload: PublishDraft):
    with _operation(request, admin_write=True) as (session, actor):
        service.require_manager(session, actor.id)
        return service.publish_draft(session, actor.id, asset, code, payload)
