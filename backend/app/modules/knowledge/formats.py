import csv
import re
from io import BytesIO, TextIOWrapper
from pathlib import PurePosixPath
from threading import Lock
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse
from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter, range_boundaries
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet._reader import WorkSheetParser
from PIL import Image
from pypdfium2 import PdfDocument, PdfiumError

MIB = 1024**2
ATTACHMENT_BYTES = 20 * MIB
ATTACHMENT_PAGES = 100
KNOWLEDGE_FILES = 50
KNOWLEDGE_BYTES = 50 * MIB
KNOWLEDGE_TOTAL = 500 * MIB
KNOWLEDGE_PAGES = 300
MAX_CHARACTERS = 300_000
MAX_ROWS = 50_000
MAX_COLUMNS = 200
MAX_SHEETS = 20
MAX_PIXELS = 40_000_000
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
VISUAL_TYPES = {".pdf": "application/pdf", **IMAGE_TYPES}
PDF_LOCK = Lock()  # PDFium does not support concurrent access within a process.
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
WORD_WHITESPACE = {WORD + "tab": "\t", WORD + "br": "\n", WORD + "cr": "\n"}
csv.field_size_limit(KNOWLEDGE_BYTES)


class ParseRejected(ValueError):
    """Invalid input or a confirmed limit violation."""


def _pdf_pages(stream, ceiling):
    with PDF_LOCK:
        with PdfDocument(stream) as pdf:
            if not 1 <= len(pdf) <= ceiling:
                raise ParseRejected(f"PDF 必须包含 1 至 {ceiling} 页，请拆分后重新上传")


def _image(stream, suffix):
    stream.seek(0, 2)
    if stream.tell() > ATTACHMENT_BYTES:
        raise ParseRejected("PNG／JPG 单张不得超过 20 MiB，请压缩后重新上传")
    stream.seek(0)
    with Image.open(stream, formats=["PNG" if suffix == ".png" else "JPEG"]) as image:
        if image.width * image.height > MAX_PIXELS:
            raise ParseRejected("PNG／JPG 单张不得超过 4,000 万像素，请缩小后重新上传")
        image.verify()


def _checked_text(text):
    if len(text) > MAX_CHARACTERS:
        raise ParseRejected("解析后正文超过 300,000 字符，请拆分后重新上传")
    if "\x00" in text:
        raise ParseRejected("正文包含无效字符，请重新导出后上传")
    return text


def _text(stream, extract):
    reader = TextIOWrapper(stream, encoding="utf-8-sig")
    try:
        text = _checked_text(reader.read(MAX_CHARACTERS + 1))
    finally:
        reader.detach()
    return [dict(kind="text", text=text)] if extract else []


def _word_text(element):
    return "".join(
        (node.text or "") if node.tag == WORD + "t" else WORD_WHITESPACE[node.tag]
        for node in element.iter()
        if node.tag == WORD + "t" or node.tag in WORD_WHITESPACE
    )


def _word_heading(element):
    outline = element.find(f"{WORD}pPr/{WORD}outlineLvl")
    if outline is not None and (value := outline.get(WORD + "val", "")) in tuple("012345678"):
        return int(value) + 1
    style = element.find(f"{WORD}pPr/{WORD}pStyle")
    if style is None:
        return None
    name = style.get(WORD + "val", "").casefold()
    if name == "title":
        return 1
    match = re.fullmatch(r"heading\s*([1-9])", name)
    return int(match[1]) if match else None


def _word_table(element, number):
    rows = [
        [_word_text(cell) for cell in row.findall(WORD + "tc")]
        for row in element.findall(WORD + "tr")
    ]
    issues = []
    if any(tbl is not element for tbl in element.iter(WORD + "tbl")):
        issues.append("nested_table")
    cells = list(element.iter(WORD + "tc"))
    merged = sum(
        cell.find(f"{WORD}tcPr/{WORD}gridSpan") is not None
        or cell.find(f"{WORD}tcPr/{WORD}vMerge") is not None
        for cell in cells
    )
    if cells and merged * 5 > len(cells):
        issues.append("merged_cells")
    return dict(kind="table", rows=rows, issues=issues, location=f"第 {number} 张表格")


def _word(stream, extract):
    regions = []
    characters = 0
    paragraphs = 0
    tables = table_depth = 0
    stack = []
    with ZipFile(stream) as archive, archive.open("word/document.xml") as source:
        for event, element in iterparse(source, events=("start", "end")):
            if event == "start":
                if not stack and element.tag != WORD + "document":
                    raise ParseRejected("无法读取 DOCX 正文，请重新导出后上传")
                stack.append(element)
                table_depth += element.tag == WORD + "tbl"
                continue
            stack.pop()
            if element.tag == WORD + "t":
                characters += len(element.text or "")
            elif element.tag in WORD_WHITESPACE:
                characters += 1
            elif element.tag == WORD + "p":
                characters += bool(paragraphs)
                paragraphs += 1
                if not table_depth:
                    if extract:
                        regions.append(
                            dict(
                                kind="text",
                                text=_word_text(element),
                                location=f"第 {paragraphs} 段",
                                heading_level=_word_heading(element),
                            )
                        )
                    stack[-1].remove(element)
            elif element.tag == WORD + "tbl":
                table_depth -= 1
                if not table_depth:
                    tables += 1
                    if extract:
                        regions.append(_word_table(element, tables))
                    stack[-1].remove(element)
            if characters > MAX_CHARACTERS:
                raise ParseRejected("解析后正文超过 300,000 字符，请拆分后重新上传")
    return regions


