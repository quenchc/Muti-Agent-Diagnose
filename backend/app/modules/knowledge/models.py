from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_document"

    id: Mapped[UUID] = mapped_column(ForeignKey("document.id"), primary_key=True)
    current_version_no: Mapped[int | None]


class KnowledgeVersion(Base):
    __tablename__ = "knowledge_version"

    id: Mapped[UUID] = mapped_column(ForeignKey("document_version.id"), primary_key=True)
    batch_id: Mapped[UUID]
    imported_by: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    system_code: Mapped[str | None] = mapped_column(Text)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    parse_state: Mapped[str] = mapped_column(Text, default="queued")
    parse_message: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(default=1)
    attempts: Mapped[int] = mapped_column(default=0)


class KnowledgeRegion(Base):
    __tablename__ = "knowledge_region"

    version_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_version.id"), primary_key=True)
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    position: Mapped[int]
    source: Mapped[dict] = mapped_column(JSONB)
    verification: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
