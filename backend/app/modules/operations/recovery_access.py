"""Quarantine restored access and reopen only independently verified account scope."""

from collections.abc import Collection
from uuid import UUID, uuid4

from psycopg import Connection, sql
from psycopg.types.json import Jsonb

from app.modules.identity import admin, security
from app.modules.identity.errors import IdentityError

# The keys are the capability granted by each active row. A version share has its
# own lifecycle, so current evidence must identify the same share as well as its scope.
_GRANTS = {
    "role_grant": ("account_id", ("role",)),
    "permission_grant": ("account_id", ("permission",)),
    "project_grant": ("account_id", ("project_code", "access")),
    "field_grant": ("account_id", ("field_id",)),
    "version_share": (
        "recipient_id",
        ("id", "requirement_version_id", "document_version_id", "report_version_id"),
    ),
}


class RecoveryAccessError(RuntimeError):
    pass


def close_access(connection: Connection) -> None:
    """Close business access in the same transaction that initializes recovery."""
    connection.execute("""
        CREATE TABLE cxo_recovery.access_account (
            account_id uuid PRIMARY KEY, snapshot_active boolean NOT NULL, reviewed_at timestamptz
        )
    """)
    connection.execute("""
        INSERT INTO cxo_recovery.access_account (account_id, snapshot_active)
        SELECT id, active AND password_hash IS NOT NULL FROM account
    """)
    connection.execute("""
        CREATE TABLE cxo_recovery.access_grant (
            kind text, account_id uuid, grant_id uuid,
            PRIMARY KEY (kind, account_id, grant_id)
        )
    """)
    restored = connection.execute("SELECT restored_at FROM cxo_recovery.state WHERE id").fetchone()
    if restored is None:
        raise RecoveryAccessError("Recovery state is missing")
    for table, (subject, _) in _GRANTS.items():
        connection.execute(
            sql.SQL("""
                WITH closed AS (
                    UPDATE {} SET revoked_at = %s WHERE revoked_at IS NULL RETURNING {}, id
                )
                INSERT INTO cxo_recovery.access_grant SELECT %s, * FROM closed
            """).format(sql.Identifier(table), sql.Identifier(subject)),
            (restored[0], table),
        )
    connection.execute("""
        CREATE TABLE cxo_recovery.access_batch AS SELECT * FROM data_batch_reader
    """)
    connection.execute("""
        CREATE TABLE cxo_recovery.access_assignment AS
        SELECT id, assignee_id AS account_id, task_id, role, assigned_at
        FROM review_item WHERE assignee_id IS NOT NULL
    """)
    connection.execute("DELETE FROM data_batch_reader")
    connection.execute("UPDATE review_item SET assignee_id = NULL WHERE assignee_id IS NOT NULL")
    connection.execute("DELETE FROM auth_session")
    connection.execute("""
        UPDATE account SET active = false, password_hash = NULL, must_change_password = true,
            locked_until = NULL, failed_attempts = 0
    """)


def _authenticate(source: Connection, username: str, password: str) -> UUID:
    current = source.execute(
        """
        SELECT a.id, a.password_hash FROM account AS a
        WHERE a.username = %s AND a.active AND NOT a.must_change_password
            AND (a.locked_until IS NULL OR a.locked_until <= clock_timestamp())
            AND EXISTS (
                SELECT 1 FROM role_grant AS r
                WHERE r.account_id = a.id AND r.role = 'admin' AND r.revoked_at IS NULL
            )
        """,
        (security.normalize_slug(username),),
    ).fetchone()
    encoded = current[1] if current else security.DUMMY_HASH
    valid_password = security.verify_password(encoded, password)
    if not current or not valid_password:
        raise RecoveryAccessError("An active, unlocked source administrator is required")
    return current[0]


def _restrict_implicit_scope(target: Connection, source: Connection) -> None:
    fields = source.execute("SELECT id FROM project_field WHERE sensitivity <> 'restricted'")
    target.execute(
        "UPDATE project_field SET sensitivity = 'restricted' "
        "WHERE sensitivity <> 'restricted' AND NOT id = ANY(%s)",
        ([row[0] for row in fields],),
    )
    batches = source.execute("SELECT batch_id FROM data_batch WHERE NOT restricted")
    target.execute(
        "UPDATE data_batch SET restricted = true WHERE NOT restricted AND NOT batch_id = ANY(%s)",
        ([row[0] for row in batches],),
    )


