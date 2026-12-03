"""Record sourced assertions and versioned precedence decisions."""

from alembic import op

revision = "0012_source_rules"
down_revision = "0011_knowledge_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE knowledge_source_rule (
            id uuid PRIMARY KEY,
            topic text NOT NULL,
            version_no integer NOT NULL CHECK (version_no > 0),
            revision integer NOT NULL CHECK (revision > 0),
            config jsonb NOT NULL,
            trial jsonb,
            edited_by uuid NOT NULL REFERENCES account(id),
            published_by uuid REFERENCES account(id),
            published_at timestamptz,
            UNIQUE (topic, version_no),
            CHECK ((published_by IS NULL) = (published_at IS NULL))
        )
    """)
    op.execute("""
        CREATE TABLE knowledge_source_statement (
            id uuid PRIMARY KEY,
            version_id uuid NOT NULL,
            region_id text NOT NULL,
            topic text NOT NULL,
            fact_key text NOT NULL,
            source_kind text NOT NULL CHECK (
                source_kind IN ('capability', 'catalog', 'policy', 'historical_report', 'other')
            ),
            value text NOT NULL,
            quote text NOT NULL,
            quote_start integer NOT NULL CHECK (quote_start >= 0),
            valid_from date NOT NULL,
            valid_until date,
            reviewed boolean NOT NULL,
            replaces uuid REFERENCES knowledge_source_statement(id),
            registered_by uuid NOT NULL REFERENCES account(id),
            CHECK (valid_until IS NULL OR valid_from <= valid_until),
            FOREIGN KEY (version_id, region_id) REFERENCES knowledge_region(version_id, id)
        )
    """)
    op.execute("""
        CREATE INDEX knowledge_source_statement_fact_idx
        ON knowledge_source_statement (topic, fact_key, valid_from, valid_until)
    """)


def downgrade() -> None:
    raise RuntimeError("Source rules contain durable evidence; restore a backup")
