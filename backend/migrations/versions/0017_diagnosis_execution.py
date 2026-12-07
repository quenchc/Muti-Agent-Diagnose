"""Persist diagnosis scheduling, graph checkpoints, and individual call results."""

from alembic import op

revision = "0017_diagnosis_execution"
down_revision = "0016_diagnosis_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE diagnosis_task
            DROP CONSTRAINT diagnosis_task_state_check,
            ADD CHECK (state IN ('queued', 'running', 'awaiting_clarification', 'paused',
                'rule_paused', 'incomplete', 'manual_confirmation',
                'completed', 'failed', 'cancelled')),
            ADD COLUMN queued_at timestamptz,
            ADD COLUMN execution_generation integer NOT NULL DEFAULT 0
                CHECK (execution_generation >= 0),
            ADD COLUMN execution_inputs jsonb NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN execution_lease uuid,
            ADD COLUMN execution_report_version_id uuid REFERENCES report_version(id)
    """)
    op.execute("UPDATE diagnosis_task SET queued_at = created_at")
    op.execute("""
        ALTER TABLE diagnosis_task ALTER COLUMN queued_at SET DEFAULT clock_timestamp(),
            ALTER COLUMN queued_at SET NOT NULL
    """)
    op.execute("DROP INDEX diagnosis_task_queue_idx")
    op.execute("""
        CREATE INDEX diagnosis_task_queue_idx ON diagnosis_task (queued_at, id)
        WHERE state IN ('queued', 'running')
    """)
    op.execute("""
        CREATE TABLE diagnosis_checkpoint (
            task_id uuid NOT NULL REFERENCES diagnosis_task(id) ON DELETE CASCADE,
            thread_id text NOT NULL,
            checkpoint_ns text NOT NULL,
            checkpoint_id text NOT NULL,
            parent_checkpoint_id text,
            payload_type text NOT NULL,
            payload bytea NOT NULL,
            metadata jsonb NOT NULL,
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
        )
    """)
    op.execute("CREATE INDEX diagnosis_checkpoint_task_idx ON diagnosis_checkpoint(task_id)")
    op.execute("""
        CREATE TABLE diagnosis_checkpoint_write (
            task_id uuid NOT NULL REFERENCES diagnosis_task(id) ON DELETE CASCADE,
            thread_id text NOT NULL,
            checkpoint_ns text NOT NULL,
            checkpoint_id text NOT NULL,
            write_task_id text NOT NULL,
            write_index integer NOT NULL,
            task_path text NOT NULL,
            channel text NOT NULL,
            payload_type text NOT NULL,
            payload bytea NOT NULL,
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, write_task_id, write_index)
        )
    """)
    op.execute(
        "CREATE INDEX diagnosis_checkpoint_write_task_idx ON diagnosis_checkpoint_write(task_id)"
    )
    op.execute("""
        CREATE TABLE diagnosis_call (
            task_id uuid NOT NULL REFERENCES diagnosis_task(id) ON DELETE CASCADE,
            call_key text NOT NULL,
            attempt integer NOT NULL CHECK (attempt BETWEEN 1 AND 3),
            dispatched boolean NOT NULL,
            result jsonb NOT NULL,
            retry_at timestamptz,
            PRIMARY KEY (task_id, call_key)
        )
    """)
    op.execute("""
        ALTER TABLE model_call_ledger ADD COLUMN retry_not_before timestamptz,
            ADD COLUMN structured_result jsonb
    """)
    op.execute("""
        WITH moved AS (
            UPDATE diagnosis_task SET state = 'manual_confirmation',
                event_sequence = event_sequence + 1,
                progress = progress || '{"reason":"temporary_failure"}'
            WHERE state = 'running' RETURNING id, event_sequence
        )
        INSERT INTO diagnosis_event(task_id, sequence, payload)
        SELECT id, event_sequence,
            '{"kind":"status","state":"manual_confirmation","reason":"temporary_failure"}'
        FROM moved
    """)


def downgrade() -> None:
    raise RuntimeError("Diagnosis checkpoints contain execution history; restore a backup")
