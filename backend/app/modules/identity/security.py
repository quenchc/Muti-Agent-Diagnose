import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.modules.identity import audit
from app.modules.identity.access import account_roles
from app.modules.identity.errors import IdentityError, invalid_input
from app.modules.identity.models import Account, AuthSession

SESSION_IDLE = timedelta(hours=8)
LOCKOUT = timedelta(minutes=15)
ATTEMPT_LIMIT = 5
SLUG_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{1,47}\Z")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
HASHER = PasswordHasher(type=Type.ID)
DUMMY_HASH = HASHER.hash(secrets.token_urlsafe(32))
COOKIE = "cxo_session"


def now() -> datetime:
    return datetime.now(UTC)


def normalize_slug(value: str) -> str:
    return value.strip().lower()


def validated_slug(value: str) -> str:
    result = normalize_slug(value)
    if not SLUG_PATTERN.fullmatch(result):
        raise invalid_input("标识须为 2 至 48 位字母、数字、连字符或下划线")
    return result


def validate_new_password(password: str) -> None:
    if not 12 <= len(password) <= 256 or not password.strip():
        raise invalid_input("新口令须为 12 至 256 个字符")


def required_authentication() -> IdentityError:
    return IdentityError("authentication_required", "请登录后继续", 401)


def invalid_credentials() -> IdentityError:
    return IdentityError("invalid_credentials", "口令有误或账号暂不可登录", 401)


def verify_account_context(account: Account, expected: str | None) -> None:
    if expected is not None and str(account.id) != expected:
        raise IdentityError("session_changed", "浏览器中的账号已切换，请核对当前账号", 409)


def verify_password(encoded: str, password: str) -> bool:
    try:
        return HASHER.verify(encoded, password)
    except (InvalidHashError, VerificationError):
        return False


def verify_credential(session: Session, account: Account, password: str, when: datetime) -> bool:
    if account.locked_until is not None:
        if when < account.locked_until:
            return False
        account.locked_until = None
        account.failed_attempts = 0
    if account.password_hash is not None and verify_password(account.password_hash, password):
        account.failed_attempts = 0
        return True
    account.failed_attempts += 1
    if account.failed_attempts >= ATTEMPT_LIMIT:
        account.locked_until = when + LOCKOUT
        audit.record(
            session,
            None,
            "account.locked",
            "account",
            account.id,
            "连续口令校验失败",
            after={"locked_until": account.locked_until.isoformat()},
        )
    return False


def account_view(session: Session, account: Account) -> dict:
    return {
        "id": account.id,
        "username": account.username,
        "active": account.active,
        "must_change_password": account.must_change_password,
        "pending_enrollment": account.password_hash is None,
        "roles": account_roles(session, account.id),
    }


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _new_session(session: Session, account_id: UUID, when: datetime) -> str:
    session.execute(
        delete(AuthSession).where(
            AuthSession.account_id == account_id, AuthSession.last_seen_at <= when - SESSION_IDLE
        )
    )
    token = secrets.token_urlsafe(32)
    session.add(
        AuthSession(token_digest=_token_digest(token), account_id=account_id, last_seen_at=when)
    )
    return token


def login(session: Session, username: str, password: str) -> tuple[Account, str] | None:
    username = normalize_slug(username)
    if not SLUG_PATTERN.fullmatch(username):
        verify_password(DUMMY_HASH, password)
        return None
    account = session.scalar(select(Account).where(Account.username == username).with_for_update())
    if account is None or not account.active or account.password_hash is None:
        verify_password(DUMMY_HASH, password)
        return None
    when = now()
    if not verify_credential(session, account, password, when):
        return None
    if HASHER.check_needs_rehash(account.password_hash):
        account.password_hash = HASHER.hash(password)
    return account, _new_session(session, account.id, when)


def authenticated(
    session: Session,
    token: str,
    *,
    allow_password_change: bool = False,
    refresh_activity: bool = True,
) -> Account:
    if not TOKEN_PATTERN.fullmatch(token):
        raise required_authentication()
    digest = _token_digest(token)
    subject = select(AuthSession.account_id).where(AuthSession.token_digest == digest)
    query = select(Account).where(Account.id == subject.scalar_subquery())
    account = session.scalar(query.with_for_update() if refresh_activity else query)
    if account is None or not account.active or account.password_hash is None:
        raise required_authentication()
    when = now()
    active_session = session.get(AuthSession, digest, with_for_update=refresh_activity)
    if active_session is None or when - active_session.last_seen_at >= SESSION_IDLE:
        raise required_authentication()
    if account.must_change_password and not allow_password_change:
        raise IdentityError("password_change_required", "请先修改初始口令", 403)
    if refresh_activity:
        active_session.last_seen_at = max(when, active_session.last_seen_at)
    return account


def end_session(session: Session, token: str) -> None:
    if TOKEN_PATTERN.fullmatch(token):
        session.execute(delete(AuthSession).where(AuthSession.token_digest == _token_digest(token)))


def end_account_sessions(session: Session, account_id: UUID) -> None:
    session.execute(delete(AuthSession).where(AuthSession.account_id == account_id))


def change_password(
    session: Session, token: str, current: str, new: str, *, expected: str | None = None
) -> tuple[Account, str] | None:
    validate_new_password(new)
    account = authenticated(session, token, allow_password_change=True)
    verify_account_context(account, expected)
    when = now()
    if not verify_credential(session, account, current, when):
        return None
    if current == new:
        raise invalid_input("请选择与当前口令不同的新口令")
    was_temporary = account.must_change_password
    account.password_hash = HASHER.hash(new)
    account.must_change_password = False
    end_account_sessions(session, account.id)
    audit.record(
        session,
        account.id,
        "account.password_change",
        "account",
        account.id,
        "账号主动更新口令",
        before={"must_change_password": was_temporary},
        after={"must_change_password": False},
    )
    return account, _new_session(session, account.id, when)
