from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class GovernanceRule(Base):
    __tablename__ = "governance_rule"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    rule_type: Mapped[str] = mapped_column(Text)
    rule_code: Mapped[str] = mapped_column(Text)
    version_no: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(Text, default="draft")
    name: Mapped[str] = mapped_column(Text)
    scope: Mapped[dict] = mapped_column(JSONB)
    config: Mapped[dict] = mapped_column(JSONB)
    replaces: Mapped[UUID | None] = mapped_column(ForeignKey("governance_rule.id"))
    superseded_by: Mapped[UUID | None] = mapped_column(ForeignKey("governance_rule.id"))
    trial_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("governance_rule_trial.id"))
    edited_by: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    published_by: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GovernanceRuleTrial(Base):
    __tablename__ = "governance_rule_trial"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    rule_id: Mapped[UUID] = mapped_column(ForeignKey("governance_rule.id", ondelete="CASCADE"))
    rule_type: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    samples: Mapped[list[dict]] = mapped_column(JSONB)
    results: Mapped[list[dict]] = mapped_column(JSONB)
    passed: Mapped[bool] = mapped_column(Boolean)
    created_by: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
