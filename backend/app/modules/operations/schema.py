from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path

import psycopg
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect
from sqlalchemy.exc import SQLAlchemyError

from app.database import get_engine

LOCK_KEY = 731148
LOCK_MIGRATION = 201
MAINTENANCE = "python -m app.modules.operations.db upgrade"
BILLING_TABLES = {"model_price", "model_call_ledger"}
IDENTITY_REVISION = "0002_identity"
IDENTITY_TABLES = {
    "account",
    "audit_log",
    "auth_session",
    "field_grant",
    "permission_grant",
    "project",
    "project_field",
    "project_grant",
    "role_grant",
}
RESOURCES_REVISION = "0003_resources"
RESOURCES_TABLES = {
    "document",
    "document_version",
    "file_blob",
    "report",
    "report_evidence",
    "report_version",
    "requirement",
    "requirement_attachment",
    "requirement_draft",
    "requirement_version",
    "review_item",
    "review_material",
    "review_opinion",
    "review_task",
    "version_share",
}
ASSETS_REVISION = "0004_assets"
ASSETS_TABLES = {
    "asset_catalog",
    "asset_delivery_history",
    "asset_milestone",
    "asset_production_batch",
    "asset_project",
    "asset_quality_record",
    "asset_research_task",
    "asset_source_project_mapping",
}
DELIVERY_REVISION = "0005_delivery_stats"
DELIVERY_TABLES = {
    "delivery_asset_project",
    "delivery_asset_version",
    "delivery_stat_batch",
    "delivery_stat_scope",
}
PREVIEW_REVISION = "0006_asset_preview"
PREVIEW_TABLES = {
    "asset_preview_config",
    "asset_template_row",
    "asset_template_scope",
    "asset_template_version",
}
QUALITY_RULE_REVISION = "0008_quality_rules"
QUALITY_RULE_TABLES = {
    "quality_field_catalog",
    "quality_rule_draft",
    "quality_rule_release",
    "quality_rule_trial",
}
DATA_BATCH_REVISION = "0009_data_batches"
DATA_BATCH_TABLES = {
    "data_batch",
    "data_batch_asset",
    "data_batch_check",
    "data_batch_current",
    "data_batch_project",
    "data_batch_reader",
    "report_batch_check",
}
KNOWLEDGE_REVISION = "0010_knowledge"
KNOWLEDGE_TABLES = {"knowledge_document", "knowledge_version", "knowledge_region"}
KNOWLEDGE_INDEX_REVISION = "0011_knowledge_index"
KNOWLEDGE_INDEX_TABLES = {"knowledge_chunk", "knowledge_index", "knowledge_term"}
SOURCE_REVISION = "0012_source_rules"
SOURCE_TABLES = {"knowledge_source_rule", "knowledge_source_statement"}
QA_REVISION = "0013_question_answering"
QA_TABLES = {"qa_session", "qa_question", "qa_attempt"}
INTAKE_REVISION = "0014_diagnosis_intake"
INTAKE_TABLES = {"diagnosis_intake", "diagnosis_task", "qa_session_attachment"}
PROGRESS_REVISION = "0016_diagnosis_progress"
PROGRESS_TABLES = {"diagnosis_event"}
EXECUTION_REVISION = "0017_diagnosis_execution"
EXECUTION_TABLES = {"diagnosis_call", "diagnosis_checkpoint", "diagnosis_checkpoint_write"}
BUDGET_REVISION = "0018_model_budget"
BUDGET_TABLES = {"model_budget_month", "diagnosis_budget_limit"}
GOVERNANCE_REVISION = "0019_risk_review_rules"
GOVERNANCE_TABLES = {"governance_rule", "governance_rule_trial"}
REVIEW_WORKFLOW_REVISION = "0020_review_workflow"
REVIEW_WORKFLOW_TABLES = {"review_item_entry"}
CALENDAR_REVISION = "0021_work_calendar"
CALENDAR_TABLES = {"work_calendar_config", "work_calendar_exception"}
IMPACT_REVISION = "0022_basis_change_screening"
IMPACT_TABLES = {"clause_mapping_revision", "basis_impact_record", "review_pause_reason"}
REPORT_PDF_CACHE_REVISION = "0023_report_pdf_cache"
REPORT_PDF_CACHE_TABLES = {"report_pdf_cache"}
RETENTION_REVISION = "0024_retention"
RETENTION_TABLES = {"retention_blob_gc", "retention_version_watermark", "retention_diagnosis_gap"}
EVALUATION_RETENTION_REVISION = "0025_eval_retention"
EVALUATION_RETENTION_TABLES = {
    "evaluation_batch",
    "evaluation_batch_case",
    "evaluation_case_detail",
    "evaluation_version_reference",
    "evaluation_retention_preview",
}
EVALUATION_FOUNDATION_REVISION = "0026_evaluation_foundation"
EVALUATION_FOUNDATION_TABLES = {
    "evaluation_corpus",
    "evaluation_corpus_region",
    "evaluation_atomic_review",
}
EVALUATION_BENCHMARK_REVISION = "0027_evaluation_benchmark"
EVALUATION_BENCHMARK_TABLES = {"evaluation_benchmark_release", "evaluation_benchmark_recheck"}


@dataclass(frozen=True)
class SchemaStatus:
    state: str
    current: str | None
    target: str

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    def details(self) -> dict:
        return {**asdict(self), "maintenance": MAINTENANCE}


def migration_config() -> Config:
    return Config(str(Path(__file__).resolve().parents[3] / "alembic.ini"))


@lru_cache(maxsize=1)
def migration_scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(migration_config())


