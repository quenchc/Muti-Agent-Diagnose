"""Persist editable diagnostic intake and enqueue confirmed versions atomically."""

from alembic import op

revision = "0014_diagnosis_intake"
down_revision = "0013_question_answering"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE diagnosis_intake (
            id uuid PRIMARY KEY,
            owner_id uuid NOT NULL REFERENCES account(id),
            qa_session_id uuid REFERENCES qa_session(id),
            origin_key text NOT NULL,
            messages jsonb NOT NULL,
            revision integer NOT NULL CHECK (revision > 0),
            card jsonb NOT NULL,
            provenance jsonb NOT NULL,
            conflicts jsonb NOT NULL,
            attachment_ids uuid[] NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (qa_session_id, origin_key)
        )
    """)
    op.execute(
        "CREATE INDEX diagnosis_intake_owner_idx ON diagnosis_intake (owner_id, created_at DESC)"
    )
    op.execute("""
        CREATE TABLE diagnosis_task (
            id uuid PRIMARY KEY,
            intake_id uuid NOT NULL UNIQUE REFERENCES diagnosis_intake(id),
            requirement_version_id uuid NOT NULL UNIQUE REFERENCES requirement_version(id),
            submitted_revision integer NOT NULL CHECK (submitted_revision > 0),
            state text NOT NULL CHECK (
                state IN ('queued', 'running', 'awaiting_clarification', 'paused',
                          'completed', 'failed', 'cancelled')
            ),
            clarifications jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute(
        "CREATE INDEX diagnosis_task_queue_idx ON diagnosis_task (created_at, id) "
        "WHERE state = 'queued'"
    )
    op.execute("""
        CREATE TABLE qa_session_attachment (
            session_id uuid NOT NULL REFERENCES qa_session(id),
            version_id uuid NOT NULL REFERENCES document_version(id),
            PRIMARY KEY (session_id, version_id)
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Diagnostic submissions contain durable records; restore a backup")
