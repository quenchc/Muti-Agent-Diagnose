"""Persist display-safe diagnostic progress with per-task sequencing."""

from alembic import op

revision = "0016_diagnosis_progress"
down_revision = "0015_report_redrafting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE diagnosis_task
            ADD COLUMN event_sequence bigint NOT NULL DEFAULT 0 CHECK (event_sequence >= 0),
            ADD COLUMN progress jsonb NOT NULL DEFAULT '{}'::jsonb
    """)
    op.execute("""
        CREATE TABLE diagnosis_event (
            task_id uuid REFERENCES diagnosis_task(id) ON DELETE CASCADE,
            sequence bigint NOT NULL CHECK (sequence > 0),
            payload jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (task_id, sequence)
        )
    """)
    op.execute("""
        INSERT INTO diagnosis_event (task_id, sequence, payload, created_at)
        SELECT id, 1, '{"kind": "submitted"}'::jsonb, created_at FROM diagnosis_task
    """)
    op.execute("UPDATE diagnosis_task SET event_sequence = 1")
    op.execute("""
        INSERT INTO diagnosis_event (task_id, sequence, payload, created_at)
        SELECT t.id, 1 + row_number() OVER (
                   PARTITION BY t.id ORDER BY r.created_at, r.report_id, r.version_no, r.id
               ),
               jsonb_build_object('kind', 'report', 'report_version_id', r.id), r.created_at
        FROM diagnosis_task t
        JOIN report_version r ON r.requirement_version_id = t.requirement_version_id
    """)
    op.execute("""
        WITH latest AS (
            SELECT DISTINCT ON (task_id) task_id, sequence, payload
            FROM diagnosis_event
            WHERE payload->>'kind' = 'report'
            ORDER BY task_id, sequence DESC
        )
        UPDATE diagnosis_task t
        SET event_sequence = latest.sequence,
            progress = jsonb_build_object('report', latest.payload)
        FROM latest WHERE latest.task_id = t.id
    """)
    op.execute("""
        UPDATE diagnosis_task
        SET progress = progress || '{"reason": "waiting_for_input"}'::jsonb
        WHERE state = 'awaiting_clarification'
    """)


def downgrade() -> None:
    raise RuntimeError("Diagnosis events contain durable history; restore a backup")
