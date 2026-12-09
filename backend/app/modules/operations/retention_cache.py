"""Reclaim expired PDF caches and unreferenced immutable blobs."""

from sqlalchemy import text

from app.database import get_engine, session_scope
from app.modules.resources.storage import BlobUnavailable, configured_store

BLOB_LOCK = 451


def queue_blobs(session, digests):
    if digests:
        session.execute(
            text("""
                INSERT INTO retention_blob_gc (digest)
                SELECT unnest(CAST(:digests AS varchar[])) ON CONFLICT DO NOTHING
            """),
            {"digests": list(digests)},
        )


def _reclaim(store, engine):
    count = 0
    with engine.connect() as connection:
        acquired = connection.exec_driver_sql(
            "SELECT pg_try_advisory_lock(731148, %s)", (BLOB_LOCK,)
        ).scalar_one()
        if not acquired:
            return count
        try:
            candidates = (
                connection.exec_driver_sql("""
                SELECT digest FROM retention_blob_gc ORDER BY queued_at LIMIT 100
            """)
                .scalars()
                .all()
            )
            for digest in candidates:
                params = {"digest": digest}
                shared = connection.execute(
                    text("""
                        SELECT EXISTS (SELECT FROM document_version WHERE blob_digest = :digest
                            UNION ALL SELECT FROM report_version WHERE pdf_digest = :digest
                            UNION ALL SELECT FROM report_pdf_cache WHERE blob_digest = :digest)
                    """),
                    params,
                ).scalar_one()
                if not shared:
                    connection.execute(text("DELETE FROM file_blob WHERE digest = :digest"), params)
                    connection.commit()
                    try:
                        store.remove(digest)
                    except (BlobUnavailable, OSError):
                        # The durable queue survives a failed or interrupted unlink.
                        continue
                    count += 1
                connection.execute(
                    text("DELETE FROM retention_blob_gc WHERE digest = :digest"),
                    params,
                )
                connection.commit()
        finally:
            connection.rollback()
            connection.exec_driver_sql("SELECT pg_advisory_unlock(731148, %s)", (BLOB_LOCK,))
            connection.commit()
    return count


def cleanup(*, now=None):
    from app.modules.reports.export_service import cleanup_stale_pdf_cache

    with session_scope() as session:
        expired = cleanup_stale_pdf_cache(session, now=now)
    return {"expired_pdf": expired, "reclaimed_blobs": _reclaim(configured_store(), get_engine())}
