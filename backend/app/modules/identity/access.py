from collections.abc import Callable, Collection
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.identity.models import (
    Account,
    FieldGrant,
    PermissionGrant,
    ProjectField,
    ProjectGrant,
    RoleGrant,
)

REVIEW_ROLES = frozenset({"architecture_reviewer", "data_owner", "security_reviewer"})
ROLES = REVIEW_ROLES | {"admin", "requester"}
PERMISSIONS = frozenset(
    {
        "manage_budget",
        "raise_task_limit",
        "publish_risk_rules",
        "publish_review_rules",
        "publish_source_rules",
        "publish_quality_rules",
        "publish_knowledge",
        "start_evaluation",
        "manage_work_calendar",
    }
)


def account_roles(session: Session, account_id: UUID) -> list[str]:
    return list(
        session.scalars(
            select(RoleGrant.role)
            .where(RoleGrant.account_id == account_id, RoleGrant.revoked_at.is_(None))
            .order_by(RoleGrant.role)
        )
    )


def has_permission(session: Session, account_id: UUID, permission: str) -> bool:
    if permission not in PERMISSIONS:
        return False
    account = session.get(Account, account_id)
    if not account or not account.active:
        return False
    if permission != "start_evaluation" and "admin" not in account_roles(session, account_id):
        return False
    return (
        session.scalar(
            select(PermissionGrant.id).where(
                PermissionGrant.account_id == account_id,
                PermissionGrant.permission == permission,
                PermissionGrant.revoked_at.is_(None),
            )
        )
        is not None
    )


def project_scope(account_id: UUID):
    return (
        select(ProjectGrant.project_code, ProjectGrant.access)
        .join(Account, Account.id == ProjectGrant.account_id)
        .where(
            ProjectGrant.account_id == account_id,
            ProjectGrant.revoked_at.is_(None),
            Account.active.is_(True),
        )
    )


def can_access_project(
    session: Session, account_id: UUID, project_code: str, *, write: bool = False
) -> bool:
    query = project_scope(account_id).where(ProjectGrant.project_code == project_code)
    if write:
        query = query.where(ProjectGrant.access == "contribute")
    return session.execute(query).first() is not None


def readable_field_scope(account_id: UUID, project_code: str):
    projects = project_scope(account_id).with_only_columns(ProjectGrant.project_code)
    restrictions = select(FieldGrant.field_id).where(
        FieldGrant.account_id == account_id, FieldGrant.revoked_at.is_(None)
    )
    return select(ProjectField.code).where(
        ProjectField.project_code == project_code,
        ProjectField.project_code.in_(projects),
        (ProjectField.sensitivity.in_(("public", "internal"))) | ProjectField.id.in_(restrictions),
    )


def readable_fields(session: Session, account_id: UUID, project_code: str) -> set[str]:
    return set(session.scalars(readable_field_scope(account_id, project_code)))


def select_reviewers(
    session: Session,
    submitter_id: UUID,
    project_codes: Collection[str],
    required_roles: Collection[str],
    *,
    eligible: Callable[[str, UUID], bool] | None = None,
) -> dict[str, UUID | None]:
    """Match independent reviewers with current access to every project in a version."""
    roles = sorted(set(required_roles))
    if not set(roles) <= REVIEW_ROLES:
        raise ValueError("Unsupported review role")
    if not project_codes or not roles:
        return dict.fromkeys(roles)
    projects = set(project_codes)
    authorized = (
        select(ProjectGrant.account_id)
        .where(ProjectGrant.project_code.in_(projects), ProjectGrant.revoked_at.is_(None))
        .group_by(ProjectGrant.account_id)
        .having(func.count(ProjectGrant.project_code) == len(projects))
    )
    candidates: dict[str, list[UUID]] = {role: [] for role in roles}
    for role, account in session.execute(
        select(RoleGrant.role, Account.id)
        .join(Account, Account.id == RoleGrant.account_id)
        .where(
            RoleGrant.role.in_(roles),
            RoleGrant.revoked_at.is_(None),
            Account.active.is_(True),
            Account.id != submitter_id,
            Account.id.in_(authorized),
        )
        .order_by(Account.username)
    ):
        if eligible is None or eligible(role, account):
            candidates[role].append(account)

    assigned: dict[UUID, str] = {}

    def match(role: str, visited: set[UUID]) -> bool:
        for account in candidates[role]:
            if account in visited:
                continue
            visited.add(account)
            previous = assigned.get(account)
            if previous is None or match(previous, visited):
                assigned[account] = role
                return True
        return False

    for role in roles:
        match(role, set())
    return dict.fromkeys(roles) | {role: account for account, role in assigned.items()}
