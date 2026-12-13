from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.modules.identity import audit, security
from app.modules.identity.access import PERMISSIONS, ROLES, account_roles, project_scope
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import (
    Account,
    AuditLog,
    FieldGrant,
    PermissionGrant,
    Project,
    ProjectField,
    ProjectGrant,
    RoleGrant,
)

GRANTS = {
    "role": (RoleGrant, RoleGrant.role),
    "permission": (PermissionGrant, PermissionGrant.permission),
    "project": (ProjectGrant, ProjectGrant.project_code),
    "field": (FieldGrant, FieldGrant.field_id),
}
SENSITIVITIES = {"public", "internal", "restricted"}
PROJECT_ACCESS = {"read", "contribute"}


def lock_admin_changes(session: Session) -> None:
    # Admission precedes account row locks for cross-account and local maintenance changes.
    session.execute(text("SELECT pg_advisory_xact_lock(731148, 202)"))


def require_admin(session: Session, actor: Account) -> None:
    if (
        not actor.active
        or actor.must_change_password
        or "admin" not in account_roles(session, actor.id)
    ):
        raise not_found()


def checked_text(value: str, label: str, limit: int) -> str:
    result = value.strip()
    if not result or len(result) > limit or "\x00" in result:
        raise invalid_input(f"{label}须为 1 至 {limit} 个字符")
    return result


def reason_text(value: str) -> str:
    return checked_text(value, "变更原因", 500)


def require_recovery_review(session: Session, account_id: UUID) -> None:
    if session.scalar(text("SELECT to_regclass('cxo_recovery.access_account')")) is None:
        return
    pending = session.scalar(
        text("""
            SELECT 1 FROM cxo_recovery.access_account
            WHERE account_id = :account_id AND reviewed_at IS NULL
        """),
        {"account_id": account_id},
    )
    if pending:
        raise IdentityError("restore_access_pending", "恢复账号须先通过访问复核", 409)


def _other_account(session: Session, actor: Account, account_id: UUID) -> Account:
    require_admin(session, actor)
    if actor.id == account_id:
        raise not_found()
    target = session.get(Account, account_id, with_for_update=True)
    if target is None:
        raise not_found()
    return target


def create_account(
    session: Session,
    username: str,
    password: str | None,
    *,
    actor: Account | None,
    action: str,
    reason: str,
) -> Account:
    if actor is not None:
        require_admin(session, actor)
        if password is not None:
            raise invalid_input("初始口令由本机维护者签发")
    username = security.validated_slug(username)
    reason = reason_text(reason)
    if session.scalar(select(Account.id).where(Account.username == username)):
        raise IdentityError("username_exists", "账号名已被使用", 409)
    password_hash = None
    if password is not None:
        security.validate_new_password(password)
        password_hash = security.HASHER.hash(password)
    account = Account(
        username=username, password_hash=password_hash, active=password_hash is not None
    )
    session.add(account)
    session.flush()
    audit.record(
        session,
        actor.id if actor else None,
        action,
        "account",
        account.id,
        reason,
        after={
            "username": username,
            "active": account.active,
            "must_change_password": True,
            "pending_enrollment": password_hash is None,
        },
    )
    return account


def account_list(session: Session, actor: Account) -> list[dict]:
    require_admin(session, actor)
    return [
        security.account_view(session, account)
        for account in session.scalars(select(Account).order_by(Account.username))
    ]


def set_account_active(
    session: Session, actor: Account, account_id: UUID, active: bool, reason: str
) -> Account:
    target = _other_account(session, actor, account_id)
    reason = reason_text(reason)
    if active:
        require_recovery_review(session, account_id)
        if target.password_hash is None:
            raise IdentityError("enrollment_required", "请由本机维护者签发初始口令", 409)
    if active != target.active:
        if not active:
            security.end_account_sessions(session, account_id)
        audit.record(
            session,
            actor.id,
            "account.update",
            "account",
            account_id,
            reason,
            before={"active": target.active},
            after={"active": active},
        )
        target.active = active
    return target


def project_view(session: Session, project: Project) -> dict:
    fields = session.scalars(
        select(ProjectField)
        .where(ProjectField.project_code == project.code)
        .order_by(ProjectField.code)
    )
    return {
        "code": project.code,
        "name": project.name,
        "fields": [field_view(field) for field in fields],
    }


def field_view(field: ProjectField) -> dict:
    return {
        "id": field.id,
        "code": field.code,
        "label": field.label,
        "sensitivity": field.sensitivity,
    }


def project_list(session: Session, actor: Account) -> list[dict]:
    require_admin(session, actor)
    return [
        project_view(session, project)
        for project in session.scalars(select(Project).order_by(Project.code))
    ]


def member_projects(session: Session, account_id: UUID) -> list[dict]:
    scope = project_scope(account_id).subquery()
    rows = session.execute(
        select(Project.code, Project.name, scope.c.access)
        .join(scope, scope.c.project_code == Project.code)
        .order_by(Project.code)
    )
    return [dict(row) for row in rows.mappings()]


