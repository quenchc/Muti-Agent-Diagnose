"""Add T-37 report PDF cache table keyed by report version, status, and permission fingerprints."""

from alembic import op

revision = "0023_report_pdf_cache"
down_revision = "0022_basis_change_screening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE report_pdf_cache (
            id uuid PRIMARY KEY,
            report_version_id uuid NOT NULL REFERENCES report_version(id) ON DELETE CASCADE,
            status_fingerprint text NOT NULL CHECK (length(status_fingerprint) = 64),
            permission_fingerprint text NOT NULL CHECK (length(permission_fingerprint) = 64),
            blob_digest varchar(64) NOT NULL REFERENCES file_blob(digest),
            exported_at timestamptz NOT NULL DEFAULT now(),
            created_at timestamptz NOT NULL DEFAULT now(),
            last_accessed_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (report_version_id, status_fingerprint, permission_fingerprint)
        )
    """)
    op.execute("""
        CREATE INDEX idx_report_pdf_cache_last_accessed
        ON report_pdf_cache (last_accessed_at)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS report_pdf_cache")
