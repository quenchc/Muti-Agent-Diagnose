"""Persist evaluation corpus manifests, atomic decisions, and generation provenance."""

from alembic import op

revision = "0026_evaluation_foundation"
down_revision = "0025_eval_retention"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE evaluation_corpus (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL REFERENCES account(id),
            captured_at timestamptz NOT NULL DEFAULT now(),
            readable_scope jsonb NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE evaluation_corpus_region (
            corpus_id uuid NOT NULL REFERENCES evaluation_corpus(id),
            version_id uuid NOT NULL REFERENCES knowledge_version(id),
            region_id text NOT NULL,
            revision integer NOT NULL,
            text_length integer NOT NULL CHECK (text_length >= 0),
            text_hash text NOT NULL CHECK (length(text_hash) = 64),
            PRIMARY KEY (corpus_id, version_id, region_id)
        )
    """)
    op.execute(
        "CREATE INDEX evaluation_corpus_region_version_idx ON evaluation_corpus_region (version_id)"
    )
    op.execute("""
        CREATE TABLE evaluation_atomic_review (
            revision text NOT NULL,
            input_hash text NOT NULL,
            decision jsonb NOT NULL,
            PRIMARY KEY (revision, input_hash)
        )
    """)
    op.execute(
        "ALTER TABLE qa_session ADD COLUMN evaluation_corpus_id uuid "
        "REFERENCES evaluation_corpus(id)"
    )
    op.execute("ALTER TABLE qa_attempt ADD COLUMN evaluation_capture jsonb")
    op.execute("ALTER TABLE report_version ADD COLUMN evaluation_capture jsonb")


def downgrade():
    op.execute("ALTER TABLE report_version DROP COLUMN evaluation_capture")
    op.execute("ALTER TABLE qa_attempt DROP COLUMN evaluation_capture")
    op.execute("ALTER TABLE qa_session DROP COLUMN evaluation_corpus_id")
    op.execute("DROP TABLE evaluation_atomic_review")
    op.execute("DROP TABLE evaluation_corpus_region")
    op.execute("DROP TABLE evaluation_corpus")
