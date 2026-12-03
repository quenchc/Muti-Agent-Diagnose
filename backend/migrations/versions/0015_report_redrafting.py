"""Link report follow-up drafts to the confirmed requirement they revise."""

from alembic import op

revision = "0015_report_redrafting"
down_revision = "0014_diagnosis_intake"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE diagnosis_intake ADD COLUMN base_version_id uuid
            UNIQUE REFERENCES requirement_version(id),
            ADD COLUMN version_extras jsonb NOT NULL DEFAULT '{}'::jsonb
    """)


def downgrade() -> None:
    raise RuntimeError("Follow-up drafts contain durable version links; restore a backup")
