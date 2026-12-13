"""Register frozen benchmark versions and corpus change notices."""

from alembic import op

revision = "0027_evaluation_benchmark"
down_revision = "0026_evaluation_foundation"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE evaluation_benchmark_release (
            id uuid PRIMARY KEY,
            corpus_id uuid NOT NULL REFERENCES evaluation_corpus(id),
            split text NOT NULL CHECK (split IN ('development', 'acceptance')),
            manifest_hash text NOT NULL CHECK (length(manifest_hash) = 64),
            watches jsonb NOT NULL CHECK (jsonb_typeof(watches) = 'array'),
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE evaluation_benchmark_recheck (
            release_id uuid NOT NULL REFERENCES evaluation_benchmark_release(id),
            corpus_id uuid NOT NULL REFERENCES evaluation_corpus(id),
            case_token text NOT NULL CHECK (length(case_token) = 64),
            reasons jsonb NOT NULL CHECK (jsonb_typeof(reasons) = 'array'),
            PRIMARY KEY (release_id, corpus_id, case_token)
        )
    """)
    op.execute("""
        CREATE FUNCTION guard_evaluation_benchmark_release() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'evaluation_benchmark_release is immutable' USING ERRCODE = '23514';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER freeze_evaluation_benchmark_release
        BEFORE UPDATE OR DELETE ON evaluation_benchmark_release
        FOR EACH ROW EXECUTE FUNCTION guard_evaluation_benchmark_release()
    """)


def downgrade():
    op.execute("DROP TABLE evaluation_benchmark_recheck")
    op.execute("DROP TABLE evaluation_benchmark_release")
    op.execute("DROP FUNCTION guard_evaluation_benchmark_release()")
