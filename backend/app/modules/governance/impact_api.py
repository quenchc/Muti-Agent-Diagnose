from uuid import UUID

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from app.modules.governance import impact as service
from app.modules.governance.impact import (
    ClarifyRuleRequest,
    ConfirmMappingRequest,
    ProposeMappingRequest,
    ReviseMappingRequest,
)
from app.modules.governance.impact_models import BasisImpactRecord, ClauseMappingRevision
from app.modules.governance.models import GovernanceRule
from app.modules.governance.rules_service import require_rule_manager
from app.modules.identity.api import PREFIX, _operation, require_same_origin
from app.modules.identity.errors import not_found
from app.modules.resources.models import RequirementVersion

impact_router = APIRouter(prefix=PREFIX, dependencies=[Depends(require_same_origin)])


@impact_router.get("/governance/rules/{rule_id}/impacts")
def list_rule_impacts(request: Request, rule_id: UUID):
    with _operation(request) as (session, actor):
        rule = session.get(GovernanceRule, rule_id)
        if rule is None:
            raise not_found()
        allowed = require_rule_manager(session, actor.id, rule.rule_type)
        if not set((rule.scope or {}).get("project_codes", [])) <= allowed:
            raise not_found()
        rows = list(
            session.scalars(
                select(BasisImpactRecord)
                .where(BasisImpactRecord.rule_id == rule.id)
                .order_by(BasisImpactRecord.created_at.desc(), BasisImpactRecord.id)
            )
        )
        ver_ids = {row.requirement_version_id for row in rows if row.requirement_version_id}
        ver_projects = (
            {
                ver.id: set(ver.project_codes or [])
                for ver in session.scalars(
                    select(RequirementVersion).where(RequirementVersion.id.in_(ver_ids))
                )
            }
            if ver_ids
            else {}
        )
        return [
            {
                "id": row.id,
                "requirement_version_id": row.requirement_version_id,
                "diagnosis_task_id": row.diagnosis_task_id,
                "report_version_id": row.report_version_id,
                "review_task_id": row.review_task_id,
                "verdict": row.verdict,
                "matched_fields": row.matched_fields,
                "missing_fields": row.missing_fields,
                "clarification_question": row.clarification_question,
                "summary": row.summary,
                "created_at": row.created_at,
            }
            for row in rows
            if not row.requirement_version_id
            or ver_projects.get(row.requirement_version_id, set()) <= allowed
        ]


@impact_router.post("/diagnoses/{task_id}/clarify-rule")
def clarify_rule(request: Request, task_id: UUID, payload: ClarifyRuleRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.clarify_rule_applicability(session, actor.id, task_id, payload.reply)


@impact_router.get("/admin/knowledge/clause-mappings")
def list_mappings(request: Request, old_version_id: UUID, new_version_id: UUID):
    with _operation(request) as (session, actor):
        return service.list_clause_mappings(session, actor.id, old_version_id, new_version_id)


@impact_router.post("/admin/knowledge/clause-mappings/propose", status_code=201)
def propose_mapping(request: Request, payload: ProposeMappingRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.propose_clause_mapping(
            session, actor.id, payload.old_version_id, payload.new_version_id
        )


@impact_router.post("/admin/knowledge/clause-mappings/{mapping_id}/confirm")
def confirm_mapping(request: Request, mapping_id: UUID, payload: ConfirmMappingRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.confirm_clause_mapping(session, actor.id, mapping_id, payload)


@impact_router.post("/admin/knowledge/clause-mappings/revise", status_code=201)
def revise_mapping(request: Request, payload: ReviseMappingRequest):
    with _operation(request, admin_write=True) as (session, actor):
        return service.revise_clause_mapping(session, actor.id, payload)


@impact_router.get("/admin/knowledge/clause-mappings/{mapping_id}")
def get_mapping(request: Request, mapping_id: UUID):
    with _operation(request) as (session, actor):
        mapping = session.get(ClauseMappingRevision, mapping_id)
        if mapping is None:
            raise not_found()
        service._require_knowledge_publisher(
            session, actor.id, mapping.old_version_id, mapping.new_version_id
        )
        return service._mapping_view(mapping)