def _shares_in_verified_projects(target: Connection, account_id: UUID, shares: list[UUID]):
    rows = target.execute(
        """
        SELECT s.id
        FROM version_share AS s
        LEFT JOIN requirement_version AS req ON req.id = s.requirement_version_id
        LEFT JOIN report_version AS report ON report.id = s.report_version_id
        LEFT JOIN requirement_version AS report_req ON report_req.id = report.requirement_version_id
        LEFT JOIN document_version AS doc_version ON doc_version.id = s.document_version_id
        LEFT JOIN document AS doc ON doc.id = doc_version.document_id
        WHERE s.id = ANY(%s)
          AND COALESCE(req.project_codes, report_req.project_codes, ARRAY[doc.project_code]) <@
                ARRAY(SELECT project_code FROM project_grant
                      WHERE account_id = %s AND revoked_at IS NULL)
        """,
        (shares, account_id),
    )
    return [row[0] for row in rows]


def _restore_grant_rows(target, source, account_id, actor, restored_at) -> dict[str, int]:
    withheld = {}
    admin_retained = False
    for table, (subject, scope) in _GRANTS.items():
        relation = sql.Identifier(table)
        subject_column = sql.Identifier(subject)
        columns = sql.SQL(", ").join(map(sql.Identifier, scope))
        qualified = sql.SQL(", ").join(sql.Identifier("g", column) for column in scope)
        current = set(
            source.execute(
                sql.SQL("SELECT {} FROM {} WHERE {} = %s AND revoked_at IS NULL").format(
                    columns, relation, subject_column
                ),
                (account_id,),
            )
        )
        if target.execute(
            sql.SQL("SELECT 1 FROM {} WHERE {} = %s AND revoked_at IS NULL LIMIT 1").format(
                relation, subject_column
            ),
            (account_id,),
        ).fetchone():
            raise RecoveryAccessError("Existing target grants require a separate account review")
        candidates = target.execute(
            sql.SQL("""
                SELECT g.id, {} FROM {} AS g JOIN cxo_recovery.access_grant AS locked
                    ON locked.grant_id = g.id
                WHERE locked.kind = %s AND locked.account_id = %s AND g.revoked_at = %s
            """).format(qualified, relation),
            (table, account_id, restored_at),
        ).fetchall()
        allowed = []
        for grant_id, *values in candidates:
            if tuple(values) in current or (
                table == "project_grant"
                and values[1] == "read"
                and (values[0], "contribute") in current
            ):
                if table != "permission_grant" or admin_retained or values[0] == "start_evaluation":
                    allowed.append(grant_id)
                if table == "role_grant" and values[0] == "admin":
                    admin_retained = True
            elif (
                table == "project_grant"
                and values[1] == "contribute"
                and (values[0], "read") in current
            ):
                # Keep the original write grant in revoked history.
                target.execute(
                    """
                    INSERT INTO project_grant (id, account_id, project_code, access, granted_by)
                    VALUES (%s, %s, %s, 'read', %s)
                    """,
                    (uuid4(), account_id, values[0], actor),
                )
        if table == "version_share" and allowed:
            allowed = _shares_in_verified_projects(target, account_id, allowed)
        if allowed:
            target.execute(
                sql.SQL("UPDATE {} SET revoked_at = NULL WHERE id = ANY(%s)").format(relation),
                (allowed,),
            )
        withheld[table] = len(candidates) - len(allowed)
    return withheld


def _restore_other_scope(target: Connection, source: Connection, account_id: UUID) -> None:
    existing = target.execute(
        """
        SELECT EXISTS (SELECT 1 FROM data_batch_reader WHERE account_id = %s)
            OR EXISTS (SELECT 1 FROM review_item WHERE assignee_id = %s)
        """,
        (account_id, account_id),
    ).fetchone()[0]
    if existing:
        raise RecoveryAccessError("Existing target batch or review grants require separate review")
    batches = source.execute(
        "SELECT batch_id FROM data_batch_reader WHERE account_id = %s", (account_id,)
    )
    target.execute(
        """
        INSERT INTO data_batch_reader (batch_id, account_id)
        SELECT batch_id, account_id FROM cxo_recovery.access_batch
        WHERE account_id = %s AND batch_id = ANY(%s)
        ON CONFLICT DO NOTHING
        """,
        (account_id, [row[0] for row in batches]),
    )
    assigned = set(
        source.execute(
            "SELECT id, task_id, role, assigned_at FROM review_item WHERE assignee_id = %s",
            (account_id,),
        )
    )
    candidates = set(
        target.execute(
            "SELECT id, task_id, role, assigned_at FROM cxo_recovery.access_assignment "
            "WHERE account_id = %s",
            (account_id,),
        )
    )
    assignments = [row[0] for row in candidates & assigned]
    if assignments:
        target.execute(
            "UPDATE review_item SET assignee_id = %s WHERE id = ANY(%s) AND assignee_id IS NULL",
            (account_id, assignments),
        )


