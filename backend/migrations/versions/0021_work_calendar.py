"""Add enterprise work calendar configuration, exception dates, and review item SLA fields."""

from alembic import op

revision = "0021_work_calendar"
down_revision = "0020_review_workflow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE work_calendar_config (
            id smallint PRIMARY KEY CHECK (id = 1),
            review_sla_days integer NOT NULL DEFAULT 3 CHECK (review_sla_days BETWEEN 1 AND 60),
            updated_by uuid REFERENCES account(id),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("INSERT INTO work_calendar_config (id, review_sla_days) VALUES (1, 3)")
    op.execute("""
        CREATE TABLE work_calendar_exception (
            day date PRIMARY KEY,
            kind text NOT NULL CHECK (kind IN ('holiday', 'workday')),
            note text NOT NULL DEFAULT '',
            updated_by uuid REFERENCES account(id),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        ALTER TABLE review_item
            ADD COLUMN sla_business_days integer NOT NULL DEFAULT 3
                CHECK (sla_business_days BETWEEN 1 AND 60),
            ADD COLUMN active_since timestamptz,
            ADD COLUMN paused_at timestamptz,
            ADD COLUMN elapsed_work_seconds integer NOT NULL DEFAULT 0
                CHECK (elapsed_work_seconds >= 0),
            ADD COLUMN due_at timestamptz
    """)


def downgrade() -> None:
    raise RuntimeError(
        "Work calendar exceptions and review SLA timestamps are audit history; restore a backup"
    )
