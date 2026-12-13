"""Bind billable attempts to case runs and persist server-issued previews."""

from alembic import op

revision = "0029_evaluation_cost"
down_revision = "0028_evaluation_queue"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE model_call_ledger ADD COLUMN evaluation_case_id uuid
            REFERENCES evaluation_batch_case(id)
            CHECK (evaluation_case_id IS NULL OR scope='evaluation')
    """)
    op.execute("""
        CREATE INDEX model_call_evaluation_case_idx ON model_call_ledger(evaluation_case_id)
        WHERE evaluation_case_id IS NOT NULL
    """)
    op.execute("""
        CREATE TABLE evaluation_cost_preview (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL REFERENCES account(id),
            plan_id uuid NOT NULL REFERENCES evaluation_plan(id),
            request_id uuid NOT NULL,
            scorer jsonb NOT NULL,
            estimate jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE(actor_id, request_id)
        )
    """)


def downgrade():
    op.execute("DROP TABLE evaluation_cost_preview")
    op.execute("ALTER TABLE model_call_ledger DROP COLUMN evaluation_case_id")
