from uuid import UUID

from fastapi import APIRouter, Depends, Request

from app.modules.governance import rules_service as service
from app.modules.governance.schemas import (
    CreateRuleDraft,
    EditRuleDraft,
    EvaluateGovernanceRequest,
    PublishRuleRequest,
    RuleType,
    RunTrialRequest,
)
from app.modules.identity.api import PREFIX, _operation, require_same_origin

rules_router = APIRouter(prefix=f"{PREFIX}/rules", dependencies=[Depends(require_same_origin)])
governance_router = APIRouter(
    prefix=f"{PREFIX}/governance", dependencies=[Depends(require_same_origin)]
)


@rules_router.get("/access")
def rule_access(request: Request):
    with _operation(request) as (session, actor):
        return service.access_summary(session, actor.id)


@rules_router.get("/{rule_type}")
def list_rules(request: Request, rule_type: RuleType):
    with _operation(request) as (session, actor):
        return service.list_rules(session, actor.id, rule_type)


@rules_router.post("/{rule_type}", status_code=201)
def create_draft(request: Request, rule_type: RuleType, payload: CreateRuleDraft):
    with _operation(request, admin_write=True) as (session, actor):
        return service.create_draft(session, actor.id, rule_type, payload)


@rules_router.get("/{rule_type}/{rule_id}")
def get_rule(request: Request, rule_type: RuleType, rule_id: UUID):
    with _operation(request) as (session, actor):
        return service.get_rule(session, actor.id, rule_type, rule_id)


@rules_router.patch("/{rule_type}/{rule_id}")
def edit_draft(request: Request, rule_type: RuleType, rule_id: UUID, payload: EditRuleDraft):
    with _operation(request, admin_write=True) as (session, actor):
        return service.edit_draft(session, actor.id, rule_type, rule_id, payload)


@rules_router.post("/{rule_type}/{rule_id}/trial-run")
def trial_run(request: Request, rule_type: RuleType, rule_id: UUID, payload: RunTrialRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.run_trial(session, actor.id, rule_type, rule_id, payload)


@rules_router.post("/{rule_type}/{rule_id}/publish")
def publish(request: Request, rule_type: RuleType, rule_id: UUID, payload: PublishRuleRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.publish_rule(session, actor.id, rule_type, rule_id, payload)


@governance_router.post("/evaluate")
def evaluate(request: Request, payload: EvaluateGovernanceRequest):
    with _operation(request) as (session, actor):
        result = service.evaluate_governance(
            session, actor.id, payload.facts, submitter_id=payload.submitter_id
        )
        return result.model_dump(mode="json")
