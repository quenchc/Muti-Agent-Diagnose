"""Record business cleanup marks and durable blob reclamation."""

import sqlalchemy as sa
from alembic import op

revision = "0024_retention"
down_revision = "0023_report_pdf_cache"
branch_labels = None
depends_on = None

TARGETS = ("requirement_version", "document_version", "report_version", "diagnosis_task")
OWNED_SNAPSHOTS = {
    "requirement_attachment": ("requirement_version", "requirement_version_id"),
    "report_evidence": ("report_version", "report_version_id"),
}


def _replace_trigger(table, procedure, arguments=""):
    op.execute(f"DROP TRIGGER {table}_immutable ON {table}")
    op.execute(
        f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {procedure}({arguments})"
    )


def upgrade() -> None:
    for table in TARGETS:
        op.add_column(table, sa.Column("cleanup_marked_at", sa.DateTime(timezone=True)))
    op.execute("""
        CREATE FUNCTION guard_retained_snapshot() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            target_id text;
            marked_at timestamptz;
        BEGIN
            IF TG_NARGS = 0 THEN
                IF TG_OP = 'UPDATE'
                   AND (to_jsonb(NEW) - 'cleanup_marked_at')
                       = (to_jsonb(OLD) - 'cleanup_marked_at') THEN
                    RETURN NEW;
                END IF;
                target_id := OLD.id::text;
                marked_at := OLD.cleanup_marked_at;
            ELSIF TG_OP = 'DELETE' THEN
                target_id := to_jsonb(OLD) ->> TG_ARGV[1];
                EXECUTE format('SELECT cleanup_marked_at FROM %I.%I WHERE id = $1',
                               TG_TABLE_SCHEMA, TG_ARGV[0])
                    INTO marked_at USING target_id::uuid;
            END IF;
            IF TG_OP = 'DELETE'
               AND current_setting('cxo.retention_target', true) = target_id
               AND clock_timestamp() >= marked_at + interval '168 hours' THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION '% is immutable', TG_TABLE_NAME
                USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$
    """)
    for table in TARGETS[:-1]:
        _replace_trigger(table, "guard_retained_snapshot")
    for table, (parent, column) in OWNED_SNAPSHOTS.items():
        _replace_trigger(table, "guard_retained_snapshot", f"'{parent}', '{column}'")
    op.execute("""
        CREATE TABLE retention_version_watermark (
            kind text NOT NULL CHECK (kind IN
                ('requirement_version', 'document_version', 'report_version')),
            resource_id uuid NOT NULL,
            version_no integer NOT NULL CHECK (version_no > 0),
            PRIMARY KEY (kind, resource_id)
        )
    """)
    op.execute("""
        CREATE TABLE retention_blob_gc (
            digest varchar(64) PRIMARY KEY CHECK (digest ~ '^[0-9a-f]{64}$'),
            queued_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE retention_diagnosis_gap (
            task_id uuid PRIMARY KEY,
            intake_id uuid NOT NULL UNIQUE,
            requirement_version_id uuid NOT NULL,
            last_sequence bigint NOT NULL CHECK (last_sequence >= 0)
        )
    """)


def downgrade() -> None:
    op.drop_table("retention_diagnosis_gap")
    op.drop_table("retention_blob_gc")
    op.drop_table("retention_version_watermark")
    for table in (*TARGETS[:-1], *OWNED_SNAPSHOTS):
        _replace_trigger(table, "reject_resource_snapshot_change")
    op.execute("DROP FUNCTION guard_retained_snapshot()")
    for table in TARGETS:
        op.drop_column(table, "cleanup_marked_at")
