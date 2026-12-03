"""Index verified knowledge passages and record sourced, scoped terminology."""

from alembic import op

revision = "0011_knowledge_index"
down_revision = "0010_knowledge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE knowledge_version ADD COLUMN system_code text")
    op.execute("""
        CREATE TABLE knowledge_index (
            version_id uuid PRIMARY KEY REFERENCES knowledge_version(id),
            revision integer NOT NULL,
            settings text NOT NULL,
            retry_at timestamptz
        )
    """)
    op.execute("""
        CREATE TABLE knowledge_chunk (
            id uuid PRIMARY KEY,
            version_id uuid NOT NULL,
            region_id text NOT NULL,
            position integer NOT NULL CHECK (position >= 0),
            text text NOT NULL,
            locator jsonb NOT NULL,
            terms text NOT NULL,
            tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, terms)) STORED,
            embedding vector(1024),
            retry_at timestamptz,
            generation uuid NOT NULL,
            FOREIGN KEY (version_id, region_id) REFERENCES knowledge_region(version_id, id),
            UNIQUE (version_id, region_id, position)
        )
    """)
    op.execute("CREATE INDEX knowledge_chunk_terms_idx ON knowledge_chunk USING gin (tsv)")
    op.execute("""
        CREATE INDEX knowledge_chunk_vector_idx ON knowledge_chunk USING hnsw
        (embedding vector_cosine_ops) WHERE embedding IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX knowledge_chunk_pending_idx ON knowledge_chunk (retry_at, version_id, id)
        WHERE embedding IS NULL
    """)
    op.execute("""
        CREATE TABLE knowledge_term (
            id uuid PRIMARY KEY,
            version_id uuid NOT NULL,
            region_id text NOT NULL,
            system_name text NOT NULL,
            canonical text NOT NULL,
            aliases text[] NOT NULL CHECK (cardinality(aliases) > 0),
            quote text NOT NULL,
            quote_start integer NOT NULL CHECK (quote_start >= 0),
            entry_key text NOT NULL,
            disabled_at timestamptz,
            FOREIGN KEY (version_id, region_id) REFERENCES knowledge_region(version_id, id)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX knowledge_term_enabled_idx
        ON knowledge_term (version_id, region_id, entry_key) WHERE disabled_at IS NULL
    """)


def downgrade() -> None:
    raise RuntimeError(
        "The knowledge index revision contains verified terminology; restore a backup"
    )
