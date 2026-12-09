import argparse
import secrets
import sys
import warnings
from contextlib import contextmanager
from getpass import GetPassWarning, getpass

from psycopg import Error as DatabaseError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import session_scope
from app.modules.identity import admin, audit, security
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import Account, RoleGrant
from app.modules.operations.maintenance import writer
from app.modules.operations.schema import schema_status

DEMO_PROJECTS = {
    "demo-rd": "研发演示项目",
    "demo-prod": "生产演示项目",
    "demo-bridge": "研发生产衔接演示项目",
}
DEMO_ACCOUNTS = {
    "req_pm": (("requester",), ("demo-rd", "demo-bridge"), "contribute"),
    "req_prod": (("requester",), ("demo-prod",), "contribute"),
    "arch_1": (("architecture_reviewer",), tuple(DEMO_PROJECTS), "read"),
    "data_1": (("data_owner",), tuple(DEMO_PROJECTS), "read"),
    "data_2": (("data_owner",), tuple(DEMO_PROJECTS), "read"),
    "sec_1": (("security_reviewer",), tuple(DEMO_PROJECTS), "read"),
    "dual_1": (("data_owner", "security_reviewer"), tuple(DEMO_PROJECTS), "read"),
    "eval_1": ((), (), "read"),
    "viewer_rd": ((), ("demo-rd",), "read"),
}


@contextmanager
def account_write():
    with writer("local:account") as lease:
        if lease is None:
            raise IdentityError("maintenance_active", "系统正在维护，请稍后重试", 503)
        with session_scope() as session:
            yield session


