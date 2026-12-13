from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Integer, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.modules.evaluation.models import Corpus


class QuestionSession(Base):
    __tablename__ = "qa_session"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    project_codes: Mapped[list[str]] = mapped_column(ARRAY(Text))
    preference: Mapped[str] = mapped_column(Text, default="default")
    focus_project: Mapped[str | None] = mapped_column(Text)
    focus_system: Mapped[str | None] = mapped_column(Text)
    evaluation_corpus_id: Mapped[UUID | None] = mapped_column(ForeignKey(Corpus.id))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Question(Base):
    __tablename__ = "qa_question"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("qa_session.id"))
    submitted_text: Mapped[str] = mapped_column(Text)
    query: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Attempt(Base):
    __tablename__ = "qa_attempt"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    question_id: Mapped[UUID] = mapped_column(ForeignKey("qa_question.id"))
    number: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    state: Mapped[str] = mapped_column(Text, default="running")
    retrieval: Mapped[str | None] = mapped_column(Text)
    search: Mapped[dict] = mapped_column(JSONB)
    fingerprint: Mapped[str | None] = mapped_column(Text)
    sources: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    options: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    answer: Mapped[str | None] = mapped_column(Text)
    citations: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list)
    evaluation_capture: Mapped[dict | None] = mapped_column(JSONB)
