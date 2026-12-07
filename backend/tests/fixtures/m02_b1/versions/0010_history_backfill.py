"""Exercise an explicit history backfill using a test-only revision."""

from alembic import op

revision = "0010_history_backfill"
down_revision = "0022_basis_change_screening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE history_report ADD COLUMN answer_version_id text")
    op.execute("UPDATE history_report SET answer_version_id = legacy_answer_id")
    op.execute("ALTER TABLE history_report ALTER COLUMN answer_version_id SET NOT NULL")
    op.execute(
        "ALTER TABLE history_report ADD FOREIGN KEY (answer_version_id) REFERENCES history_answer"
    )
