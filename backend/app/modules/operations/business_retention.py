"""Preview, mark, undo and purge explicitly selected business history."""

import hashlib
import json
from datetime import timedelta

from psycopg import sql
from sqlalchemy import text

from app.modules.identity import admin, audit
from app.modules.identity.errors import IdentityError, not_found

GRACE = timedelta(days=7)
TARGETS = {
    "requirement-version": ("requirement_version", "requirement_id"),
    "document-version": ("document_version", "document_id"),
    "report-version": ("report_version", "report_id"),
    "diagnosis": ("diagnosis_task", None),
}
WITH_OWNED_ROWS = {
    "requirement_version": {"version_share", "requirement_attachment"},
    "document_version": {"version_share"},
    "report_version": {"version_share", "report_evidence", "report_pdf_cache"},
    "diagnosis_task": {
        "diagnosis_event",
        "diagnosis_call",
        "diagnosis_checkpoint",
        "diagnosis_checkpoint_write",
        "diagnosis_budget_limit",
    },
}
JSON_REFERENCES = {
    "report_version": "sections",
    "review_item": "evidence_refs",
    "review_item_entry": "evidence_refs",
    "diagnosis_event": "payload",
    "diagnosis_call": "result",
    "diagnosis_task": "progress",
}
ARRAY_REFERENCES = {
    "requirement_draft": "attachment_version_ids",
    "diagnosis_intake": "attachment_ids",
}
STORAGE_TABLES = {
    "requirements": ("requirement_version", "requirement_attachment", "requirement_draft"),
    "reports": ("report_version", "report_evidence", "report_pdf_cache"),
    "reviews": ("review_task", "review_item", "review_opinion"),
    "documents": ("document_version", "knowledge_region", "knowledge_chunk"),
    "diagnoses": (
        "diagnosis_task",
        "diagnosis_event",
        "diagnosis_call",
        "diagnosis_checkpoint",
        "diagnosis_checkpoint_write",
    ),
    "evaluations": ("evaluation_batch", "evaluation_batch_case", "evaluation_case_detail"),
}


def _raw(session):
    return session.connection().connection.driver_connection


def _table(name):
    return sql.Identifier(name)


def _fk_references(connection, table):
    return connection.execute(
        """
        SELECT child.relname,
               array_agg(source.attname::text ORDER BY keys.ordinality),
               array_agg(target.attname::text ORDER BY keys.ordinality)
        FROM pg_constraint c
        JOIN pg_class parent ON parent.oid = c.confrelid
        JOIN pg_class child ON child.oid = c.conrelid
        JOIN pg_namespace pn ON pn.oid = parent.relnamespace
        JOIN pg_namespace cn ON cn.oid = child.relnamespace
        CROSS JOIN LATERAL unnest(c.conkey, c.confkey)
            WITH ORDINALITY AS keys(source_num, target_num, ordinality)
        JOIN pg_attribute target ON target.attrelid = parent.oid
            AND target.attnum = keys.target_num
        JOIN pg_attribute source ON source.attrelid = child.oid
            AND source.attnum = keys.source_num
        WHERE c.contype = 'f' AND pn.nspname = current_schema() AND cn.nspname = current_schema()
          AND parent.relname = %s
        GROUP BY child.relname, c.oid
        ORDER BY child.relname, c.oid
    """,
        (table,),
    ).fetchall()


def _row(connection, kind, identifier, *, lock=False):
    table, parent = TARGETS[kind]
    version = sql.SQL("version_no") if parent else sql.SQL("NULL::integer")
    resource = _table(parent) if parent else sql.SQL("id")
    created = _table("confirmed_at" if table == "requirement_version" else "created_at")
    state = sql.SQL("state") if kind == "diagnosis" else sql.SQL("NULL::text")
    query = sql.SQL("""
        SELECT id, {}, {}, {}, cleanup_marked_at, {}, pg_column_size(t)
        FROM {} t WHERE id = %s{}
    """).format(
        resource,
        version,
        created,
        state,
        _table(table),
        sql.SQL(" FOR UPDATE" if lock else ""),
    )
    row = connection.execute(query, (identifier,)).fetchone()
    if row is None:
        raise not_found()
    return dict(
        zip(
            ("id", "resource_id", "version_no", "created_at", "marked_at", "state", "bytes"),
            row,
            strict=True,
        )
    )


def _count_refs(connection, table, predicate, args):
    query = sql.SQL("SELECT count(*), COALESCE(sum(pg_column_size(t)), 0) FROM {} t WHERE {}")
    return connection.execute(query.format(_table(table), predicate), args).fetchone()


