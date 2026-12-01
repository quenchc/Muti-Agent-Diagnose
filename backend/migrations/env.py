from alembic import context

from app.database import Base
from app.modules.operations.schema import schema_name

connection = context.config.attributes.get("connection")
if connection is None:
    raise RuntimeError("Apply revisions with python -m app.modules.operations.db upgrade")

context.configure(
    connection=connection,
    target_metadata=Base.metadata,
    version_table_schema=schema_name(connection),
    transactional_ddl=True,
)

with context.begin_transaction():
    context.run_migrations()
