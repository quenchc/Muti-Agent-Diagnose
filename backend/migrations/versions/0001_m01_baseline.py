"""Adopt the M01 billing tables or install them on a fresh database."""

from pathlib import Path
from uuid import uuid4

from alembic import op
from sqlalchemy import Connection, inspect, text

revision = "0001_m01_baseline"
down_revision = None
branch_labels = None
depends_on = None

TABLES = ("model_price", "model_call_ledger")


def _create_tables(connection: Connection) -> None:
    ddl = Path(__file__).with_name("0001_m01_ledger.sql").read_text(encoding="utf-8")
    for statement in ddl.split(";"):
        if statement.strip():
            connection.execute(text(statement))


def _table_definitions(connection: Connection, schema: str) -> dict:
    inspector = inspect(connection)
    definitions = {}
    for table in TABLES:
        columns = inspector.get_columns(table, schema=schema)
        for column in columns:
            column["type"] = str(column["type"])
        foreign_keys = inspector.get_foreign_keys(
            table, schema=schema, postgresql_ignore_search_path=True
        )
        for key in foreign_keys:
            if key["referred_schema"] == schema:
                key["referred_schema"] = None
        definitions[table] = {
            "columns": columns,
            "primary key": inspector.get_pk_constraint(table, schema=schema),
            "foreign keys": sorted(foreign_keys, key=lambda key: key["name"]),
            "unique constraints": sorted(
                inspector.get_unique_constraints(table, schema=schema),
                key=lambda key: key["name"],
            ),
            "check constraints": sorted(
                inspector.get_check_constraints(table, schema=schema),
                key=lambda check: check["name"],
            ),
            "indexes": sorted(
                inspector.get_indexes(table, schema=schema), key=lambda index: index["name"]
            ),
        }
    return definitions


def _verify_legacy(connection: Connection, schema: str) -> None:
    quote = connection.dialect.identifier_preparer.quote_schema
    tables = ", ".join(f"{quote(schema)}.{table}" for table in TABLES)
    connection.exec_driver_sql(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
    unvalidated = (
        connection.exec_driver_sql(
            """
        SELECT c.conname
        FROM pg_constraint AS c
        JOIN pg_class AS t ON t.oid = c.conrelid
        JOIN pg_namespace AS n ON n.oid = t.relnamespace
        WHERE n.nspname = %s AND t.relname IN (%s, %s) AND NOT c.convalidated
        ORDER BY c.conname
        """,
            (schema, *TABLES),
        )
        .scalars()
        .all()
    )
    if unvalidated:
        raise RuntimeError(f"M01 schema contains unvalidated constraints: {', '.join(unvalidated)}")
    deployed = _table_definitions(connection, schema)
    expected_schema = f"cxo_baseline_{uuid4().hex}"
    savepoint = connection.begin_nested()
    try:
        connection.exec_driver_sql(f"CREATE SCHEMA {quote(expected_schema)}")
        connection.exec_driver_sql(f"SET LOCAL search_path TO {quote(expected_schema)}")
        _create_tables(connection)
        expected = _table_definitions(connection, expected_schema)
    finally:
        savepoint.rollback()
    for table, definitions in expected.items():
        for category, definition in definitions.items():
            if deployed[table][category] != definition:
                raise RuntimeError(f"M01 schema differs from baseline: {table} {category}")


def upgrade() -> None:
    connection = op.get_bind()
    schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
    existing = set(inspect(connection).get_table_names(schema)).intersection(TABLES)
    if existing == set(TABLES):
        _verify_legacy(connection, schema)
    elif existing:
        raise RuntimeError("Incomplete M01 ledger schema")
    else:
        _create_tables(connection)
    connection.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")


def downgrade() -> None:
    raise RuntimeError("The M01 baseline contains durable billing history; restore a backup")