def _entry(table, field, count, size):
    return {"table": table, "field": field, "count": count, "bytes": size}


def _diagnosis_ref_condition(name, target, identifier):
    if target != "diagnosis_task":
        return sql.SQL(""), ()
    column = {"diagnosis_task": "id", "diagnosis_event": "task_id", "diagnosis_call": "task_id"}
    if name not in column:
        return sql.SQL(""), ()
    return sql.SQL(" AND {} <> %s").format(_table(column[name])), (identifier,)


def _references(connection, table, identifier, foreign_keys):
    blockers, removed = [], []
    for name, columns, targets in foreign_keys:
        direct = targets == ["id"]
        if direct:
            match = sql.SQL("{} = %s").format(_table(columns[0]))
        else:
            pairs = [
                sql.SQL("t.{} = p.{}").format(_table(source), _table(target))
                for source, target in zip(columns, targets, strict=True)
            ]
            match = sql.SQL("EXISTS (SELECT FROM {} p WHERE p.id = %s AND {})").format(
                _table(table), sql.SQL(" AND ").join(pairs)
            )
        count, size = _count_refs(connection, name, match, (identifier,))
        if count:
            group = removed if direct and name in WITH_OWNED_ROWS[table] else blockers
            group.append(_entry(name, ", ".join(columns), count, size))

    if table == "document_version":
        for name, column in ARRAY_REFERENCES.items():
            count, size = _count_refs(
                connection,
                name,
                sql.SQL("%s = ANY({})").format(_table(column)),
                (identifier,),
            )
            if count:
                blockers.append(_entry(name, column, count, size))

    for name, column in JSON_REFERENCES.items():
        if name == table and name != "diagnosis_task":
            continue
        suffix, args = _diagnosis_ref_condition(name, table, identifier)
        predicate = sql.SQL("""
            jsonb_path_exists({}, '$.** ? (@ == $target)',
                              jsonb_build_object('target', %s::text)){}
        """).format(_table(column), suffix)
        count, size = _count_refs(connection, name, predicate, (str(identifier), *args))
        if count:
            blockers.append(_entry(name, column, count, size))
    return blockers, removed


def _blob_rows(connection, table, identifier):
    if table == "document_version":
        query = "SELECT blob_digest FROM document_version WHERE id = %s"
    elif table == "report_version":
        query = """
            SELECT pdf_digest FROM report_version WHERE id = %s AND pdf_digest IS NOT NULL
            UNION SELECT blob_digest FROM report_pdf_cache WHERE report_version_id = %s
        """
    else:
        return []
    params = (identifier, identifier) if table == "report_version" else (identifier,)
    return [row[0] for row in connection.execute(query, params)]


def _preview(connection, kind, row, foreign_keys):
    table = TARGETS[kind][0]
    identifier = row["id"]
    blockers, removed = _references(connection, table, identifier, foreign_keys)
    if kind == "diagnosis":
        if row["state"] not in {"completed", "failed", "cancelled", "incomplete"}:
            blockers.append(_entry("diagnosis_task", "state", 1, 0))
        pending, _ = _count_refs(
            connection,
            "model_call_ledger",
            sql.SQL("scope = 'diagnosis' AND task_or_batch_id = %s AND actual IS NULL"),
            (str(identifier),),
        )
        if pending:
            blockers.append(_entry("model_call_ledger", "unsettled", pending, 0))
    blobs = _blob_rows(connection, table, identifier)
    size = connection.execute(
        "SELECT COALESCE(sum(byte_size), 0)::bigint FROM file_blob WHERE digest = ANY(%s)",
        (blobs,),
    ).fetchone()[0]
    marked = row["marked_at"]
    data = row | {
        "kind": kind,
        "blockers": blockers,
        "removed_with_record": removed,
        "file_bytes": size,
        "purge_after": marked + GRACE if marked else None,
    }
    token = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()
    return data | {"token": token}


def preview(session, kind, identifier):
    connection = _raw(session)
    return _preview(
        connection,
        kind,
        _row(connection, kind, identifier),
        _fk_references(connection, TARGETS[kind][0]),
    )


def _lock_references(connection, name, foreign_keys):
    names = {name, *JSON_REFERENCES, *ARRAY_REFERENCES, "model_call_ledger"}
    names.update(table for table, _, _ in foreign_keys)
    statement = sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(
        sql.SQL(", ").join(map(_table, sorted(names)))
    )
    connection.execute(statement)