def create_project(
    session: Session, actor: Account | None, code: str, name: str, reason: str
) -> Project:
    if actor is not None:
        require_admin(session, actor)
    code = security.validated_slug(code)
    name = checked_text(name, "项目名称", 120)
    reason = reason_text(reason)
    if session.get(Project, code) is not None:
        raise IdentityError("project_exists", "项目标识已被使用", 409)
    project = Project(code=code, name=name)
    session.add(project)
    audit.record(
        session,
        actor.id if actor else None,
        "project.create",
        "project",
        code,
        reason,
        after={"name": name},
    )
    session.flush()
    return project


def create_field(
    session: Session,
    actor: Account,
    project_code: str,
    code: str,
    label: str,
    sensitivity: str,
    reason: str,
) -> ProjectField:
    require_admin(session, actor)
    if (
        not security.SLUG_PATTERN.fullmatch(project_code)
        or session.get(Project, project_code) is None
    ):
        raise not_found()
    code = security.validated_slug(code)
    label = checked_text(label, "字段名称", 120)
    reason = reason_text(reason)
    if sensitivity not in SENSITIVITIES:
        raise invalid_input("字段敏感级别无效")
    if session.scalar(
        select(ProjectField.id).where(
            ProjectField.project_code == project_code, ProjectField.code == code
        )
    ):
        raise IdentityError("field_exists", "该项目已有同名字段", 409)
    field = ProjectField(project_code=project_code, code=code, label=label, sensitivity=sensitivity)
    session.add(field)
    session.flush()
    audit.record(
        session,
        actor.id,
        "project.field_create",
        "project_field",
        field.id,
        reason,
        after={
            "project_code": project_code,
            "code": code,
            "label": label,
            "sensitivity": sensitivity,
        },
    )
    return field


def grants_for_account(session: Session, actor: Account, account_id: UUID) -> list[dict]:
    require_admin(session, actor)
    if session.get(Account, account_id) is None:
        raise not_found()
    result = []
    for kind, (model, column) in GRANTS.items():
        for grant in session.scalars(
            select(model)
            .where(model.account_id == account_id, model.revoked_at.is_(None))
            .order_by(column)
        ):
            result.append(
                {
                    "kind": kind,
                    "value": str(getattr(grant, column.key)),
                    "access": grant.access if isinstance(grant, ProjectGrant) else None,
                }
            )
    return result


def set_grant(
    session: Session,
    actor: Account | None,
    account_id: UUID,
    kind: str,
    value: str,
    enabled: bool,
    access: str | None,
    reason: str,
) -> None:
    target = (
        _other_account(session, actor, account_id) if actor else session.get(Account, account_id)
    )
    if target is None:
        raise not_found()
    if enabled:
        require_recovery_review(session, account_id)
    reason = reason_text(reason)
    if kind not in GRANTS:
        raise invalid_input("授权类型无效")
    if kind == "role" and (value not in ROLES or (actor is not None and value == "admin")):
        raise not_found()
    if kind == "permission" and (
        value not in PERMISSIONS
        or (
            enabled
            and value != "start_evaluation"
            and "admin" not in account_roles(session, account_id)
        )
    ):
        raise not_found()
    if kind == "project":
        if session.get(Project, value) is None:
            raise not_found()
        if enabled and access not in PROJECT_ACCESS:
            raise invalid_input("请选择项目读取或参与权限")
    elif access is not None:
        raise invalid_input("访问级别仅适用于项目授权")
    key: str | UUID = value
    if kind == "field":
        try:
            key = UUID(value)
        except ValueError:
            raise not_found() from None
        field = session.get(ProjectField, key)
        if field is None or field.sensitivity != "restricted":
            raise not_found()

    model, column = GRANTS[kind]
    existing = session.scalar(
        select(model).where(
            model.account_id == account_id, model.revoked_at.is_(None), column == key
        )
    )
    if existing is None and not enabled:
        return
    if existing is not None and enabled and (kind != "project" or existing.access == access):
        return

    snapshot = {"kind": kind, "value": str(key)}
    before = None
    if existing is not None:
        before = {**snapshot, "access": getattr(existing, "access", None)}
        existing.revoked_at = security.now()
        session.flush()
        if kind == "permission" and value == "start_evaluation" and not enabled:
            from app.modules.evaluation.scheduler import revoke

            revoke(session, account_id)
        if kind == "project" and not enabled:
            from app.modules.resources.sharing import invalidate_project_shares

            invalidate_project_shares(session, actor.id if actor else None, account_id, value)
    after = None
    if enabled:
        payload = {column.key: key}
        if kind == "project":
            payload["access"] = access
        session.add(model(account_id=account_id, granted_by=actor.id if actor else None, **payload))
        after = {**snapshot, "access": access}
    audit.record(
        session,
        actor.id if actor else None,
        "grant.update",
        "account",
        account_id,
        reason,
        before=before,
        after=after,
    )


def audit_list(session: Session, actor: Account) -> list[dict]:
    require_admin(session, actor)
    return [
        {
            "actor_id": event.actor_id,
            "action": event.action,
            "object_type": event.object_type,
            "object_id": event.object_id,
            "before": event.before,
            "after": event.after,
            "reason": event.reason,
            "created_at": event.created_at,
        }
        for event in session.scalars(
            select(AuditLog).order_by(AuditLog.created_at.desc()).limit(100)
        )
    ]
