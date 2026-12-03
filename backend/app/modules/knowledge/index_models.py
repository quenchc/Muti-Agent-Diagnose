from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Computed, DateTime, ForeignKey, Text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from app.database import Base

DIMENSIONS = 1024
INDEX_SETTINGS = "m04-b2-v1"
TOP_K = 50


class Vector(UserDefinedType):
    cache_ok = True

    def get_col_spec(self, **_):
        return f"vector({DIMENSIONS})"


class KnowledgeIndex(Base):
    __tablename__ = "knowledge_index"

    version_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_version.id"), primary_key=True)
    revision: Mapped[int]
    settings: Mapped[str] = mapped_column(Text)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunk"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    version_id: Mapped[UUID]
    region_id: Mapped[str] = mapped_column(Text)
    position: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    locator: Mapped[dict] = mapped_column(JSONB)
    terms: Mapped[str] = mapped_column(Text)
    tsv: Mapped[str] = mapped_column(TSVECTOR, Computed("to_tsvector('simple'::regconfig, terms)"))
    embedding: Mapped[str | None] = mapped_column(Vector())
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    generation: Mapped[UUID]


class KnowledgeTerm(Base):
    __tablename__ = "knowledge_term"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    version_id: Mapped[UUID]
    region_id: Mapped[str] = mapped_column(Text)
    system_name: Mapped[str] = mapped_column(Text)
    canonical: Mapped[str] = mapped_column(Text)
    aliases: Mapped[list[str]] = mapped_column(ARRAY(Text))
    quote: Mapped[str] = mapped_column(Text)
    quote_start: Mapped[int]
    entry_key: Mapped[str] = mapped_column(Text)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
