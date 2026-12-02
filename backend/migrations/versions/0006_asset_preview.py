"""Persist fixed-template imports and separate preview configuration."""

from pathlib import Path

from alembic import op

revision = "0006_asset_preview"
down_revision = "0005_delivery_stats"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    ddl = Path(__file__).with_name("0006_template_tables.sql").read_text(encoding="utf-8")
    for statement in ddl.split(";"):
        if statement.strip():
            connection.exec_driver_sql(statement)
    for table in ("asset_template_version", "asset_template_scope", "asset_template_row"):
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION reject_resource_snapshot_change()"
        )


def downgrade() -> None:
    raise RuntimeError("The template revision contains durable imported versions; restore a backup")
