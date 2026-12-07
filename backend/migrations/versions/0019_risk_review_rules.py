"""Add versioned governance rules and trial runs for risk grading and review triggers."""

from alembic import op

revision = "0019_risk_review_rules"
down_revision = "0018_model_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE governance_rule (
            id uuid PRIMARY KEY,
            rule_type text NOT NULL CHECK (rule_type IN ('risk', 'review')),
            rule_code text NOT NULL CHECK (rule_code ~ '^[a-z0-9][a-z0-9_.-]{0,79}$'),
            version_no integer NOT NULL CHECK (version_no > 0),
            revision integer NOT NULL CHECK (revision > 0),
            status text NOT NULL CHECK (
                status IN ('draft', 'trial_passed', 'published', 'superseded')
            ),
            name text NOT NULL CHECK (btrim(name) <> ''),
            scope jsonb NOT NULL CHECK (jsonb_typeof(scope) = 'object'),
            config jsonb NOT NULL CHECK (jsonb_typeof(config) = 'object'),
            replaces uuid REFERENCES governance_rule(id),
            superseded_by uuid REFERENCES governance_rule(id),
            trial_run_id uuid,
            edited_by uuid NOT NULL REFERENCES account(id),
            published_by uuid REFERENCES account(id),
            published_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (rule_type, rule_code, version_no),
            CHECK ((published_by IS NULL) = (published_at IS NULL)),
            CHECK (
                status NOT IN ('published', 'superseded')
                OR (published_by IS NOT NULL AND trial_run_id IS NOT NULL)
            )
        )
    """)
    op.execute("""
        CREATE TABLE governance_rule_trial (
            id uuid PRIMARY KEY,
            rule_id uuid NOT NULL REFERENCES governance_rule(id) ON DELETE CASCADE,
            rule_type text NOT NULL CHECK (rule_type IN ('risk', 'review')),
            revision integer NOT NULL CHECK (revision > 0),
            samples jsonb NOT NULL CHECK (jsonb_typeof(samples) = 'array'),
            results jsonb NOT NULL CHECK (jsonb_typeof(results) = 'array'),
            passed boolean NOT NULL,
            created_by uuid NOT NULL REFERENCES account(id),
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        ALTER TABLE governance_rule
        ADD CONSTRAINT fk_governance_rule_trial_run
        FOREIGN KEY (trial_run_id) REFERENCES governance_rule_trial(id)
    """)
    op.execute("""
        CREATE INDEX ix_governance_rule_lookup
        ON governance_rule (rule_type, status, rule_code, version_no DESC)
    """)
    op.execute("""
        CREATE INDEX ix_governance_rule_trial_rule
        ON governance_rule_trial (rule_id, created_at DESC)
    """)


def downgrade() -> None:
    raise RuntimeError(
        "Governance rules contain durable risk and review audit history; restore a backup"
    )
