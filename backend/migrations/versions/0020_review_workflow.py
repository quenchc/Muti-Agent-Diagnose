"""Extend review tasks, items, merged data-owner entries, and opinions for M07-B3."""

from alembic import op

revision = "0020_review_workflow"
down_revision = "0019_risk_review_rules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE review_task
            ADD COLUMN status text NOT NULL DEFAULT 'in_review'
                CHECK (status IN (
                    'pending_assignment', 'in_review', 'returned', 'approved',
                    'rejected', 'withdrawn', 'closed', 'paused'
                )),
            ADD COLUMN withdraw_reason text,
            ADD COLUMN withdrawn_by uuid REFERENCES account(id),
            ADD COLUMN closed_at timestamptz,
            ADD COLUMN close_reason text,
            ADD COLUMN superseded_by_version_id uuid REFERENCES requirement_version(id),
            ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now()
    """)
    op.execute("""
        ALTER TABLE review_item
            DROP CONSTRAINT IF EXISTS uq_review_item_role,
            DROP CONSTRAINT IF EXISTS uq_review_item_assignee,
            ADD COLUMN project_codes text[] NOT NULL DEFAULT '{}',
            ADD COLUMN status text NOT NULL DEFAULT 'open'
                CHECK (status IN (
                    'unassigned', 'open', 'approved', 'returned', 'rejected', 'closed', 'paused'
                )),
            ADD COLUMN unassigned_reason text,
            ADD COLUMN reasons jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(reasons) = 'array'),
            ADD COLUMN gaps jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(gaps) = 'array'),
            ADD COLUMN evidence_refs jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(evidence_refs) = 'array'),
            ADD COLUMN rule_refs jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(rule_refs) = 'array'),
            ADD COLUMN assigned_at timestamptz,
            ADD COLUMN closed_at timestamptz,
            ADD COLUMN close_reason text,
            ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now()
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_review_item_non_data_role
        ON review_item (task_id, role)
        WHERE role <> 'data_owner'
    """)
    op.execute("""
        CREATE INDEX ix_review_item_assignee_status
        ON review_item (assignee_id, status)
        WHERE assignee_id IS NOT NULL
    """)
    op.execute("""
        CREATE TABLE review_item_entry (
            id uuid PRIMARY KEY,
            review_item_id uuid NOT NULL REFERENCES review_item(id) ON DELETE CASCADE,
            asset_code text NOT NULL CHECK (btrim(asset_code) <> ''),
            project_codes text[] NOT NULL DEFAULT '{}',
            reasons jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(reasons) = 'array'),
            evidence_refs jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(evidence_refs) = 'array'),
            gaps jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(gaps) = 'array'),
            status text NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'approved', 'returned', 'rejected', 'closed')),
            UNIQUE (review_item_id, asset_code)
        )
    """)
    op.execute("""
        ALTER TABLE review_opinion
            ADD COLUMN entry_id uuid REFERENCES review_item_entry(id),
            ADD COLUMN asset_code text,
            ADD COLUMN missing_materials jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(missing_materials) = 'array'),
            ADD COLUMN required_conditions jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(required_conditions) = 'array'),
            ADD COLUMN evidence_basis jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(evidence_basis) = 'array')
    """)


def downgrade() -> None:
    raise RuntimeError(
        "Review workflow records durable audit opinions and task history; restore a backup"
    )
