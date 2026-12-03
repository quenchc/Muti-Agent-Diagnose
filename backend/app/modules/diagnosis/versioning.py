from pydantic import ValidationError
from sqlalchemy import select

from app.modules.diagnosis.models import DiagnosisTask, Intake
from app.modules.diagnosis.schemas import Card
from app.modules.identity.errors import IdentityError, not_found
from app.modules.resources import access
from app.modules.resources.models import Requirement, RequirementDraft, RequirementVersion


def owned_requirement(session, actor_id, requirement_id, *, write=False):
    requirement = session.get(Requirement, requirement_id, with_for_update=write)
    if requirement is None or requirement.owner_id != actor_id:
        raise not_found()
    return requirement


def latest_version(session, actor_id, requirement_id, *, write=False):
    version = session.scalar(
        select(RequirementVersion)
        .where(RequirementVersion.requirement_id == requirement_id)
        .order_by(RequirementVersion.version_no.desc())
        .limit(1)
    )
    return require_version(session, actor_id, version, write=write)


def require_version(session, actor_id, version, *, write=False):
    if version is None:
        raise not_found()
    if write and not access.project_access(session, actor_id, version.project_codes, write=True):
        raise not_found()
    return access.require_read(session, actor_id, access.scope_for(session, version))


def card_for(version):
    return _as_card(version.fields, version.project_codes, version.data_batch_id)


def _as_card(fields, project_codes, batch_id):
    fields = {key: value for key, value in fields.items() if key in Card.model_fields}
    return Card.model_validate(fields | {"project_codes": project_codes, "batch_id": batch_id})


def follow_up_draft(session, actor_id, version):
    """Caller holds the requirement lock while finding or creating its latest draft."""
    existing = session.scalar(select(Intake).where(Intake.base_version_id == version.id))
    if existing:
        if existing.owner_id != actor_id:
            raise not_found()
        return existing
    original = session.scalar(
        select(Intake)
        .join(DiagnosisTask, DiagnosisTask.intake_id == Intake.id)
        .where(DiagnosisTask.requirement_version_id == version.id)
    )
    legacy = session.get(RequirementDraft, version.requirement_id) if original is None else None
    if legacy and legacy.base_version_id != version.id:
        legacy = None
    fields = legacy.fields if legacy else version.fields
    projects = legacy.project_codes if legacy else version.project_codes
    batch = legacy.data_batch_id if legacy else version.data_batch_id
    documents = (
        legacy.attachment_version_ids if legacy else access.attached_versions(session, version.id)
    )
    extras = {key: value for key, value in fields.items() if key not in Card.model_fields}
    if not access.project_access(session, actor_id, projects, write=True):
        raise not_found()
    try:
        card = _as_card(fields, projects, batch).model_dump(mode="json")
    except ValidationError:
        raise IdentityError(
            "legacy_draft_incompatible", "旧版需求字段格式与诊断需求卡不兼容，请先整理原草稿", 409
        ) from None
    if original:
        provenance = original.provenance
    elif documents:
        # Older reports can have attachment-derived fields without granular provenance.
        source = {"kind": "version", "attachment_dependencies": list(map(str, documents))}
        provenance = {field: source for field in fields if field in card}
        if extras:
            provenance["version_extras"] = source
    else:
        provenance = {}
    identity = {"id": legacy.requirement_id, "revision": legacy.revision} if legacy else {}
    draft = Intake(
        **identity,
        owner_id=actor_id,
        # Keep the original conversation available through the original completed intake.
        origin_key="",
        base_version_id=version.id,
        card=card,
        version_extras=extras,
        provenance=provenance,
        attachment_ids=documents,
    )
    session.add(draft)
    session.flush()
    return draft
