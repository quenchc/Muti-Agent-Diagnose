"""Add versioned resources, files, sharing, and review records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "0003_resources"
down_revision = "0002_identity"
branch_labels = None
depends_on = None


def _timestamp(name: str):
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    op.create_table(
        "requirement",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("account.id"), nullable=False),
    )
    op.create_table(
        "requirement_version",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("requirement_id", sa.Uuid(), sa.ForeignKey("requirement.id"), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("project_codes", ARRAY(sa.Text()), nullable=False),
        sa.Column("fields", JSONB(), nullable=False),
        sa.Column("confirmed_by", sa.Uuid(), sa.ForeignKey("account.id"), nullable=False),
        _timestamp("confirmed_at"),
        sa.UniqueConstraint("requirement_id", "version_no", name="uq_requirement_version_no"),
        sa.UniqueConstraint("requirement_id", "id", name="uq_requirement_version_requirement_id"),
        sa.CheckConstraint(
            "cardinality(project_codes) > 0", name="ck_requirement_version_projects"
        ),
    )
    op.create_table(
        "requirement_draft",
        sa.Column("requirement_id", sa.Uuid(), sa.ForeignKey("requirement.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("base_version_id", sa.Uuid()),
        sa.Column("project_codes", ARRAY(sa.Text()), nullable=False),
        sa.Column("fields", JSONB(), nullable=False),
        sa.Column(
            "attachment_version_ids",
            ARRAY(sa.Uuid()),
            server_default=sa.text("'{}'::uuid[]"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["requirement_id", "base_version_id"],
            ["requirement_version.requirement_id", "requirement_version.id"],
            name="fk_requirement_draft_base_version",
        ),
        sa.CheckConstraint("cardinality(project_codes) > 0", name="ck_requirement_draft_projects"),
    )
    op.create_table(
        "file_blob",
        sa.Column("digest", sa.String(length=64), primary_key=True),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        _timestamp("created_at"),
        sa.CheckConstraint("byte_size >= 0", name="ck_file_blob_byte_size"),
    )
    op.create_table(
        "document",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("account.id"), nullable=False),
        sa.Column("project_code", sa.Text(), sa.ForeignKey("project.code"), nullable=False),
    )
    op.create_table(
        "document_version",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), sa.ForeignKey("document.id"), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column(
            "blob_digest", sa.String(length=64), sa.ForeignKey("file_blob.digest"), nullable=False
        ),
        sa.Column("visibility", sa.Text(), nullable=False),
        sa.Column(
            "required_fields",
            ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        _timestamp("created_at"),
        sa.UniqueConstraint("document_id", "version_no", name="uq_document_version_no"),
        sa.CheckConstraint("visibility IN ('private', 'project')", name="ck_document_visibility"),
    )
    op.create_table(
        "requirement_attachment",
        sa.Column(
            "requirement_version_id",
            sa.Uuid(),
            sa.ForeignKey("requirement_version.id"),
            primary_key=True,
        ),
        sa.Column(
            "document_version_id",
            sa.Uuid(),
            sa.ForeignKey("document_version.id"),
            primary_key=True,
        ),
    )
    op.create_table(
        "report",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("requirement_id", sa.Uuid(), sa.ForeignKey("requirement.id"), nullable=False),
    )
    op.create_table(
        "report_version",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("report_id", sa.Uuid(), sa.ForeignKey("report.id"), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column(
            "requirement_version_id",
            sa.Uuid(),
            sa.ForeignKey("requirement_version.id"),
            nullable=False,
        ),
        sa.Column("sections", JSONB(), nullable=False),
        sa.Column("diagnosis_status", sa.Text(), nullable=False),
        sa.Column("pdf_digest", sa.String(length=64), sa.ForeignKey("file_blob.digest")),
        _timestamp("created_at"),
        sa.UniqueConstraint("report_id", "version_no", name="uq_report_version_no"),
    )
    op.create_table(
        "report_evidence",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "report_version_id", sa.Uuid(), sa.ForeignKey("report_version.id"), nullable=False
        ),
        sa.Column(
            "document_version_id", sa.Uuid(), sa.ForeignKey("document_version.id"), nullable=False
        ),
        sa.Column("field_code", sa.Text()),
    )
    op.create_table(
        "version_share",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("requirement_version_id", sa.Uuid(), sa.ForeignKey("requirement_version.id")),
        sa.Column("document_version_id", sa.Uuid(), sa.ForeignKey("document_version.id")),
        sa.Column("report_version_id", sa.Uuid(), sa.ForeignKey("report_version.id")),
        sa.Column("recipient_id", sa.Uuid(), sa.ForeignKey("account.id"), nullable=False),
        sa.Column("shared_by", sa.Uuid(), sa.ForeignKey("account.id"), nullable=False),
        _timestamp("shared_at"),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_by", sa.Uuid(), sa.ForeignKey("account.id")),
        sa.Column("revoke_reason", sa.Text()),
        sa.CheckConstraint(
            "num_nonnulls(requirement_version_id, document_version_id, report_version_id) = 1",
            name="ck_version_share_target",
        ),
        sa.CheckConstraint(
            "revoked_at IS NOT NULL OR (revoked_by IS NULL AND revoke_reason IS NULL)",
            name="ck_version_share_revocation",
        ),
    )
    for resource in ("requirement", "document", "report"):
        version_id = f"{resource}_version_id"
        op.create_index(
            f"uq_version_share_{resource}_active",
            "version_share",
            [version_id, "recipient_id"],
            unique=True,
            postgresql_where=sa.text(f"revoked_at IS NULL AND {version_id} IS NOT NULL"),
        )
    op.create_index("ix_version_share_recipient_id", "version_share", ["recipient_id"])
    op.create_table(
        "review_task",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "report_version_id", sa.Uuid(), sa.ForeignKey("report_version.id"), nullable=False
        ),
        _timestamp("created_at"),
        sa.UniqueConstraint("report_version_id", name="uq_review_task_report_version"),
    )
    op.create_table(
        "review_item",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("task_id", sa.Uuid(), sa.ForeignKey("review_task.id"), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("assignee_id", sa.Uuid(), sa.ForeignKey("account.id")),
        sa.UniqueConstraint("task_id", "role", name="uq_review_item_role"),
        sa.UniqueConstraint("task_id", "assignee_id", name="uq_review_item_assignee"),
    )
    op.create_table(
        "review_material",
        sa.Column("review_item_id", sa.Uuid(), sa.ForeignKey("review_item.id"), primary_key=True),
        sa.Column(
            "document_version_id",
            sa.Uuid(),
            sa.ForeignKey("document_version.id"),
            primary_key=True,
        ),
    )
    op.create_table(
        "review_opinion",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("review_item_id", sa.Uuid(), sa.ForeignKey("review_item.id"), nullable=False),
        sa.Column("author_id", sa.Uuid(), sa.ForeignKey("account.id"), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("comments", sa.Text(), nullable=False),
        _timestamp("created_at"),
    )
    op.execute(
        """
        CREATE FUNCTION reject_resource_snapshot_change() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is immutable', TG_TABLE_NAME
                USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$
        """
    )
    for table in (
        "requirement_version",
        "document_version",
        "report_version",
        "requirement_attachment",
        "report_evidence",
        "review_opinion",
    ):
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION reject_resource_snapshot_change()"
        )


def downgrade() -> None:
    raise RuntimeError(
        "The resources revision contains durable versions, shares, and review history; "
        "restore a backup"
    )
