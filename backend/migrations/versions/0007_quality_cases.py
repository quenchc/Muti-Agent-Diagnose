"""Identify explicitly selected quality acceptance versions."""

import sqlalchemy as sa
from alembic import op

revision = "0007_quality_cases"
down_revision = "0006_asset_preview"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "asset_template_version",
        sa.Column("quality_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.drop_constraint("asset_template_row_source_line_check", "asset_template_row", type_="check")
    op.create_check_constraint(
        "ck_asset_template_row_source_line", "asset_template_row", "source_line > 0"
    )


def downgrade() -> None:
    raise RuntimeError("Quality case versions may exist; restore a backup")
