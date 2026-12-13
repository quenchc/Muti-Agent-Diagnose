from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Corpus(Base):
    __tablename__ = "evaluation_corpus"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    readable_scope: Mapped[dict] = mapped_column(JSONB)


class CorpusRegion(Base):
    __tablename__ = "evaluation_corpus_region"

    corpus_id: Mapped[UUID] = mapped_column(ForeignKey("evaluation_corpus.id"), primary_key=True)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_version.id"), primary_key=True)
    region_id: Mapped[str] = mapped_column(Text, primary_key=True)
    revision: Mapped[int]
    text_length: Mapped[int]
    text_hash: Mapped[str] = mapped_column(Text)


class ReviewCache(Base):
    __tablename__ = "evaluation_atomic_review"

    revision: Mapped[str] = mapped_column(Text, primary_key=True)
    input_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    decision: Mapped[dict] = mapped_column(JSONB)


class BenchmarkRelease(Base):
    __tablename__ = "evaluation_benchmark_release"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    corpus_id: Mapped[UUID] = mapped_column(ForeignKey("evaluation_corpus.id"))
    split: Mapped[str] = mapped_column(Text)
    manifest_hash: Mapped[str] = mapped_column(Text)
    watches: Mapped[list[dict]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BenchmarkRecheck(Base):
    __tablename__ = "evaluation_benchmark_recheck"

    release_id: Mapped[UUID] = mapped_column(
        ForeignKey("evaluation_benchmark_release.id"), primary_key=True
    )
    corpus_id: Mapped[UUID] = mapped_column(ForeignKey("evaluation_corpus.id"), primary_key=True)
    case_token: Mapped[str] = mapped_column(Text, primary_key=True)
    reasons: Mapped[list[str]] = mapped_column(JSONB)


class Plan(Base):
    __tablename__ = "evaluation_plan"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    release_id: Mapped[UUID] = mapped_column(ForeignKey("evaluation_benchmark_release.id"))
    system_version: Mapped[str]
    code_commit: Mapped[str | None]
    spending_limit: Mapped[Decimal]
    items: Mapped[list[dict]] = mapped_column(JSONB)
    projects: Mapped[list[str]] = mapped_column(JSONB)


class Batch(Base):
    __tablename__ = "evaluation_batch"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    plan_id: Mapped[UUID | None] = mapped_column(ForeignKey("evaluation_plan.id"))
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("account.id"))
    request_id: Mapped[UUID | None]
    ticket: Mapped[int | None]
    kind: Mapped[str]
    state: Mapped[str]
    pause_reason: Mapped[str | None]
    blocked_ceiling: Mapped[list[int] | None] = mapped_column(JSONB(none_as_null=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    detail_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_review: Mapped[bool] = mapped_column(server_default="false")
    group_summary: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    versions: Mapped[dict] = mapped_column(JSONB)


class Gate(Base):
    __tablename__ = "evaluation_gate"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("evaluation_batch.id"))
    config: Mapped[dict] = mapped_column(JSONB)
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Share(Base):
    __tablename__ = "evaluation_share"
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"), primary_key=True)
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("evaluation_batch.id"), primary_key=True)
    level: Mapped[str]


class BatchCase(Base):
    __tablename__ = "evaluation_batch_case"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("evaluation_batch.id"))
    case_key: Mapped[str]
    case_version: Mapped[str]
    ordinal: Mapped[int | None]
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metric_results: Mapped[dict] = mapped_column(JSONB)


class CaseDetail(Base):
    __tablename__ = "evaluation_case_detail"
    case_result_id: Mapped[UUID] = mapped_column(
        ForeignKey("evaluation_batch_case.id"), primary_key=True
    )
    payload: Mapped[dict] = mapped_column(JSONB)


class CostPreview(Base):
    __tablename__ = "evaluation_cost_preview"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("account.id"))
    plan_id: Mapped[UUID] = mapped_column(ForeignKey("evaluation_plan.id"))
    request_id: Mapped[UUID]
    scorer: Mapped[dict] = mapped_column(JSONB)
    estimate: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
