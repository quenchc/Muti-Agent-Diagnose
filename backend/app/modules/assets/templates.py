import csv
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from openpyxl import DEFUSEDXML, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import ValidationError

from app.modules.assets.delivery_models import DeliveryEvent
from app.modules.assets.template_schema import (
    PROJECT_TYPES,
    SOURCE_STATE_EXTRAS,
    TEMPLATES,
    AssetCode,
    Template,
)
from app.modules.identity.security import normalize_slug

MAX_BYTES = 20 * 1024 * 1024
MAX_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_ROWS = 50_000
MAX_COLUMNS = 200
MAX_SHEETS = 20
MAX_TEXT = 1000

Cell = str | int | None


class TemplateError(ValueError):
    pass


@dataclass(frozen=True)
class TemplateRow:
    source_line: int
    data: dict[str, Cell]


def row_key(template: Template, row: TemplateRow) -> tuple[Cell, ...]:
    return tuple(
        template_project_code(row.data[name]) if name == "project_id" else row.data[name]
        for name in template.key
    )


def template_project_code(value: Cell) -> str | None:
    return normalize_slug(value) if isinstance(value, str) else None


def row_error(asset: str, line: int, message: str) -> TemplateError:
    return TemplateError(f"{asset} 第 {line} 行：{message}")


def _csv_rows(path: Path) -> Iterator[tuple[int, tuple]]:
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, strict=True)
        line = 1
        for number, values in enumerate(reader, start=1):
            if number > MAX_ROWS:
                raise TemplateError("CSV 超过 50,000 行")
            yield line, tuple(values)
            line = reader.line_num + 1


def _xlsx_rows(path: Path, asset: AssetCode) -> Iterator[tuple[int, tuple]]:
    if not DEFUSEDXML:
        raise TemplateError("XLSX 解析需要启用 defusedxml")
    with path.open("rb") as file:
        with ZipFile(file) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_EXPANDED_BYTES:
                raise TemplateError("XLSX 解压后超过 100 MiB")
        file.seek(0)
        workbook = load_workbook(file, read_only=True, data_only=False, keep_links=False)
        try:
            sheets = workbook.worksheets
            if len(workbook.sheetnames) > MAX_SHEETS:
                raise TemplateError("XLSX 超过 20 个工作表")
            if asset in {sheet.title for sheet in sheets}:
                sheet = workbook[asset]
            elif len(sheets) == 1:
                sheet = sheets[0]
            else:
                raise TemplateError(f"多工作表 XLSX 缺少名为 {asset} 的数据表")
            for other in sheets:
                if other is not sheet:
                    for _ in _worksheet_rows(other):
                        pass
            for line, cells in _worksheet_rows(sheet):
                if any(cell.data_type in {"f", "e"} for cell in cells):
                    raise row_error(asset, line, "请用原始值替换公式或错误单元格")
                yield line, tuple(cell.value for cell in cells)
        finally:
            workbook.close()


def _worksheet_rows(sheet):
    sheet.reset_dimensions()
    for line, cells in enumerate(sheet.rows, start=1):
        if line > MAX_ROWS or len(cells) > MAX_COLUMNS:
            raise row_error(sheet.title, line, "超出工作表的行或列上限")
        yield line, cells


def _blank(value) -> bool:
    return value is None or isinstance(value, str) and not value.strip()


def _value(field: str, raw, optional: tuple[str, ...]) -> Cell:
    if _blank(raw):
        if field in optional:
            return None
        raise ValueError("为必填列")
    if field.endswith("_date") or field == "approved_on":
        if isinstance(raw, datetime):
            if raw.time() != time.min:
                raise ValueError("只接受日期")
            raw = raw.date()
        if isinstance(raw, date):
            return raw.isoformat()
        if isinstance(raw, str):
            return date.fromisoformat(raw.strip()).isoformat()
        raise ValueError("请填写日期")
    if field in {"size", "sequence_no"}:
        if isinstance(raw, str) and raw.isascii() and raw.strip().isdigit():
            raw = int(raw.strip())
        if type(raw) is not int or not 0 < raw <= 2_147_483_647:
            raise ValueError("须为正整数")
        return raw
    if not isinstance(raw, str) or "\x00" in raw or len(raw) > MAX_TEXT:
        raise ValueError("请填写不超过 1,000 字符的文本")
    return raw.strip()