def schema_name(connection: Connection) -> str:
    schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
    if schema is None:
        raise RuntimeError("No application schema is selected by the search_path")
    return schema


def database_version(connection: Connection, scripts: ScriptDirectory) -> SchemaStatus:
    target = scripts.get_current_head()
    schema = schema_name(connection)
    inspector = inspect(connection)
    context = MigrationContext.configure(connection, opts={"version_table_schema": schema})
    revisions = context.get_current_heads()
    if not revisions:
        if inspector.has_table("alembic_version", schema=schema):
            return SchemaStatus("incompatible", "unrecorded-alembic", target)
        legacy = BILLING_TABLES & set(inspector.get_table_names(schema))
        if len(legacy) == 1:
            missing = (BILLING_TABLES - legacy).pop()
            return SchemaStatus("incompatible", f"partial-m01-ledger (missing {missing})", target)
        return SchemaStatus("upgrade_required", "m01-ledger" if legacy else "uninitialized", target)

    current = ", ".join(sorted(revisions))
    supported = {revision.revision for revision in scripts.iterate_revisions(target, "base")}
    if revisions == (target,):
        required_tables = BILLING_TABLES
        if IDENTITY_REVISION in supported:
            required_tables = required_tables | IDENTITY_TABLES
        if RESOURCES_REVISION in supported:
            required_tables = required_tables | RESOURCES_TABLES
        if ASSETS_REVISION in supported:
            required_tables = required_tables | ASSETS_TABLES
        if DELIVERY_REVISION in supported:
            required_tables = required_tables | DELIVERY_TABLES
        if PREVIEW_REVISION in supported:
            required_tables = required_tables | PREVIEW_TABLES
        if QUALITY_RULE_REVISION in supported:
            required_tables = required_tables | QUALITY_RULE_TABLES
        if DATA_BATCH_REVISION in supported:
            required_tables = required_tables | DATA_BATCH_TABLES
        if KNOWLEDGE_REVISION in supported:
            required_tables = required_tables | KNOWLEDGE_TABLES
        if KNOWLEDGE_INDEX_REVISION in supported:
            required_tables = required_tables | KNOWLEDGE_INDEX_TABLES
        if SOURCE_REVISION in supported:
            required_tables = required_tables | SOURCE_TABLES
        if QA_REVISION in supported:
            required_tables = required_tables | QA_TABLES
        if INTAKE_REVISION in supported:
            required_tables = required_tables | INTAKE_TABLES
        if PROGRESS_REVISION in supported:
            required_tables = required_tables | PROGRESS_TABLES
        if EXECUTION_REVISION in supported:
            required_tables = required_tables | EXECUTION_TABLES
        if BUDGET_REVISION in supported:
            required_tables = required_tables | BUDGET_TABLES
        if GOVERNANCE_REVISION in supported:
            required_tables = required_tables | GOVERNANCE_TABLES
        if REVIEW_WORKFLOW_REVISION in supported:
            required_tables = required_tables | REVIEW_WORKFLOW_TABLES
        if CALENDAR_REVISION in supported:
            required_tables = required_tables | CALENDAR_TABLES
        if IMPACT_REVISION in supported:
            required_tables = required_tables | IMPACT_TABLES
        if REPORT_PDF_CACHE_REVISION in supported:
            required_tables = required_tables | REPORT_PDF_CACHE_TABLES
        if RETENTION_REVISION in supported:
            required_tables = required_tables | RETENTION_TABLES
        if EVALUATION_RETENTION_REVISION in supported:
            required_tables = required_tables | EVALUATION_RETENTION_TABLES
        if EVALUATION_FOUNDATION_REVISION in supported:
            required_tables = required_tables | EVALUATION_FOUNDATION_TABLES
        if EVALUATION_BENCHMARK_REVISION in supported:
            required_tables = required_tables | EVALUATION_BENCHMARK_TABLES
        if "0028_evaluation_queue" in supported:
            required_tables = required_tables | {"evaluation_plan"}
        if "0031_evaluation_gates" in supported:
            required_tables = required_tables | {"evaluation_gate"}
        if "0030_evaluation_share" in supported:
            required_tables = required_tables | {"evaluation_share"}
        if "0029_evaluation_cost" in supported:
            required_tables = required_tables | {"evaluation_cost_preview"}
        if not required_tables.issubset(inspector.get_table_names(schema)):
            return SchemaStatus("missing_tables", current, target)
        has_vector = connection.exec_driver_sql(
            "SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'vector')"
        ).scalar_one()
        return SchemaStatus("ready" if has_vector else "missing_vector", current, target)
    state = "upgrade_required" if set(revisions) <= supported else "incompatible"
    return SchemaStatus(state, current, target)


def schema_status() -> SchemaStatus:
    scripts = migration_scripts()
    target = scripts.get_current_head()
    try:
        with get_engine().begin() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            if (
                connection.exec_driver_sql(
                    "SELECT to_regclass('cxo_deployment.retired')"
                ).scalar_one()
                is not None
            ):
                return SchemaStatus("retired", None, target)
            connection.exec_driver_sql("SET LOCAL statement_timeout TO '2s'")
            available = connection.exec_driver_sql(
                "SELECT pg_try_advisory_xact_lock_shared(%s, %s)", (LOCK_KEY, LOCK_MIGRATION)
            ).scalar_one()
            if not available:
                return SchemaStatus("migration_in_progress", None, target)
            return database_version(connection, scripts)
    except (KeyError, psycopg.Error, SQLAlchemyError, RuntimeError):
        return SchemaStatus("unavailable", None, target)
