"""Read-only grants scoped to one evaluation batch."""

from alembic import op

revision = "0030_evaluation_share"
down_revision = "0029_evaluation_cost"
branch_labels = None
depends_on = None


def upgrade():
    # Older workers kept reason strings beside permanent scores. Move only extant
    # detail copies, then discard any reasons left on already purged batches.
    op.execute("""
        UPDATE evaluation_case_detail d
        SET payload = d.payload || jsonb_build_object('reasons', (
            SELECT jsonb_object_agg(key, value->'reason')
            FROM jsonb_each(c.metric_results) WHERE value->>'reason' IS NOT NULL
        ))
        FROM evaluation_batch_case c
        WHERE d.case_result_id = c.id AND c.ordinal IS NOT NULL
    """)
    op.execute("""
        UPDATE evaluation_batch_case c SET metric_results = (
            SELECT jsonb_object_agg(key, value - 'reason') FROM jsonb_each(c.metric_results)
        ) WHERE c.ordinal IS NOT NULL AND c.metric_results <> '{}'::jsonb
    """)
    op.execute("""
        CREATE TABLE evaluation_share (
            actor_id uuid REFERENCES account(id),
            batch_id uuid REFERENCES evaluation_batch(id) ON DELETE CASCADE,
            level text NOT NULL CHECK(level IN ('summary','detail')),
            PRIMARY KEY(actor_id,batch_id)
        )
    """)


def downgrade():
    op.drop_table("evaluation_share")
