"""Persist a knowledge import queue and verified clause versions."""

from alembic import op

revision = "0010_knowledge"
down_revision = "0009_data_batches"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_document_visibility", "document_version", type_="check")
    op.create_check_constraint(
        "ck_document_visibility",
        "document_version",
        "visibility IN ('private','project','knowledge')",
    )
    op.execute("""
        CREATE TABLE knowledge_document (
            id uuid PRIMARY KEY REFERENCES document(id),
            current_version_no integer
        )
    """)
    op.execute("""
        CREATE TABLE knowledge_version (
            id uuid PRIMARY KEY REFERENCES document_version(id),
            batch_id uuid NOT NULL,
            imported_by uuid NOT NULL REFERENCES account(id),
            imported_at timestamptz NOT NULL DEFAULT now(),
            parse_state text NOT NULL CHECK (
                parse_state IN ('queued', 'processing', 'ready', 'no_result', 'rejected', 'failed')
            ),
            parse_message text,
            revision integer NOT NULL CHECK (revision > 0),
            attempts integer NOT NULL CHECK (attempts >= 0)
        )
    """)
    op.execute("""
        ALTER TABLE knowledge_document ADD CONSTRAINT knowledge_current_version_fk
        FOREIGN KEY (id, current_version_no) REFERENCES document_version(document_id, version_no)
    """)
    op.execute("""
        CREATE INDEX knowledge_pending_parse ON knowledge_version (imported_at, id)
        WHERE parse_state IN ('queued', 'processing')
    """)
    op.execute("""
        CREATE TABLE knowledge_region (
            version_id uuid NOT NULL REFERENCES knowledge_version(id),
            id text NOT NULL,
            position integer NOT NULL,
            source jsonb NOT NULL,
            verification jsonb,
            published_at timestamptz,
            disabled_at timestamptz,
            PRIMARY KEY (version_id, id),
            UNIQUE (version_id, position),
            CHECK (published_at IS NULL OR verification IS NOT NULL),
            CHECK (disabled_at IS NULL OR published_at IS NOT NULL)
        )
    """)


def downgrade() -> None:
    raise RuntimeError("The knowledge revision contains durable evidence; restore a backup")