def review_access(
    target: Connection,
    source: Connection,
    reviewer: str,
    password: str,
    selected_accounts: Collection[UUID],
    *,
    reason: str,
) -> dict:
    """Apply the approved intersection with a retired source in one target transaction."""
    try:
        reason = admin.reason_text(reason)
        selected = sorted({UUID(str(account_id)) for account_id in selected_accounts})
    except (IdentityError, ValueError) as error:
        raise RecoveryAccessError("A review reason and valid account UUIDs are required") from error
    if not selected:
        raise RecoveryAccessError("Choose at least one account to review")

    with source.transaction(), target.transaction():
        source.execute("SET TRANSACTION READ ONLY")
        source.execute("SELECT pg_advisory_xact_lock_shared(731148, 102)")
        target.execute("SELECT pg_advisory_xact_lock(731148, 202)")
        state = target.execute(
            "SELECT source_db, restored_at, activated_at, access_reviewed_at "
            "FROM cxo_recovery.state WHERE id FOR UPDATE"
        ).fetchone()
        target_retired = target.execute("SELECT to_regclass('cxo_deployment.retired')").fetchone()[
            0
        ]
        if not state or not state[2] or state[0] != source.info.dbname or target_retired:
            raise RecoveryAccessError("Access review requires cutover to the recovery target")
        if (
            source.info.dbname == target.info.dbname
            or not source.execute("SELECT to_regclass('cxo_deployment.retired')").fetchone()[0]
        ):
            raise RecoveryAccessError("The designated source has not been retired")
        successor = source.execute("SELECT successor FROM cxo_deployment.retired").fetchall()
        if successor != [(target.info.dbname,)]:
            raise RecoveryAccessError("The designated source has a different recovery successor")
        actor = _authenticate(source, reviewer, password)
        if actor in selected:
            raise RecoveryAccessError("Administrators cannot review their own access")
        audit_actor = target.execute("SELECT id FROM account WHERE id = %s", (actor,)).fetchone()
        audit_actor = audit_actor[0] if audit_actor else None
        if state[3] is None:
            _restrict_implicit_scope(target, source)

        opened = []
        closed = []
        already_reviewed = []
        withheld_grants = {}
        for account_id in selected:
            baseline = target.execute(
                """
                SELECT r.reviewed_at, a.username, a.active, a.password_hash IS NOT NULL
                FROM cxo_recovery.access_account AS r JOIN account AS a ON a.id = r.account_id
                WHERE r.account_id = %s AND r.snapshot_active FOR UPDATE OF a
                """,
                (account_id,),
            ).fetchone()
            if baseline and baseline[0] is not None:
                already_reviewed.append(str(account_id))
                continue
            current = source.execute(
                """
                SELECT username, password_hash, must_change_password, locked_until, failed_attempts
                FROM account WHERE id = %s AND active AND password_hash IS NOT NULL
                """,
                (account_id,),
            ).fetchone()
            authorized = baseline is not None and current is not None and baseline[1] == current[0]
            withheld = {}
            if authorized:
                if baseline[2] or baseline[3]:
                    raise RecoveryAccessError("Existing target credentials require separate review")
                withheld = _restore_grant_rows(target, source, account_id, audit_actor, state[1])
                withheld_grants[str(account_id)] = withheld
                _restore_other_scope(target, source, account_id)
                target.execute(
                    """
                    UPDATE account SET active = true, password_hash = %s, must_change_password = %s,
                        locked_until = %s, failed_attempts = %s WHERE id = %s
                    """,
                    (*current[1:], account_id),
                )
                target.execute(
                    "UPDATE cxo_recovery.access_account SET reviewed_at = now() "
                    "WHERE account_id = %s",
                    (account_id,),
                )
                opened.append(str(account_id))
            else:
                closed.append(str(account_id))
            target.execute(
                """
                INSERT INTO audit_log (id, actor_id, action, object_type, object_id, after, reason)
                VALUES (%s, %s, 'recovery.access_review', 'account', %s, %s, %s)
                """,
                (
                    uuid4(),
                    audit_actor,
                    str(account_id),
                    Jsonb(
                        {
                            "reviewer_id": str(actor),
                            "opened": authorized,
                            "withheld_grants": withheld,
                        }
                    ),
                    reason,
                ),
            )

        reviewed_at = state[3]
        if opened or closed:
            reviewed_at = target.execute(
                "UPDATE cxo_recovery.state SET access_reviewed_at = now() WHERE id "
                "RETURNING access_reviewed_at"
            ).fetchone()[0]
        return {
            "opened": opened,
            "closed": closed,
            "already_reviewed": already_reviewed,
            "withheld_grants": withheld_grants,
            "access_reviewed_at": reviewed_at.isoformat() if reviewed_at else None,
        }
