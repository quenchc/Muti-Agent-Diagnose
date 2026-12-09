"""Register an approved delivery statistic batch from a host maintenance session."""

import argparse
from pathlib import Path

from psycopg import Error as DatabaseError
from sqlalchemy.exc import SQLAlchemyError

from app.database import session_scope
from app.modules.assets.delivery_models import DeliveryPublication
from app.modules.assets.delivery_store import publish_delivery_batch
from app.modules.operations.maintenance import MaintenanceError, require_writer


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("publication", type=Path, help="delivery snapshot and coverage JSON")
    args = parser.parse_args()
    try:
        publication = DeliveryPublication.model_validate_json(args.publication.read_bytes())
        with require_writer("local:delivery-batch"), session_scope() as session:
            created = publish_delivery_batch(session, publication)
    except DatabaseError:
        parser.exit(1, "Delivery batch: database connection failed\n")
    except (OSError, ValueError, SQLAlchemyError, MaintenanceError) as exc:
        parser.exit(1, f"Delivery batch: {exc}\n")
    print(f"{publication.batch_id}: {'registered' if created else 'already registered'}")


if __name__ == "__main__":
    main()