def _validate_values(asset: AssetCode, line: int, row: dict[str, Cell]) -> None:
    template = TEMPLATES[asset]
    allowed = {
        "source_system": ("RD", "PROD"),
        "project_type": PROJECT_TYPES,
        "region": ("CN", "overseas"),
    }
    if template.state_field:
        extra = SOURCE_STATE_EXTRAS.get((asset, row.get("source_system")), {})
        allowed[template.state_field] = (*template.states, *extra)
    for field, choices in allowed.items():
        if row.get(field) is not None and row[field] not in choices:
            raise row_error(asset, line, f"{field} 不在模板值域内")
    if asset == "source_project_mapping":
        linked = row["verification_status"] == "verified"
        if linked and not all(
            row[field] for field in ("project_id", "project_type", "verification_ref")
        ):
            raise row_error(asset, line, "已核实映射须保留项目、类型和核实依据")
        if not linked and (row["project_id"] or row["project_type"]):
            raise row_error(asset, line, "待核实或冲突映射须保留未关联状态")
    if asset == "delivery_history":
        try:
            DeliveryEvent.model_validate(
                {k: v for k, v in row.items() if k not in {"project_id", "milestone_no"}}
            )
        except ValidationError as exc:
            raise row_error(asset, line, "交付历史的批准、改期或取消字段无效") from exc


def _parse(asset: AssetCode, source: Iterator[tuple[int, tuple]]) -> list[TemplateRow]:
    template = TEMPLATES[asset]
    _, raw_header = next(source, (1, ()))
    header = tuple(value.strip() if isinstance(value, str) else value for value in raw_header)
    if len(header) != len(template.fields) or set(header) != set(template.fields):
        raise row_error(asset, 1, "表头必须与模板字段一致，字段不得重复")
    rows, seen = [], set()
    for line, raw in source:
        if len(raw) > MAX_COLUMNS:
            raise row_error(asset, line, "超出单表列上限")
        if len(raw) > len(header) and any(not _blank(value) for value in raw[len(header) :]):
            raise row_error(asset, line, "出现模板外的列")
        if all(_blank(value) for value in raw):
            continue
        data = {}
        for index, field in enumerate(header):
            try:
                data[field] = _value(
                    field, raw[index] if index < len(raw) else None, template.optional
                )
            except ValueError as exc:
                raise row_error(asset, line, f"{field} 值无效") from exc
        _validate_values(asset, line, data)
        row = TemplateRow(line, data)
        key = row_key(template, row)
        if key in seen:
            raise row_error(asset, line, "业务键重复")
        seen.add(key)
        rows.append(row)
    return rows


def read_template(asset: AssetCode, path: Path) -> list[TemplateRow]:
    try:
        if path.stat().st_size > MAX_BYTES:
            raise TemplateError("模板文件超过 20 MiB")
        suffix = path.suffix.lower()
        if suffix not in {".csv", ".xlsx"}:
            raise TemplateError("模板须为 CSV 或 XLSX")
        with closing(_csv_rows(path) if suffix == ".csv" else _xlsx_rows(path, asset)) as source:
            return _parse(asset, source)
    except TemplateError:
        raise
    except (
        OSError,
        ValueError,
        KeyError,
        OverflowError,
        csv.Error,
        BadZipFile,
        InvalidFileException,
        DefusedXmlException,
        ParseError,
    ) as exc:
        raise TemplateError(f"{asset} 无法读取模板 {path.name}，请核对文件与格式") from exc
