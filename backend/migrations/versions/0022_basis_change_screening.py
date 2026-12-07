"""Add clause mapping revisions, basis impact screening records, and review pause reasons."""

from alembic import op

revision = "0022_basis_change_screening"
down_revision = "0021_work_calendar"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE clause_mapping_revision (
            id uuid PRIMARY KEY,
            old_version_id uuid NOT NULL REFERENCES document_version(id),
            new_version_id uuid NOT NULL REFERENCES document_version(id),
            revision_no integer NOT NULL CHECK (revision_no > 0),
            status text NOT NULL CHECK (status IN ('draft', 'confirmed')),
            entries jsonb NOT NULL CHECK (jsonb_typeof(entries) = 'array'),
            reason text NOT NULL DEFAULT '',
            previous_revision_id uuid REFERENCES clause_mapping_revision(id),
            created_by uuid NOT NULL REFERENCES account(id),
            confirmed_by uuid REFERENCES account(id),
            confirmed_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (old_version_id, new_version_id, revision_no),
            CHECK (old_version_id <> new_version_id),
            CHECK ((status = 'confirmed') = (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE TABLE basis_impact_record (
            id uuid PRIMARY KEY,
            source_kind text NOT NULL CHECK (source_kind IN ('governance_rule', 'clause_mapping')),
            rule_id uuid REFERENCES governance_rule(id),
            mapping_revision_id uuid REFERENCES clause_mapping_revision(id),
            requirement_version_id uuid NOT NULL REFERENCES requirement_version(id),
            diagnosis_task_id uuid REFERENCES diagnosis_task(id),
            report_version_id uuid REFERENCES report_version(id),
            review_task_id uuid REFERENCES review_task(id),
            verdict text NOT NULL CHECK (
                verdict IN (
                    'hit', 'needs_verification', 'excluded',
                    'needs_rediagnosis', 'needs_check', 'preserved'
                )
            ),
            matched_fields jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(matched_fields) = 'array'),
            missing_fields jsonb NOT NULL DEFAULT '[]'
                CHECK (jsonb_typeof(missing_fields) = 'array'),
            clarification_question text,
            summary text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE INDEX ix_basis_impact_report
        ON basis_impact_record (report_version_id, created_at DESC)
        WHERE report_version_id IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX ix_basis_impact_diagnosis
        ON basis_impact_record (diagnosis_task_id, created_at DESC)
        WHERE diagnosis_task_id IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX ix_basis_impact_mapping
        ON basis_impact_record (mapping_revision_id)
        WHERE mapping_revision_id IS NOT NULL
    """)
    op.execute("""
        CREATE TABLE review_pause_reason (
            id uuid PRIMARY KEY,
            review_task_id uuid NOT NULL REFERENCES review_task(id) ON DELETE CASCADE,
            source_kind text NOT NULL CHECK (
                source_kind IN ('governance_rule', 'clause_mapping', 'manual')
            ),
            source_ref_id uuid,
            mapping_revision_id uuid REFERENCES clause_mapping_revision(id),
            reason text NOT NULL,
            active boolean NOT NULL DEFAULT true,
            paused_at timestamptz NOT NULL DEFAULT now(),
            resolved_at timestamptz,
            resolved_by_mapping_revision_id uuid REFERENCES clause_mapping_revision(id),
            resolution_note text
        )
    """)
    op.execute("""
        CREATE INDEX ix_review_pause_reason_task_active
        ON review_pause_reason (review_task_id, active)
    """)
    op.execute("""
        ALTER TABLE diagnosis_task
            ADD COLUMN basis_pause jsonb
    """)


def downgrade() -> None:
    raise RuntimeError(
        "Basis change screening preserves immutable impact history and clause mapping revisions"
    )
