"""Keep budget ceilings separate from immutable accounting periods and attempts."""

from alembic import op

revision = "0018_model_budget"
down_revision = "0017_diagnosis_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE model_budget_month (
            month date PRIMARY KEY CHECK (extract(day from month) = 1),
            amount numeric(28,12) NOT NULL CHECK (amount >= 0 AND amount < 'Infinity')
        )
    """)
    op.execute("""
        CREATE TABLE diagnosis_budget_limit (
            task_id uuid PRIMARY KEY REFERENCES diagnosis_task(id) ON DELETE CASCADE,
            amount numeric(28,12) NOT NULL CHECK (amount > 5 AND amount < 'Infinity')
        )
    """)
    op.execute("""
        CREATE INDEX model_call_provider_response_idx ON model_call_ledger (provider_response_id)
        WHERE provider_response_id IS NOT NULL
    """)


def downgrade() -> None:
    raise RuntimeError("Earlier versions would ignore configured budget limits; restore a backup")
