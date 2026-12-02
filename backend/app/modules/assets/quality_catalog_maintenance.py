"""Register independently published field lifecycle evidence for an asset version."""

import argparse
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from app.database import session_scope
from app.modules.assets.quality_admin_models import FieldCatalog
from app.modules.assets.quality_rule_validation import register_field_catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    try:
        record = FieldCatalog.model_validate_json(args.catalog.read_bytes())
        with session_scope() as session:
            register_field_catalog(session, record)
    except (ValueError, OSError, SQLAlchemyError) as exc:
        parser.exit(1, f"Field catalog: {exc}\n")
    print(record.asset, record.version, record.project_code)


if __name__ == "__main__":
    main()
