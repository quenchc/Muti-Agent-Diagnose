"""Persist quality rule drafts, immutable trials and releases, and field lifecycle metadata."""

from pathlib import Path

from alembic import op

revision = "0008_quality_rules"
down_revision = "0007_quality_cases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ddl = Path(__file__).with_name("0008_quality_rule_tables.sql").read_text(encoding="utf-8")
    for statement in ddl.split(";"):
        if statement.strip():
            op.get_bind().exec_driver_sql(statement)
    for table in ("quality_rule_trial", "quality_rule_release", "quality_field_catalog"):
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION reject_resource_snapshot_change()"
        )


def downgrade() -> None:
    raise RuntimeError("This revision contains published rules; restore a backup")
