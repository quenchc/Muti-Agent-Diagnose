from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import ARRAY, BigInteger, DateTime, ForeignKey, String, Text, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, CleanupMarked

KNOWLEDGE_VISIBILITY = "knowledge"


class Requirement(Base):
    __tablename__ = "requirement"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))


class RequirementVersion(CleanupMarked, Base):
    __tablename__ = "requirement_version"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    requirement_id: Mapped[UUID] = mapped_column(ForeignKey("requirement.id"))
    version_no: Mapped[int]
    project_codes: Mapped[list[str]] = mapped_column(ARRAY(Text))
    fields: Mapped[dict] = mapped_column(JSONB)
    data_batch_id: Mapped[str | None] = mapped_column(Text)
    confirmed_by: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class RequirementDraft(Base):
    __tablename__ = "requirement_draft"

    requirement_id: Mapped[UUID] = mapped_column(ForeignKey("requirement.id"), primary_key=True)
    revision: Mapped[int]
    base_version_id: Mapped[UUID | None] = mapped_column(ForeignKey("requirement_version.id"))
    project_codes: Mapped[list[str]] = mapped_column(ARRAY(Text))
    fields: Mapped[dict] = mapped_column(JSONB)
    requires_data_batch: Mapped[bool]
    data_batch_id: Mapped[str | None] = mapped_column(Text)
    attachment_version_ids: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid))


class FileBlob(Base):
    __tablename__ = "file_blob"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    byte_size: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Document(Base):
    __tablename__ = "document"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    project_code: Mapped[str] = mapped_column(ForeignKey("project.code"))


class DocumentVersion(CleanupMarked, Base):
    __tablename__ = "document_version"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(ForeignKey("document.id"))
    version_no: Mapped[int]
    filename: Mapped[str] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(Text)
    blob_digest: Mapped[str] = mapped_column(ForeignKey("file_blob.digest"))
    visibility: Mapped[str] = mapped_column(Text)
    required_fields: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RequirementAttachment(Base):
    __tablename__ = "requirement_attachment"

    requirement_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("requirement_version.id"), primary_key=True
    )
    document_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_version.id"), primary_key=True
    )


class Report(Base):
    __tablename__ = "report"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    requirement_id: Mapped[UUID] = mapped_column(ForeignKey("requirement.id"))


class ReportVersion(CleanupMarked, Base):
    __tablename__ = "report_version"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    report_id: Mapped[UUID] = mapped_column(ForeignKey("report.id"))
    version_no: Mapped[int]
    requirement_version_id: Mapped[UUID] = mapped_column(ForeignKey("requirement_version.id"))
    sections: Mapped[dict] = mapped_column(JSONB)
    data_batch_fields: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    diagnosis_status: Mapped[str] = mapped_column(Text)
    evaluation_capture: Mapped[dict | None] = mapped_column(JSONB)
    pdf_digest: Mapped[str | None] = mapped_column(ForeignKey("file_blob.digest"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReportEvidence(Base):
    __tablename__ = "report_evidence"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    report_version_id: Mapped[UUID] = mapped_column(ForeignKey("report_version.id"))
    document_version_id: Mapped[UUID] = mapped_column(ForeignKey("document_version.id"))
    field_code: Mapped[str | None] = mapped_column(Text)


class VersionShare(Base):
    __tablename__ = "version_share"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    requirement_version_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("requirement_version.id")
    )
    document_version_id: Mapped[UUID | None] = mapped_column(ForeignKey("document_version.id"))
    report_version_id: Mapped[UUID | None] = mapped_column(ForeignKey("report_version.id"))
    recipient_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    shared_by: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    shared_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    revoke_reason: Mapped[str | None] = mapped_column(Text)


class ReviewTask(Base):
    __tablename__ = "review_task"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    report_version_id: Mapped[UUID] = mapped_column(ForeignKey("report_version.id"))
    status: Mapped[str] = mapped_column(Text, default="in_review")
    withdraw_reason: Mapped[str | None] = mapped_column(Text)
    withdrawn_by: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    close_reason: Mapped[str | None] = mapped_column(Text)
    superseded_by_version_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("requirement_version.id")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReviewItem(Base):
    __tablename__ = "review_item"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    task_id: Mapped[UUID] = mapped_column(ForeignKey("review_task.id"))
    role: Mapped[str] = mapped_column(Text)
    assignee_id: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    project_codes: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    status: Mapped[str] = mapped_column(Text, default="open")
    unassigned_reason: Mapped[str | None] = mapped_column(Text)
    reasons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    gaps: Mapped[list[str]] = mapped_column(JSONB, default=list)
    evidence_refs: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    rule_refs: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sla_business_days: Mapped[int] = mapped_column(default=3)
    active_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    elapsed_work_seconds: Mapped[int] = mapped_column(default=0)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    close_reason: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReviewItemEntry(Base):
    __tablename__ = "review_item_entry"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    review_item_id: Mapped[UUID] = mapped_column(ForeignKey("review_item.id", ondelete="CASCADE"))
    asset_code: Mapped[str] = mapped_column(Text)
    project_codes: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    reasons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    evidence_refs: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    gaps: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(Text, default="open")


class ReviewMaterial(Base):
    __tablename__ = "review_material"

    review_item_id: Mapped[UUID] = mapped_column(ForeignKey("review_item.id"), primary_key=True)
    document_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_version.id"), primary_key=True
    )


class ReviewOpinion(Base):
    __tablename__ = "review_opinion"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    review_item_id: Mapped[UUID] = mapped_column(ForeignKey("review_item.id"))
    entry_id: Mapped[UUID | None] = mapped_column(ForeignKey("review_item_entry.id"))
    asset_code: Mapped[str | None] = mapped_column(Text)
    author_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    action: Mapped[str] = mapped_column(Text)
    comments: Mapped[str] = mapped_column(Text)
    missing_materials: Mapped[list[str]] = mapped_column(JSONB, default=list)
    required_conditions: Mapped[list[str]] = mapped_column(JSONB, default=list)
    evidence_basis: Mapped[list[str]] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
