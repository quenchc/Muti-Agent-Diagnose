"""Preview and remove development evaluation evidence without touching its scores."""

import hashlib
import json
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from app.modules.identity import admin, audit
from app.modules.identity.errors import IdentityError, invalid_input, not_found

_BATCHES = text("""
    SELECT b.id, b.kind, b.state, b.ended_at, b.detail_purged_at, b.pending_review,
           b.pending_reconciliation OR EXISTS (
               SELECT 1 FROM model_call_ledger AS l
               WHERE l.scope = 'evaluation' AND l.task_or_batch_id = b.id::text
                     AND l.status <> 'settled'
           ) AS pending_reconciliation,
           d.detail_case_count, d.detail_bytes,
           CASE WHEN :fingerprint THEN
               encode(sha256(convert_to(to_jsonb(b)::text || d.detail_keys::text, 'UTF8')), 'hex')
           END AS fingerprint
    FROM evaluation_batch AS b
    CROSS JOIN LATERAL (
        SELECT count(*) AS detail_case_count, COALESCE(sum(pg_column_size(d.payload)), 0)
                   AS detail_bytes,
               COALESCE(jsonb_agg(jsonb_build_array(
                   c.id, c.case_key, c.case_version,
                   encode(sha256(convert_to(d.payload::text, 'UTF8')), 'hex')
               ) ORDER BY c.id) FILTER (WHERE :fingerprint), '[]') AS detail_keys
        FROM evaluation_batch_case AS c
        JOIN evaluation_case_detail AS d ON d.case_result_id = c.id
        WHERE c.batch_id = b.id
    ) AS d
    WHERE CAST(:batch_ids AS uuid[]) IS NULL OR b.id = ANY(CAST(:batch_ids AS uuid[]))
    ORDER BY b.id
""")


def _selected_batches(session: Session, batch_ids: list[UUID] | None = None) -> list[RowMapping]:
    return list(
        session.execute(
            _BATCHES, {"batch_ids": batch_ids, "fingerprint": batch_ids is not None}
        ).mappings()
    )


def _batch_view(row: RowMapping) -> dict:
    checks = (
        (row["kind"] != "development", "independent_acceptance"),
        (row["state"] != "ended", "not_ended"),
        (row["pending_review"], "pending_review"),
        (row["pending_reconciliation"], "pending_reconciliation"),
        (row["detail_case_count"] == 0, "no_detail"),
    )
    return {
        "id": str(row["id"]),
        "kind": row["kind"],
        "state": row["state"],
        "ended_at": row["ended_at"],
        "detail_purged_at": row["detail_purged_at"],
        "detail_case_count": row["detail_case_count"],
        "detail_bytes": row["detail_bytes"],
        "blockers": [blocker for blocked, blocker in checks if blocked],
    }


def _fingerprint(rows: list[RowMapping]) -> str:
    keys = [(str(row["id"]), row["fingerprint"]) for row in rows]
    return hashlib.sha256(json.dumps(keys).encode()).hexdigest()


def list_batches(session: Session) -> dict:
    return {"items": [_batch_view(row) for row in _selected_batches(session)]}


def development_cases(session: Session, batch_id: UUID, offset: int) -> dict:
    batch = session.execute(
        text("""
            SELECT detail_purged_at FROM evaluation_batch
            WHERE id = :id AND kind = 'development'
        """),
        {"id": batch_id},
    ).one_or_none()
    if batch is None:
        raise not_found()
    rows = (
        session.execute(
            text("""
            SELECT c.case_key, c.case_version, c.metric_results, d.payload
            FROM evaluation_batch_case c
            LEFT JOIN evaluation_case_detail d ON d.case_result_id = c.id
            WHERE c.batch_id = :id
            ORDER BY c.case_key, c.case_version
            LIMIT 11 OFFSET :offset
        """),
            {"id": batch_id, "offset": offset},
        )
        .mappings()
        .all()
    )
    return {
        "items": [dict(row) for row in rows[:10]],
        "has_more": len(rows) > 10,
        "detail_purged_at": batch.detail_purged_at,
    }


