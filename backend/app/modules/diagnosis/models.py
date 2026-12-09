from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, DateTime, ForeignKey, Text, Uuid, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, CleanupMarked


class Intake(Base):
    __tablename__ = "diagnosis_intake"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    qa_session_id: Mapped[UUID | None] = mapped_column(ForeignKey("qa_session.id"))
    origin_key: Mapped[str] = mapped_column(Text)
    base_version_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("requirement_version.id"), unique=True
    )
    messages: Mapped[list[str]] = mapped_column(JSONB, default=list)
    revision: Mapped[int] = mapped_column(default=1)
    card: Mapped[dict] = mapped_column(JSONB)
    version_extras: Mapped[dict] = mapped_column(JSONB, default=dict)
    provenance: Mapped[dict] = mapped_column(JSONB, default=dict)
    conflicts: Mapped[dict] = mapped_column(JSONB, default=dict)
    attachment_ids: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid), default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DiagnosisTask(CleanupMarked, Base):
    __tablename__ = "diagnosis_task"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    intake_id: Mapped[UUID] = mapped_column(ForeignKey("diagnosis_intake.id"), unique=True)
    requirement_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("requirement_version.id"), unique=True
    )
    submitted_revision: Mapped[int]
    state: Mapped[str] = mapped_column(Text, default="queued")
    clarifications: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    event_sequence: Mapped[int] = mapped_column(BigInteger, default=0)
    progress: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    queued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    execution_generation: Mapped[int] = mapped_column(default=0)
    execution_inputs: Mapped[dict] = mapped_column(JSONB, default=dict)
    execution_lease: Mapped[UUID | None]
    execution_report_version_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("report_version.id")
    )
    basis_pause: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))


class DiagnosisCall(Base):
    __tablename__ = "diagnosis_call"

    task_id: Mapped[UUID] = mapped_column(
        ForeignKey("diagnosis_task.id", ondelete="CASCADE"), primary_key=True
    )
    call_key: Mapped[str] = mapped_column(Text, primary_key=True)
    attempt: Mapped[int]
    dispatched: Mapped[bool]
    result: Mapped[dict] = mapped_column(JSONB)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DiagnosisEvent(Base):
    __tablename__ = "diagnosis_event"

    task_id: Mapped[UUID] = mapped_column(
        ForeignKey("diagnosis_task.id", ondelete="CASCADE"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class QaAttachment(Base):
    __tablename__ = "qa_session_attachment"

    session_id: Mapped[UUID] = mapped_column(ForeignKey("qa_session.id"), primary_key=True)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("document_version.id"), primary_key=True)
