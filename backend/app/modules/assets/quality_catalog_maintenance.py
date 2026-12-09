"""Register independently published field lifecycle evidence for an asset version."""

import argparse
from pathlib import Path

from psycopg import Error as DatabaseError
from sqlalchemy.exc import SQLAlchemyError

from app.database import session_scope
from app.modules.assets.quality_admin_models import FieldCatalog
from app.modules.assets.quality_rule_validation import register_field_catalog
from app.modules.operations.maintenance import MaintenanceError, require_writer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    try:
        record = FieldCatalog.model_validate_json(args.catalog.read_bytes())
        with require_writer("local:field-catalog"), session_scope() as session:
            register_field_catalog(session, record)
    except DatabaseError:
        parser.exit(1, "Field catalog: database connection failed\n")
    except (ValueError, OSError, SQLAlchemyError, MaintenanceError) as exc:
        parser.exit(1, f"Field catalog: {exc}\n")
    print(record.asset, record.version, record.project_code)


if __name__ == "__main__":
    main()
