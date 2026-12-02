from sqlalchemy import Boolean, DateTime, Integer, Text, Uuid, column, table
from sqlalchemy.dialects.postgresql import JSONB

drafts = table(
    "quality_rule_draft",
    column("asset", Text),
    column("code", Text),
    column("revision", Integer),
    column("head", Integer),
    column("copied_from", Integer),
    column("data", JSONB),
    column("changes", JSONB),
    column("edited_by", Uuid),
)
trials = table(
    "quality_rule_trial",
    column("id", Uuid),
    column("asset", Text),
    column("code", Text),
    column("revision", Integer),
    column("fingerprint", Text),
    column("data", JSONB),
    column("approved", Boolean),
    column("result", JSONB),
    column("created_by", Uuid),
    column("created_at", DateTime(timezone=True)),
)
releases = table(
    "quality_rule_release",
    column("asset", Text),
    column("code", Text),
    column("version", Integer),
    column("data", JSONB),
    column("copied_from", Integer),
    column("changes", JSONB),
    column("draft_revision", Integer),
    column("trial_id", Uuid),
    column("released_by", Uuid),
    column("released_at", DateTime(timezone=True)),
)
catalogs = table(
    "quality_field_catalog",
    column("asset", Text),
    column("version", Text),
    column("project_code", Text),
    column("data", JSONB),
)
