from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class ReportPdfCache(Base):
    __tablename__ = "report_pdf_cache"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    report_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("report_version.id", ondelete="CASCADE")
    )
    status_fingerprint: Mapped[str] = mapped_column(Text)
    permission_fingerprint: Mapped[str] = mapped_column(Text)
    blob_digest: Mapped[str] = mapped_column(String(64), ForeignKey("file_blob.digest"))
    exported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
