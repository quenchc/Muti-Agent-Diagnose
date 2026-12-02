"""Persist published data manifests and bind them to confirmed requirement versions."""

from pathlib import Path

from alembic import op

revision = "0009_data_batches"
down_revision = "0008_quality_rules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ddl = Path(__file__).with_name("0009_data_batch_tables.sql").read_text(encoding="utf-8")
    for statement in ddl.split(";"):
        if statement.strip():
            op.execute(statement)
    for name in (
        "data_batch",
        "data_batch_project",
        "data_batch_asset",
        "data_batch_check",
        "report_batch_check",
    ):
        op.execute(
            f"CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE ON {name} "
            "FOR EACH ROW EXECUTE FUNCTION reject_resource_snapshot_change()"
        )
    op.execute("""
        CREATE FUNCTION reject_data_batch_append() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM data_batch WHERE batch_id = NEW.batch_id) THEN
                RAISE EXCEPTION 'Published data batch content cannot be extended';
            END IF;
            RETURN NEW;
        END;
        $$
        """)
    for name in ("data_batch_project", "data_batch_asset"):
        op.execute(
            f"CREATE TRIGGER {name}_closed BEFORE INSERT ON {name} "
            "FOR EACH ROW EXECUTE FUNCTION reject_data_batch_append()"
        )


def downgrade() -> None:
    raise RuntimeError("The data batch revision contains durable evidence; restore a backup")
