"""Store evaluation scores and evidence separately for manual development retention."""

from alembic import op

revision = "0025_eval_retention"
down_revision = "0024_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE evaluation_batch (
            id uuid PRIMARY KEY,
            kind text NOT NULL CHECK (kind IN ('development', 'independent')),
            state text NOT NULL CHECK (state IN ('queued', 'running', 'paused', 'ended')),
            ended_at timestamptz,
            pending_review boolean NOT NULL DEFAULT false,
            pending_reconciliation boolean NOT NULL DEFAULT false,
            versions jsonb NOT NULL CHECK (jsonb_typeof(versions) = 'object'),
            group_summary jsonb NOT NULL DEFAULT '{}'
                CHECK (jsonb_typeof(group_summary) = 'object'),
            detail_purged_at timestamptz,
            CHECK ((state = 'ended') = (ended_at IS NOT NULL)),
            CHECK (detail_purged_at IS NULL OR kind = 'development')
        )
    """)
    op.execute("""
        CREATE TABLE evaluation_batch_case (
            id uuid PRIMARY KEY,
            batch_id uuid NOT NULL REFERENCES evaluation_batch(id),
            case_key text NOT NULL CHECK (case_key <> ''),
            case_version text NOT NULL CHECK (case_version <> ''),
            metric_results jsonb NOT NULL CHECK (jsonb_typeof(metric_results) = 'object'),
            UNIQUE (batch_id, case_key, case_version)
        )
    """)
    op.execute("""
        CREATE TABLE evaluation_case_detail (
            case_result_id uuid PRIMARY KEY REFERENCES evaluation_batch_case(id),
            payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object')
        )
    """)
    op.execute("""
        CREATE FUNCTION guard_purged_evaluation_detail() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM 1 FROM evaluation_batch_case AS c
                JOIN evaluation_batch AS b ON b.id = c.batch_id
                WHERE c.id = NEW.case_result_id AND b.detail_purged_at IS NULL
                FOR KEY SHARE OF b;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'evaluation batch details cannot be restored'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_purged_evaluation_detail BEFORE INSERT OR UPDATE OF case_result_id
            ON evaluation_case_detail FOR EACH ROW EXECUTE FUNCTION guard_purged_evaluation_detail()
    """)
    op.execute("""
        CREATE TABLE evaluation_version_reference (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            batch_id uuid NOT NULL REFERENCES evaluation_batch(id),
            requirement_version_id uuid REFERENCES requirement_version(id),
            document_version_id uuid REFERENCES document_version(id),
            knowledge_version_id uuid REFERENCES knowledge_version(id),
            report_version_id uuid REFERENCES report_version(id),
            diagnosis_task_id uuid REFERENCES diagnosis_task(id),
            CHECK (num_nonnulls(requirement_version_id, document_version_id,
                                knowledge_version_id, report_version_id, diagnosis_task_id) = 1)
        )
    """)
    for source in (
        "requirement_version",
        "document_version",
        "knowledge_version",
        "report_version",
        "diagnosis_task",
    ):
        op.execute(f"""
            CREATE UNIQUE INDEX evaluation_ref_{source}_idx ON evaluation_version_reference
                ({source}_id, batch_id) WHERE {source}_id IS NOT NULL
        """)
    op.execute("""
        CREATE TABLE evaluation_retention_preview (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL UNIQUE REFERENCES account(id),
            batch_ids uuid[] NOT NULL CHECK (cardinality(batch_ids) > 0),
            fingerprint text NOT NULL CHECK (length(fingerprint) = 64)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE evaluation_retention_preview")
    op.execute("DROP TABLE evaluation_version_reference")
    op.execute("DROP TABLE evaluation_case_detail")
    op.execute("DROP FUNCTION guard_purged_evaluation_detail()")
    op.execute("DROP TABLE evaluation_batch_case")
    op.execute("DROP TABLE evaluation_batch")
