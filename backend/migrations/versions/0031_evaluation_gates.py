"""Versioned, append-only development calibration approvals."""

from alembic import op

revision = "0031_evaluation_gates"
down_revision = "0030_evaluation_share"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE evaluation_plan ADD COLUMN code_commit text")
    op.execute("""
        CREATE TABLE evaluation_gate (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL REFERENCES account(id),
            batch_id uuid NOT NULL REFERENCES evaluation_batch(id),
            config jsonb NOT NULL CHECK(jsonb_typeof(config)='object'),
            approved_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TRIGGER freeze_evaluation_gate BEFORE UPDATE OR DELETE ON evaluation_gate
        FOR EACH ROW EXECUTE FUNCTION guard_evaluation_benchmark_release()
    """)


def downgrade():
    op.drop_table("evaluation_gate")
    op.drop_column("evaluation_plan", "code_commit")
