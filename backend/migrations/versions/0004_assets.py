"""Create the canonical business asset tables and delivery history."""

from pathlib import Path

from alembic import op

revision = "0004_assets"
down_revision = "0003_resources"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ddl = Path(__file__).with_name("0004_asset_tables.sql").read_text(encoding="utf-8")
    connection = op.get_bind()
    for statement in ddl.split(";"):
        if statement.strip():
            connection.exec_driver_sql(statement)


def downgrade() -> None:
    raise RuntimeError("The asset revision contains business data and history; restore a backup")
