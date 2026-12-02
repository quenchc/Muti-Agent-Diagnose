"""Register immutable delivery statistic asset versions and dated coverage evidence."""

from pathlib import Path

from alembic import op

revision = "0005_delivery_stats"
down_revision = "0004_assets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ddl = Path(__file__).with_name("0005_delivery_tables.sql").read_text(encoding="utf-8")
    connection = op.get_bind()
    for statement in ddl.split(";"):
        if statement.strip():
            connection.exec_driver_sql(statement)
    for table in (
        "delivery_asset_version",
        "delivery_asset_project",
        "delivery_stat_batch",
        "delivery_stat_scope",
    ):
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION reject_resource_snapshot_change()"
        )


def downgrade() -> None:
    raise RuntimeError("The delivery revision contains published source evidence; restore a backup")
