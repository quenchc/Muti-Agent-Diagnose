"""Create templates, import immutable asset versions and configure fixed previews."""

import argparse
import csv
from pathlib import Path

from openpyxl import Workbook
from psycopg import Error as DatabaseError
from sqlalchemy.exc import SQLAlchemyError

from app.database import session_scope
from app.modules.assets.preview import PreviewConfig, save_preview_config
from app.modules.assets.template_schema import TEMPLATES, AssetCode
from app.modules.assets.template_store import ImportManifest, import_templates
from app.modules.operations.maintenance import MaintenanceError, require_writer


def write_template(asset: AssetCode, path: Path) -> None:
    fields = TEMPLATES[asset].fields
    match path.suffix.lower():
        case ".csv":
            with path.open("x", encoding="utf-8-sig", newline="") as file:
                csv.writer(file).writerow(fields)
        case ".xlsx":
            workbook = Workbook()
            workbook.active.title = asset
            workbook.active.append(fields)
            with path.open("xb") as file:
                workbook.save(file)
        case _:
            raise ValueError("模板输出须使用 .csv 或 .xlsx 后缀")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    template = actions.add_parser("template")
    template.add_argument("asset", choices=TEMPLATES)
    template.add_argument("path", type=Path)
    importer = actions.add_parser("import")
    importer.add_argument("manifest", type=Path)
    preview = actions.add_parser("configure")
    preview.add_argument("asset", choices=TEMPLATES)
    preview.add_argument("configuration", type=Path)
    args = parser.parse_args()
    try:
        match args.command:
            case "template":
                write_template(args.asset, args.path)
                print(args.path)
            case "import":
                manifest = ImportManifest.model_validate_json(args.manifest.read_bytes())
                with require_writer("local:asset-import"), session_scope() as session:
                    counts = import_templates(session, manifest, args.manifest.resolve().parent)
                print(manifest.version, counts)
            case "configure":
                config = PreviewConfig.model_validate_json(args.configuration.read_bytes())
                with require_writer("local:preview-config"), session_scope() as session:
                    save_preview_config(session, args.asset, config)
                print(f"{args.asset} preview configured")
    except DatabaseError:
        parser.exit(1, "Asset templates: database connection failed\n")
    except (OSError, ValueError, SQLAlchemyError, MaintenanceError) as exc:
        parser.exit(1, f"Asset templates: {exc}\n")


if __name__ == "__main__":
    main()