def _check_grid(row, column):
    if row > MAX_ROWS or column > MAX_COLUMNS:
        raise ParseRejected("单张表格不得超过 50,000 行或 200 列，请拆分后重新上传")


def _csv(stream, extract):
    rows = []
    reader = TextIOWrapper(stream, encoding="utf-8-sig", newline="")
    try:
        for number, row in enumerate(csv.reader(reader, strict=True), 1):
            _check_grid(number, len(row))
            if any("\x00" in cell for cell in row):
                raise ParseRejected("表格包含无效字符，请重新导出后上传")
            if extract:
                rows.append(row)
    finally:
        reader.detach()
    return [dict(kind="table", rows=rows, location="CSV")] if rows else []


def _xlsx(stream, extract):
    regions = []
    workbook = load_workbook(stream, read_only=True, keep_links=False)
    try:
        if len(workbook.sheetnames) > MAX_SHEETS:
            raise ParseRejected("XLSX 不得超过 20 个工作表，请拆分后重新上传")
        for sheet in workbook.worksheets:
            rows, issues = _sheet_rows(sheet, workbook, extract)
            if rows:
                regions.append(dict(kind="table", rows=rows, location=sheet.title, issues=issues))
    finally:
        workbook.close()
    return regions


def _sheet_rows(sheet, workbook, extract):
    rows = []
    row_tag = SHEET + "row"
    row = column = row_count = cell_count = merged = 0
    in_row = False
    stack = []
    # Read actual coordinates and keep only populated cells rather than filling a dense grid.
    with sheet._get_source() as source:
        parser = WorkSheetParser(
            source,
            sheet._shared_strings,
            epoch=workbook.epoch,
            date_formats=workbook._date_formats,
            timedelta_formats=workbook._timedelta_formats,
        )
        for event, element in iterparse(source, events=("start", "end")):
            if event == "start":
                stack.append(element)
                if element.tag == row_tag:
                    in_row = True
                    row = int(element.get("r", row + 1))
                    row_count += 1
                    column = cells_in_row = 0
                    _check_grid(max(row, row_count), column)
                elif in_row and element.tag == SHEET + "c":
                    coordinate = element.get("r")
                    cell_row, column = (
                        coordinate_to_tuple(coordinate) if coordinate else (row, column + 1)
                    )
                    cells_in_row += 1
                    _check_grid(cell_row, max(column, cells_in_row))
                    cell_count += 1
                elif element.tag == SHEET + "mergeCell":
                    _, _, last_column, last_row = range_boundaries(element.attrib["ref"])
                    _check_grid(last_row, last_column)
                    merged += 1
                continue

            if element.tag == row_tag:
                if extract:
                    _, cells = parser.parse_row(element)
                    values = [
                        f"{get_column_letter(cell['column'])}{cell['row']} {cell['value']}"
                        for cell in cells
                        if cell["value"] is not None and cell["value"] != ""
                    ]
                    if values:
                        rows.append(values)
                in_row = False
            stack.pop()
            if stack and not in_row:
                stack[-1].remove(element)
    return rows, ["merged_cells"] if cell_count and merged * 5 > cell_count else []


def inspect_file(filename, stream, *, knowledge, extract=False, preflight=False):
    suffix = PurePosixPath(filename).suffix.lower()
    stream.seek(0)
    try:
        if suffix == ".pdf":
            _pdf_pages(stream, KNOWLEDGE_PAGES if knowledge else ATTACHMENT_PAGES)
        elif suffix in IMAGE_TYPES:
            _image(stream, suffix)
        elif not preflight:
            reader = {".docx": _word, ".xlsx": _xlsx, ".csv": _csv, ".md": _text, ".txt": _text}
            return reader[suffix](stream, extract)
        return []
    except ParseRejected:
        raise
    except Image.DecompressionBombError:
        raise ParseRejected("PNG／JPG 单张不得超过 4,000 万像素，请缩小后重新上传") from None
    except (
        BadZipFile,
        DefusedXmlException,
        InvalidFileException,
        KeyError,
        OSError,
        ParseError,
        PdfiumError,
        TypeError,
        ValueError,
        csv.Error,
    ) as error:
        raise ParseRejected("无法解析该文件，请核对实际格式或重新导出后上传") from error
    finally:
        stream.seek(0)


def inspect_payload(filename, payload):
    return inspect_file(filename, BytesIO(payload), knowledge=True, extract=True)
