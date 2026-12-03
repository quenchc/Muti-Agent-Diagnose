"""Persist private question sessions and their generation attempts."""

from alembic import op

revision = "0013_question_answering"
down_revision = "0012_source_rules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE qa_session (
            id uuid PRIMARY KEY,
            owner_id uuid NOT NULL REFERENCES account(id),
            project_codes text[] NOT NULL,
            preference text NOT NULL,
            focus_project text,
            focus_system text,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK ((focus_project IS NULL) = (focus_system IS NULL))
        )
    """)
    op.execute("CREATE INDEX qa_session_owner_idx ON qa_session (owner_id, created_at DESC)")
    op.execute("""
        CREATE TABLE qa_question (
            id uuid PRIMARY KEY,
            session_id uuid NOT NULL REFERENCES qa_session(id),
            submitted_text text NOT NULL,
            query text,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("CREATE INDEX qa_question_session_idx ON qa_question (session_id, created_at, id)")
    op.execute("""
        CREATE TABLE qa_attempt (
            id uuid PRIMARY KEY,
            question_id uuid NOT NULL REFERENCES qa_question(id),
            number integer NOT NULL CHECK (number > 0),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            state text NOT NULL,
            retrieval text,
            search jsonb NOT NULL,
            fingerprint text,
            sources jsonb NOT NULL,
            options jsonb NOT NULL,
            answer text,
            citations integer[] NOT NULL,
            UNIQUE (question_id, number)
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Question sessions contain durable history; restore a backup")
