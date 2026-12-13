"""Schedule registered evaluation runs while retaining historical result rows."""

from alembic import op

revision = "0028_evaluation_queue"
down_revision = "0027_evaluation_benchmark"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE evaluation_plan (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL REFERENCES account(id),
            release_id uuid NOT NULL REFERENCES evaluation_benchmark_release(id),
            system_version text NOT NULL CHECK (btrim(system_version) <> ''),
            spending_limit numeric(28,12) NOT NULL
                CHECK (spending_limit > 0 AND spending_limit < 'Infinity'),
            items jsonb NOT NULL CHECK (jsonb_array_length(items) > 0),
            projects jsonb NOT NULL CHECK (jsonb_array_length(projects) > 0)
        )
    """)
    op.execute("CREATE SEQUENCE evaluation_ticket")
    op.execute("""
        CREATE TRIGGER freeze_evaluation_plan BEFORE UPDATE OR DELETE ON evaluation_plan
        FOR EACH ROW EXECUTE FUNCTION guard_evaluation_benchmark_release()
    """)
    op.execute("""
        ALTER TABLE evaluation_batch
        ADD COLUMN plan_id uuid REFERENCES evaluation_plan(id),
        ADD COLUMN actor_id uuid REFERENCES account(id),
        ADD COLUMN request_id uuid,
        ADD COLUMN ticket bigint UNIQUE,
        ADD COLUMN pause_reason text,
        ADD COLUMN blocked_ceiling jsonb,
        ADD CONSTRAINT evaluation_submit_once UNIQUE(actor_id, request_id),
        ADD CHECK (num_nonnulls(plan_id, actor_id, request_id, ticket) IN (0,4))
    """)
    op.execute("""
        CREATE UNIQUE INDEX evaluation_running_slot ON evaluation_batch (state)
        WHERE state='running' AND plan_id IS NOT NULL
    """)
    op.execute("""
        ALTER TABLE evaluation_batch_case
        ADD COLUMN ordinal integer,
        ADD COLUMN started_at timestamptz,
        ADD COLUMN finished_at timestamptz,
        ADD UNIQUE(batch_id,ordinal)
    """)


def downgrade():
    op.execute("ALTER TABLE evaluation_batch_case DROP ordinal, DROP started_at, DROP finished_at")
    op.execute(
        "ALTER TABLE evaluation_batch DROP plan_id, DROP actor_id, DROP request_id, "
        "DROP ticket, DROP pause_reason, DROP blocked_ceiling"
    )
    op.execute("DROP SEQUENCE evaluation_ticket")
    op.execute("DROP TABLE evaluation_plan")