def read_new_password(username: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass(f"{username} initial password: ")
        again = getpass("Confirm password: ")
    if password != again:
        raise invalid_input("两次输入的口令不一致")
    security.validate_new_password(password)
    return password


def initialize_admins(session: Session, names: tuple[str, str], passwords: tuple[str, str]) -> None:
    admin.lock_admin_changes(session)
    names = tuple(security.validated_slug(name) for name in names)
    if len(set(names)) != 2 or len(set(passwords)) != 2:
        raise invalid_input("两名管理员须使用独立的账号名和初始口令")
    if session.scalar(select(RoleGrant.id).where(RoleGrant.role == "admin").limit(1)):
        raise IdentityError("already_initialized", "管理员已初始化", 409)
    for username, password in zip(names, passwords, strict=True):
        account = admin.create_account(
            session, username, password, actor=None, action="account.init", reason="本机初始化"
        )
        admin.set_grant(session, None, account.id, "role", "admin", True, None, "本机初始化")


def recover_admin(session: Session, username: str, password: str, reason: str) -> None:
    admin.lock_admin_changes(session)
    security.validate_new_password(password)
    reason = admin.reason_text(reason)
    account = session.scalar(
        select(Account)
        .join(RoleGrant, RoleGrant.account_id == Account.id)
        .where(
            Account.username == security.normalize_slug(username),
            RoleGrant.role == "admin",
            RoleGrant.revoked_at.is_(None),
        )
        .with_for_update(of=Account)
    )
    if account is None:
        raise not_found()
    admin.require_recovery_review(session, account.id)
    if account.password_hash is not None and security.verify_password(
        account.password_hash, password
    ):
        raise invalid_input("恢复口令须与原口令不同")
    previous = {"active": account.active, "must_change_password": account.must_change_password}
    account.password_hash = security.HASHER.hash(password)
    account.active = True
    account.must_change_password = True
    account.failed_attempts = 0
    account.locked_until = None
    security.end_account_sessions(session, account.id)
    audit.record(
        session,
        None,
        "account.recover",
        "account",
        account.id,
        reason,
        before=previous,
        after={"active": True, "must_change_password": True},
    )


def issue_account(session: Session, username: str, password: str, reason: str) -> None:
    admin.lock_admin_changes(session)
    security.validate_new_password(password)
    reason = admin.reason_text(reason)
    account = session.scalar(
        select(Account)
        .where(Account.username == security.validated_slug(username))
        .with_for_update()
    )
    if account is None:
        raise not_found()
    admin.require_recovery_review(session, account.id)
    if account.password_hash is not None:
        raise IdentityError("already_enrolled", "该账号已签发初始口令", 409)
    account.password_hash = security.HASHER.hash(password)
    account.active = True
    account.must_change_password = True
    audit.record(
        session,
        None,
        "account.enroll",
        "account",
        account.id,
        reason,
        before={"active": False, "pending_enrollment": True},
        after={"active": True, "pending_enrollment": False, "must_change_password": True},
    )


def seed_demo(session: Session) -> dict[str, str]:
    admin.lock_admin_changes(session)
    administrators = session.scalars(
        select(Account.username)
        .join(RoleGrant, RoleGrant.account_id == Account.id)
        .where(RoleGrant.role == "admin", RoleGrant.revoked_at.is_(None))
    )
    if not {"admin_a", "admin_b"} <= set(administrators):
        raise invalid_input("请先初始化演示管理员 admin_a 和 admin_b")
    reason = "初始化演示账号与项目"
    for code, name in DEMO_PROJECTS.items():
        admin.create_project(session, None, code, name, reason)
    credentials = {}
    for username, (roles, projects, access) in DEMO_ACCOUNTS.items():
        credentials[username] = password = secrets.token_urlsafe(24)
        account = admin.create_account(
            session, username, password, actor=None, action="account.seed_demo", reason=reason
        )
        for role in roles:
            admin.set_grant(session, None, account.id, "role", role, True, None, reason)
        for project in projects:
            admin.set_grant(session, None, account.id, "project", project, True, access, reason)
        if username == "eval_1":
            admin.set_grant(
                session, None, account.id, "permission", "start_evaluation", True, None, reason
            )
    return credentials


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local account maintenance")
    commands = parser.add_subparsers(dest="command", required=True)
    initialize = commands.add_parser(
        "init-admins", help="Initialize two independent administrators"
    )
    initialize.add_argument("--user-a", default="admin_a")
    initialize.add_argument("--user-b", default="admin_b")
    commands.add_parser("seed-demo", help="Seed synthetic projects and user accounts")
    restore = commands.add_parser("recover-admin", help="Restore an existing administrator")
    restore.add_argument("username")
    restore.add_argument("--reason", required=True)
    enroll = commands.add_parser(
        "issue-account", help="Issue the first password to a pending account"
    )
    enroll.add_argument("username")
    enroll.add_argument("--reason", required=True)
    args = parser.parse_args(argv)

    status = schema_status()
    if not status.ready:
        print(f"Database maintenance required: {status.details()}", file=sys.stderr)
        return 1
    try:
        if args.command == "init-admins":
            names = (args.user_a, args.user_b)
            passwords = (read_new_password(names[0]), read_new_password(names[1]))
            with account_write() as session:
                initialize_admins(session, names, passwords)
            print("Initialized two administrators without project grants.")
        elif args.command == "recover-admin":
            password = read_new_password(args.username)
            with account_write() as session:
                recover_admin(session, args.username, password, args.reason)
            print("Restored the existing administrator. Set a new password after signing in.")
        elif args.command == "issue-account":
            password = read_new_password(args.username)
            with account_write() as session:
                issue_account(session, args.username, password, args.reason)
            print("Issued the first password. Deliver it directly to the account holder.")
        else:
            with account_write() as session:
                credentials = seed_demo(session)
            print("Synthetic accounts and initial passwords")
            for username, password in credentials.items():
                print(f"{username}\t{password}")
    except DatabaseError:
        print("Database operation failed.", file=sys.stderr)
        return 1
    except (IdentityError, GetPassWarning, EOFError) as error:
        print(str(error) or "An interactive terminal is required.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
