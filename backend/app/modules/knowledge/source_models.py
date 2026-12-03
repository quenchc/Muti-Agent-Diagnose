from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import Date, DateTime, ForeignKey, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class SourceStatement(Base):
    __tablename__ = "knowledge_source_statement"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    version_id: Mapped[UUID]
    region_id: Mapped[str] = mapped_column(Text)
    topic: Mapped[str] = mapped_column(Text)
    fact_key: Mapped[str] = mapped_column(Text)
    source_kind: Mapped[str] = mapped_column(Text)
    value: Mapped[str] = mapped_column(Text)
    quote: Mapped[str] = mapped_column(Text)
    quote_start: Mapped[int]
    valid_from: Mapped[date] = mapped_column(Date)
    valid_until: Mapped[date | None] = mapped_column(Date)
    reviewed: Mapped[bool]
    replaces: Mapped[UUID | None] = mapped_column(ForeignKey("knowledge_source_statement.id"))
    registered_by: Mapped[UUID] = mapped_column(ForeignKey("account.id"))


class SourceRule(Base):
    __tablename__ = "knowledge_source_rule"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    topic: Mapped[str] = mapped_column(Text)
    version_no: Mapped[int]
    revision: Mapped[int]
    config: Mapped[dict] = mapped_column(JSONB)
    trial: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    edited_by: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    published_by: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
