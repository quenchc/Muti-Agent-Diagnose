from uuid import UUID

from sqlalchemy.orm import Session

from app.modules.identity.models import AuditLog


def record(
    session: Session,
    actor_id: UUID | None,
    action: str,
    object_type: str,
    object_id: UUID | str,
    reason: str,
    *,
    before: dict | None = None,
    after: dict | None = None,
) -> None:
    session.add(
        AuditLog(
            actor_id=actor_id,
            action=action,
            object_type=object_type,
            object_id=str(object_id),
            before=before,
            after=after,
            reason=reason,
        )
    )