def preview(session: Session, actor_id: UUID, batch_ids: list[UUID]) -> dict:
    if not batch_ids or len(set(batch_ids)) != len(batch_ids):
        raise invalid_input("请选择互不重复的评测批次")
    rows = _selected_batches(session, batch_ids)
    if len(rows) != len(batch_ids):
        raise not_found()
    batches = [_batch_view(row) for row in rows]
    preview_id = None
    if all(not batch["blockers"] for batch in batches):
        preview_id = uuid4()
        session.execute(
            text("""
                INSERT INTO evaluation_retention_preview (id, actor_id, batch_ids, fingerprint)
                VALUES (:id, :actor_id, :batch_ids, :fingerprint)
                ON CONFLICT (actor_id) DO UPDATE
                    SET id = EXCLUDED.id, batch_ids = EXCLUDED.batch_ids,
                        fingerprint = EXCLUDED.fingerprint
            """),
            {
                "id": preview_id,
                "actor_id": actor_id,
                "batch_ids": batch_ids,
                "fingerprint": _fingerprint(rows),
            },
        )
    return {
        "preview_id": preview_id,
        "batches": batches,
        "total_detail_bytes": sum(batch["detail_bytes"] for batch in batches),
        "affected_batch_ids": [batch["id"] for batch in batches] if preview_id else [],
    }


def _stale() -> IdentityError:
    return IdentityError("evaluation_preview_stale", "清理预览已失效，请重新预览评测批次。", 409)


def _lock_selection(session: Session, batch_ids: list[UUID]) -> None:
    # Parent row locks exclude new cases, and the case locks exclude new details.
    session.execute(
        text("SELECT id FROM evaluation_batch WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"),
        {"ids": batch_ids},
    )
    session.execute(
        text("""
            SELECT id FROM evaluation_batch_case WHERE batch_id = ANY(:ids) ORDER BY id FOR UPDATE
        """),
        {"ids": batch_ids},
    )
    session.execute(
        text("""
            SELECT d.case_result_id FROM evaluation_case_detail AS d
            JOIN evaluation_batch_case AS c ON c.id = d.case_result_id
            WHERE c.batch_id = ANY(:ids) ORDER BY d.case_result_id FOR UPDATE OF d
        """),
        {"ids": batch_ids},
    )
    # Evaluation ledger keys are existing text scope IDs without a batch foreign key.
    session.execute(text("LOCK TABLE model_call_ledger IN SHARE MODE"))


def purge(session: Session, actor_id: UUID, preview_id: UUID, reason: str) -> dict:
    reason = admin.reason_text(reason)
    selection = (
        session.execute(
            text("""
                SELECT batch_ids, fingerprint FROM evaluation_retention_preview
                WHERE id = :id AND actor_id = :actor_id FOR UPDATE
            """),
            {"id": preview_id, "actor_id": actor_id},
        )
        .mappings()
        .one_or_none()
    )
    if selection is None:
        raise _stale()

    batch_ids = selection["batch_ids"]
    _lock_selection(session, batch_ids)
    rows = _selected_batches(session, batch_ids)
    batches = [_batch_view(row) for row in rows]
    if _fingerprint(rows) != selection["fingerprint"] or any(
        batch["blockers"] for batch in batches
    ):
        raise _stale()

    removed_count = session.execute(
        text("""
            DELETE FROM evaluation_case_detail AS d USING evaluation_batch_case AS c
            WHERE d.case_result_id = c.id AND c.batch_id = ANY(:ids)
        """),
        {"ids": batch_ids},
    ).rowcount
    if removed_count != sum(batch["detail_case_count"] for batch in batches):
        raise _stale()
    session.execute(
        text("""
            UPDATE evaluation_batch SET detail_purged_at = statement_timestamp()
            WHERE id = ANY(:ids)
        """),
        {"ids": batch_ids},
    )
    for batch in batches:
        audit.record(
            session,
            actor_id,
            "retention.evaluation.purge",
            "evaluation_batch",
            batch["id"],
            reason,
            after={
                "preview_id": str(preview_id),
                "purged_case_count": batch["detail_case_count"],
                "purged_detail_bytes": batch["detail_bytes"],
            },
        )
    session.execute(
        text("DELETE FROM evaluation_retention_preview WHERE id = :id"), {"id": preview_id}
    )
    return {
        "purged_batch_ids": [batch["id"] for batch in batches],
        "purged_detail_bytes": sum(batch["detail_bytes"] for batch in batches),
        "purged_case_count": removed_count,
    }
