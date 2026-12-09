from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.database import session_scope
from app.modules.identity import admin, security
from app.modules.identity.errors import IdentityError
from app.modules.identity.models import Account

PREFIX = "/api/v1"
Slug = Annotated[str, Field(min_length=2, max_length=64)]
Label = Annotated[str, Field(min_length=1, max_length=120)]
Reason = Annotated[str, Field(min_length=1, max_length=500)]
Password = Annotated[str, Field(min_length=1, max_length=256)]


def require_same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    expected = f"{request.url.scheme}://{request.url.netloc}"
    if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin != expected:
        raise IdentityError("origin_denied", "请求来源与工作台地址不一致", 403)


router = APIRouter(prefix=PREFIX, dependencies=[Depends(require_same_origin)])


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginPayload(Payload):
    username: Slug
    password: Password


class PasswordPayload(Payload):
    current_password: Password
    new_password: Password


class AccountPayload(Payload):
    username: Slug
    reason: Reason


class AccountStatusPayload(Payload):
    active: bool
    reason: Reason


class ProjectPayload(Payload):
    code: Slug
    name: Label
    reason: Reason


class FieldPayload(Payload):
    code: Slug
    label: Label
    sensitivity: Literal["public", "internal", "restricted"]
    reason: Reason


class GrantPayload(Payload):
    account_id: UUID
    kind: Literal["role", "permission", "project", "field"]
    value: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")]
    access: Literal["read", "contribute"] | None = None
    enabled: bool
    reason: Reason


def _cookie_token(request: Request) -> str:
    token = request.cookies.get(security.COOKIE)
    if not token:
        raise security.required_authentication()
    return token


def _expected_account(request: Request) -> str | None:
    header = request.headers.get("x-cxo-account")
    if header is None and "origin" in request.headers:
        raise IdentityError("session_changed", "请刷新工作台并核对当前账号", 409)
    return header


def _issue_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        security.COOKIE,
        token,
        httponly=True,
        samesite="lax",
        path=PREFIX,
        secure=request.url.scheme == "https",
    )


@contextmanager
def _operation(
    request: Request,
    *,
    admin_write: bool = False,
    allow_password_change: bool = False,
    retention_confirmation: bool = False,
) -> Iterator[tuple[Session, Account]]:
    token = _cookie_token(request)
    with session_scope() as session:
        maintenance_read_only = getattr(request.state, "maintenance_read_only", False)
        if maintenance_read_only:
            session.connection().exec_driver_sql("SET TRANSACTION READ ONLY")
        if admin_write:
            admin.lock_admin_changes(session)
        actor = security.authenticated(
            session,
            token,
            allow_password_change=allow_password_change,
            refresh_activity=not maintenance_read_only,
        )
        if admin_write:
            security.verify_account_context(actor, _expected_account(request))
        if retention_confirmation:
            session.connection().exec_driver_sql("SELECT pg_advisory_xact_lock(731148, 452)")
        elif request.method not in {"GET", "HEAD", "OPTIONS"}:
            session.connection().exec_driver_sql("SELECT pg_advisory_xact_lock_shared(731148, 452)")
        yield session, actor


@router.post("/auth/login")
def login(request: Request, response: Response, data: LoginPayload):
    with session_scope() as session:
        result = security.login(session, data.username, data.password)
        if result:
            account, token = result
            view = security.account_view(session, account)
    if result is None:
        raise security.invalid_credentials()
    _issue_cookie(request, response, token)
    return view


@router.get("/auth/me")
def me(request: Request):
    with _operation(request, allow_password_change=True) as (session, actor):
        return security.account_view(session, actor)


@router.post("/auth/password")
def password(request: Request, response: Response, data: PasswordPayload):
    token = _cookie_token(request)
    with session_scope() as session:
        result = security.change_password(
            session,
            token,
            data.current_password,
            data.new_password,
            expected=_expected_account(request),
        )
        if result:
            account, new_token = result
            view = security.account_view(session, account)
    if result is None:
        raise security.invalid_credentials()
    _issue_cookie(request, response, new_token)
    return view


@router.post("/auth/logout", status_code=204)
def logout(request: Request):
    token = request.cookies.get(security.COOKIE)
    if token:
        with session_scope() as session:
            expected = _expected_account(request)
            if expected is not None:
                try:
                    actor = security.authenticated(session, token, allow_password_change=True)
                except IdentityError as error:
                    if error.code != "authentication_required":
                        raise
                else:
                    security.verify_account_context(actor, expected)
            security.end_session(session, token)
    response = Response(status_code=204)
    response.delete_cookie(
        security.COOKIE,
        path=PREFIX,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response


@router.get("/projects")
def projects(request: Request):
    with _operation(request) as (session, actor):
        return admin.member_projects(session, actor.id)


@router.get("/admin/accounts")
def accounts(request: Request):
    with _operation(request) as (session, actor):
        return admin.account_list(session, actor)


@router.post("/admin/accounts", status_code=201)
def add_account(request: Request, data: AccountPayload):
    with _operation(request, admin_write=True) as (session, actor):
        account = admin.create_account(
            session,
            data.username,
            None,
            actor=actor,
            action="account.create",
            reason=data.reason,
        )
        return security.account_view(session, account)


@router.patch("/admin/accounts/{account_id}")
def change_account(request: Request, account_id: UUID, data: AccountStatusPayload):
    with _operation(request, admin_write=True) as (session, actor):
        account = admin.set_account_active(session, actor, account_id, data.active, data.reason)
        return security.account_view(session, account)


@router.get("/admin/projects")
def list_projects(request: Request):
    with _operation(request) as (session, actor):
        return admin.project_list(session, actor)


@router.post("/admin/projects", status_code=201)
def add_project(request: Request, data: ProjectPayload):
    with _operation(request, admin_write=True) as (session, actor):
        project = admin.create_project(session, actor, data.code, data.name, data.reason)
        return admin.project_view(session, project)


@router.post("/admin/projects/{code}/fields", status_code=201)
def add_field(request: Request, code: str, data: FieldPayload):
    with _operation(request, admin_write=True) as (session, actor):
        field = admin.create_field(
            session, actor, code, data.code, data.label, data.sensitivity, data.reason
        )
        return admin.field_view(field)


@router.get("/admin/grants")
def grants(request: Request, account_id: UUID):
    with _operation(request) as (session, actor):
        return admin.grants_for_account(session, actor, account_id)


@router.post("/admin/grants", status_code=204)
def update_grants(request: Request, data: GrantPayload):
    with _operation(request, admin_write=True) as (session, actor):
        admin.set_grant(
            session,
            actor,
            data.account_id,
            data.kind,
            data.value,
            data.enabled,
            data.access,
            data.reason,
        )
    return Response(status_code=204)


@router.get("/admin/audit")
def list_audit(request: Request):
    with _operation(request) as (session, actor):
        return admin.audit_list(session, actor)
