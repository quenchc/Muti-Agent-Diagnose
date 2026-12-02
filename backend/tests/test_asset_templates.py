import csv
from datetime import date

import pytest
from openpyxl import Workbook

MILESTONE = (
    "project_id",
    "source_system",
    "source_project_no",
    "milestone_no",
    "status",
    "first_commitment_date",
    "effective_due_date",
    "actual_completion_date",
    "cancellation_effective_date",
    "owner_ref",
)


def write_csv(path, columns, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(columns)
        writer.writerows(rows)
    return path


def milestone(number, status="进行中", project="rd1", system="RD", source="RD-0001"):
    return (
        project,
        system,
        source,
        number,
        status,
        "2026-11-20",
        "2026-11-20",
        "2026-11-19" if status == "已完成" else None,
        "2026-11-18" if status == "已取消" else None,
        "owner-123",
    )


def test_csv_and_xlsx_share_schema_and_preserve_source_line(tmp_path):
    from app.modules.assets.templates import read_template

    csv_path = write_csv(tmp_path / "milestone.csv", MILESTONE, [[], milestone("0001", "已完成")])
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "milestone"
    sheet.append(MILESTONE)
    sheet.append([])
    row = milestone("0001", "已完成")
    sheet.append((*row[:5], date(2026, 11, 20), *row[6:]))
    workbook.create_sheet("说明")
    xlsx_path = tmp_path / "assets.xlsx"
    workbook.save(xlsx_path)
    csv_rows = read_template("milestone", csv_path)
    xlsx_rows = read_template("milestone", xlsx_path)
    assert [row.source_line for row in csv_rows] == [3]
    assert [row.source_line for row in xlsx_rows] == [3]
    assert csv_rows[0].data == xlsx_rows[0].data == dict(zip(MILESTONE, row, strict=True))


def test_template_rejects_extra_column_invalid_date_and_duplicate_identity(tmp_path):
    from app.modules.assets.templates import TemplateError, read_template

    path = tmp_path / "milestone.csv"
    write_csv(path, (*MILESTONE, "surprise"), [])
    with pytest.raises(TemplateError, match="表头"):
        read_template("milestone", path)
    record = list(milestone("M001"))
    record[5] = "2026-02-31"
    write_csv(path, MILESTONE, [record])
    with pytest.raises(TemplateError, match="第 2 行.*first_commitment_date"):
        read_template("milestone", path)
    write_csv(path, MILESTONE, [milestone("M001"), milestone("M001")])
    with pytest.raises(TemplateError, match="第 3 行.*重复"):
        read_template("milestone", path)


def test_xlsx_formula_cannot_replace_a_literal_value(tmp_path):
    from app.modules.assets.templates import TemplateError, read_template

    workbook = Workbook()
    workbook.active.append(MILESTONE)
    workbook.active.append(milestone("=1+1"))
    path = tmp_path / "formula.xlsx"
    workbook.save(path)
    with pytest.raises(TemplateError, match="第 2 行.*公式"):
        read_template("milestone", path)


def test_xlsx_checks_real_rows_even_when_sheet_dimension_is_understated(tmp_path):
    from zipfile import ZipFile

    from app.modules.assets.templates import read_template

    base = tmp_path / "real.xlsx"
    workbook = Workbook()
    workbook.active.append(MILESTONE)
    workbook.active.append(milestone("M001"))
    workbook.save(base)
    wrong = tmp_path / "wrong.xlsx"
    with ZipFile(base) as source, ZipFile(wrong, "w") as target:
        for name in source.namelist():
            payload = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                payload = payload.replace(b'dimension ref="A1:J2"', b'dimension ref="A1:A1"')
            target.writestr(name, payload)
    assert read_template("milestone", wrong)[0].data["milestone_no"] == "M001"


def test_limits_include_headers_and_other_worksheets(monkeypatch, tmp_path):
    from app.modules.assets import templates

    monkeypatch.setattr(templates, "MAX_ROWS", 3)
    csv_path = write_csv(
        tmp_path / "records.csv", MILESTONE, [milestone(f"M{i}") for i in range(3)]
    )
    with pytest.raises(templates.TemplateError, match="超过"):
        templates.read_template("milestone", csv_path)
    book = Workbook()
    book.active.title = "milestone"
    book.active.append(MILESTONE)
    book.active.append(milestone("M1"))
    notes = book.create_sheet("说明")
    for number in range(4):
        notes.append([f"line {number}"])
    xlsx_path = tmp_path / "notes.xlsx"
    book.save(xlsx_path)
    with pytest.raises(templates.TemplateError, match="说明.*第 4 行"):
        templates.read_template("milestone", xlsx_path)
