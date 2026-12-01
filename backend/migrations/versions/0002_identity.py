"""Add account, authorization, and audit tables."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002_identity"
down_revision = "0001_m01_baseline"
branch_labels = None
depends_on = None


def _grant_columns():
    return (
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("account.id"), nullable=False),
        sa.Column("granted_by", sa.Uuid(), sa.ForeignKey("account.id"), nullable=True),
        sa.Column(
            "granted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )


def _create_grant_index(table: str, scope: str) -> None:
    op.create_index(
        f"uq_{table}_active",
        table,
        ["account_id", scope],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def upgrade() -> None:
    op.create_table(
        "account",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("must_change_password", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("failed_attempts", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("username", name="account_username_key"),
        sa.CheckConstraint(
            "username <> '' AND username = lower(btrim(username))",
            name="ck_account_username_normalized",
        ),
        sa.CheckConstraint("failed_attempts >= 0", name="ck_account_failed_attempts"),
        sa.CheckConstraint(
            "password_hash IS NOT NULL OR (NOT active AND must_change_password)",
            name="ck_account_pending_enrollment",
        ),
    )
    op.create_table(
        "auth_session",
        sa.Column("token_digest", sa.String(length=64), primary_key=True),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("account.id"), nullable=False),
        sa.Column(
            "last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_auth_session_account_id", "auth_session", ["account_id"])

    op.create_table(
        "project",
        sa.Column("code", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
    )
    op.create_table(
        "project_field",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_code", sa.Text(), sa.ForeignKey("project.code"), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("sensitivity", sa.Text(), nullable=False),
        sa.UniqueConstraint("project_code", "code", name="uq_project_field_code"),
        sa.CheckConstraint(
            "sensitivity IN ('public', 'internal', 'restricted')",
            name="ck_project_field_sensitivity",
        ),
    )

    op.create_table(
        "role_grant",
        *_grant_columns(),
        sa.Column("role", sa.Text(), nullable=False),
        sa.CheckConstraint("account_id <> granted_by", name="ck_role_grant_no_self"),
        sa.CheckConstraint(
            "role IN ('admin', 'requester', 'architecture_reviewer', "
            "'data_owner', 'security_reviewer')",
            name="ck_role_grant_role",
        ),
    )
    _create_grant_index("role_grant", "role")
    op.create_table(
        "permission_grant",
        *_grant_columns(),
        sa.Column("permission", sa.Text(), nullable=False),
        sa.CheckConstraint("account_id <> granted_by", name="ck_permission_grant_no_self"),
        sa.CheckConstraint(
            "permission IN ('manage_budget', 'raise_task_limit', 'publish_risk_rules', "
            "'publish_review_rules', 'publish_source_rules', 'publish_quality_rules', "
            "'publish_knowledge', 'start_evaluation', 'manage_work_calendar')",
            name="ck_permission_grant_permission",
        ),
    )
    _create_grant_index("permission_grant", "permission")
    op.create_table(
        "project_grant",
        *_grant_columns(),
        sa.Column("project_code", sa.Text(), sa.ForeignKey("project.code"), nullable=False),
        sa.Column("access", sa.Text(), nullable=False),
        sa.CheckConstraint("account_id <> granted_by", name="ck_project_grant_no_self"),
        sa.CheckConstraint("access IN ('read', 'contribute')", name="ck_project_grant_access"),
    )
    _create_grant_index("project_grant", "project_code")
    op.create_table(
        "field_grant",
        *_grant_columns(),
        sa.Column("field_id", sa.Uuid(), sa.ForeignKey("project_field.id"), nullable=False),
        sa.CheckConstraint("account_id <> granted_by", name="ck_field_grant_no_self"),
    )
    _create_grant_index("field_grant", "field_id")

    op.create_table(
        "audit_log",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("account.id"), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("object_type", sa.Text(), nullable=False),
        sa.Column("object_id", sa.Text(), nullable=False),
        sa.Column("before", JSONB(), nullable=True),
        sa.Column("after", JSONB(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_audit_log_object", "audit_log", ["object_type", "object_id", "created_at"])


def downgrade() -> None:
    raise RuntimeError(
        "The identity revision contains durable authorization and audit history; restore a backup"
    )
