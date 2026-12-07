from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class ClauseMappingRevision(Base):
    __tablename__ = "clause_mapping_revision"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    old_version_id: Mapped[UUID] = mapped_column(ForeignKey("document_version.id"))
    new_version_id: Mapped[UUID] = mapped_column(ForeignKey("document_version.id"))
    revision_no: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, default="draft")
    entries: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    reason: Mapped[str] = mapped_column(Text, default="")
    previous_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("clause_mapping_revision.id")
    )
    created_by: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    confirmed_by: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BasisImpactRecord(Base):
    __tablename__ = "basis_impact_record"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_kind: Mapped[str] = mapped_column(Text)
    rule_id: Mapped[UUID | None] = mapped_column(ForeignKey("governance_rule.id"))
    mapping_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("clause_mapping_revision.id")
    )
    requirement_version_id: Mapped[UUID] = mapped_column(ForeignKey("requirement_version.id"))
    diagnosis_task_id: Mapped[UUID | None] = mapped_column(ForeignKey("diagnosis_task.id"))
    report_version_id: Mapped[UUID | None] = mapped_column(ForeignKey("report_version.id"))
    review_task_id: Mapped[UUID | None] = mapped_column(ForeignKey("review_task.id"))
    verdict: Mapped[str] = mapped_column(Text)
    matched_fields: Mapped[list[str]] = mapped_column(JSONB, default=list)
    missing_fields: Mapped[list[str]] = mapped_column(JSONB, default=list)
    clarification_question: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReviewPauseReason(Base):
    __tablename__ = "review_pause_reason"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    review_task_id: Mapped[UUID] = mapped_column(ForeignKey("review_task.id", ondelete="CASCADE"))
    source_kind: Mapped[str] = mapped_column(Text)
    source_ref_id: Mapped[UUID | None]
    mapping_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("clause_mapping_revision.id")
    )
    reason: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    paused_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by_mapping_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("clause_mapping_revision.id")
    )
    resolution_note: Mapped[str | None] = mapped_column(Text)