def _remember_version(connection, table, row):
    if row["version_no"] is not None:
        connection.execute(
            """
            INSERT INTO retention_version_watermark (kind, resource_id, version_no)
            VALUES (%s, %s, %s)
            ON CONFLICT (kind, resource_id) DO UPDATE
            SET version_no = GREATEST(retention_version_watermark.version_no, EXCLUDED.version_no)
        """,
            (table, row["resource_id"], row["version_no"]),
        )


def apply(session, actor_id, kind, identifier, action, token, reason):
    reason = admin.reason_text(reason)
    connection = _raw(session)
    table = TARGETS[kind][0]
    foreign_keys = _fk_references(connection, table)
    if action in {"mark", "purge"}:
        _lock_references(connection, table, foreign_keys)
    row = _row(connection, kind, identifier, lock=True)
    plan = _preview(connection, kind, row, foreign_keys)
    if plan["token"] != token:
        raise IdentityError("retention_preview_changed", "关联或状态已变化，请重新预览", 409)
    now = connection.execute("SELECT clock_timestamp()").fetchone()[0]
    if action != "undo" and plan["blockers"]:
        raise IdentityError("retention_protected", "仍有关联或待办，无法清理", 409)
    if action == "mark" and row["marked_at"] is None:
        connection.execute(
            sql.SQL("UPDATE {} SET cleanup_marked_at = %s WHERE id = %s").format(_table(table)),
            (now, identifier),
        )
    elif action == "undo" and row["marked_at"] and now < plan["purge_after"]:
        connection.execute(
            sql.SQL("UPDATE {} SET cleanup_marked_at = NULL WHERE id = %s").format(_table(table)),
            (identifier,),
        )
    elif action == "purge" and row["marked_at"] and now >= plan["purge_after"]:
        connection.execute(
            "SELECT set_config('cxo.retention_target', %s, true)", (str(identifier),)
        )
        digests = _blob_rows(connection, table, identifier)
        _remember_version(connection, table, row)
        if kind == "diagnosis":
            connection.execute(
                """
                INSERT INTO retention_diagnosis_gap
                    (task_id, intake_id, requirement_version_id, last_sequence)
                SELECT id, intake_id, requirement_version_id, event_sequence
                FROM diagnosis_task WHERE id = %s
            """,
                (identifier,),
            )
        for name, columns, targets in foreign_keys:
            if targets == ["id"] and name in WITH_OWNED_ROWS[table]:
                connection.execute(
                    sql.SQL("DELETE FROM {} WHERE {} = %s").format(
                        _table(name), _table(columns[0])
                    ),
                    (identifier,),
                )
        connection.execute(
            sql.SQL("DELETE FROM {} WHERE id = %s").format(_table(table)), (identifier,)
        )
        if digests:
            connection.execute(
                """
                INSERT INTO retention_blob_gc (digest)
                SELECT unnest(%s::varchar[]) ON CONFLICT DO NOTHING
            """,
                (digests,),
            )
    else:
        raise IdentityError("retention_window", "当前标记状态或七天期限不允许此操作", 409)
    audit.record(
        session,
        actor_id,
        f"retention.{action}",
        kind,
        identifier,
        reason,
        before=json.loads(json.dumps(plan, default=str)),
    )
    return {"id": identifier, "action": action}


def rows(session, kind, offset):
    table, parent = TARGETS[kind]
    version = _table("version_no") if parent else sql.SQL("NULL::integer")
    resource = _table(parent) if parent else _table("id")
    created = _table("confirmed_at" if table == "requirement_version" else "created_at")
    query = sql.SQL("""
        SELECT id, {}, {}, {} AS created_at, cleanup_marked_at
        FROM {} ORDER BY cleanup_marked_at DESC NULLS LAST, created_at DESC, id
        LIMIT 21 OFFSET %s
    """).format(resource, version, created, _table(table))
    result = _raw(session).execute(query, (offset,)).fetchall()
    fields = ("id", "resource_id", "version_no", "created_at", "marked_at")
    return {
        "items": [dict(zip(fields, row, strict=True)) for row in result[:20]],
        "has_more": len(result) > 20,
    }


def storage(session):
    connection = _raw(session)
    totals = {}
    for category, tables in STORAGE_TABLES.items():
        count = size = 0
        for table in tables:
            count += connection.execute(
                sql.SQL("SELECT count(*) FROM {}").format(_table(table))
            ).fetchone()[0]
            size += connection.execute(
                "SELECT pg_total_relation_size(to_regclass(%s))", (table,)
            ).fetchone()[0]
        totals[category] = {"count": count, "bytes": size}
    count, size = session.execute(
        text("SELECT count(*), COALESCE(sum(byte_size), 0)::bigint FROM file_blob")
    ).one()
    totals["files"] = {"count": count, "bytes": size}
    return totals
