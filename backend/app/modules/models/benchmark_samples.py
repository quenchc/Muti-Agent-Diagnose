from html import escape
from os import environ
from pathlib import Path
from subprocess import run

REPORT_CSS = """
@page {
  size: A4;
  margin: 22mm 16mm 20mm;
  font-family: 'Noto Sans CJK SC', 'Microsoft YaHei', sans-serif;
  @top-left { content: 'CXO 企业 AI 诊断智能体'; color: #315064; font-size: 9pt; }
  @top-right { content: 'M01-B3 · 组件验证'; color: #315064; font-size: 9pt; }
  @bottom-left { content: '模拟资料 · 组件验证样张'; color: #315064; font-size: 9pt; }
  @bottom-right {
    content: '第 ' counter(page) ' / ' counter(pages) ' 页'; color: #315064; font-size: 9pt;
  }
}
body {
  font-family: 'Noto Sans CJK SC', 'Microsoft YaHei', sans-serif;
  font-size: 10pt;
  color: #183042;
}
h1 { margin: 0 0 4mm; font-size: 23pt; line-height: 1.25; }
p { margin: 0 0 6mm; line-height: 1.55; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; }
thead { display: table-header-group; }
tr { break-inside: avoid; }
th, td { text-align: left; border-bottom: 0.3mm solid #d9e2e9; padding: 2.5mm 3mm; }
th { color: white; background: #315064; }
tbody tr:nth-child(even) { background: #f1f5f8; }
"""


def _table(headers, rows):
    columns = "".join(f"<th>{escape(text)}</th>" for text in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(text)}</td>" for text in row) + "</tr>" for row in rows
    )
    return f"<table><thead><tr>{columns}</tr></thead><tbody>{body}</tbody></table>"


def _render(path: Path, title: str, body: str, css=REPORT_CSS):
    if font := environ.get("CXO_BENCH_FONT"):
        css = (
            "@font-face { font-family: 'Noto Sans CJK SC'; font-weight: 400; "
            f"src: url('{Path(font).resolve().as_uri()}'); }}\n{css}"
        )
    if bold := environ.get("CXO_BENCH_BOLD_FONT"):
        css = (
            "@font-face { font-family: 'Noto Sans CJK SC'; font-weight: 700; "
            f"src: url('{Path(bold).resolve().as_uri()}'); }}\n{css}"
        )
    html = (
        f'<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        f"<title>{escape(title)}</title><style>{css}</style><body>{body}</body></html>"
    )
    if executable := environ.get("CXO_WEASYPRINT_EXE"):
        run([executable, "-", str(path)], input=html.encode("utf-8"), check=True)
    else:
        from weasyprint import HTML

        HTML(string=html).write_pdf(path)


def render_report(path: Path):
    title = "跨项目进度看板验证样张"
    sources = ("研发里程碑台账", "生产计划记录", "质量审核记录")
    states = ("已核实", "待核对", "已核实")
    rows = [
        (
            f"E-{index:03}",
            f"P-{(index - 1) // 3 + 1:02}",
            sources[(index - 1) % 3],
            f"v{(index - 1) % 3 + 1}.0",
            states[(index - 1) % 3],
        )
        for index in range(1, 85)
    ]
    _render(
        path,
        title,
        f"<h1>{title}</h1><p>证据清单 · 版本 v0.1<br>"
        "用于检查中文字体嵌入、长表格分页、重复列头、页眉和页码。</p>"
        + _table(("证据编号", "项目编号", "资料名称", "资料版本", "核对状态"), rows),
    )


def render_native(path: Path):
    title = "跨项目进度看板"
    rows = [("A01", "已完成", "Chen"), ("A02", "待审核", "Wang"), ("A03", "执行中", "Lin")]
    css = """
    @page { size: A4; margin: 20mm; }
    body { font-family: 'Noto Sans CJK SC', 'Microsoft YaHei', sans-serif; font-size: 14pt; }
    table { width: 100%; border-collapse: collapse; }
    th, td { border: 1px solid black; padding: 10px; text-align: left; }
    """
    _render(
        path,
        title,
        f"<h1>{title}</h1>"
        "<p>本清单记录三个项目的里程碑状态。发布前应核对扫描原件。</p>"
        "<p>Project milestone status is reviewed before publication.</p>"
        + _table(("项目编号", "当前状态", "Owner"), rows),
        css,
    )


def render_scan(path: Path):
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    font = environ.get("CXO_BENCH_FONT", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
    font_index = 2 if font.lower().endswith(".ttc") else 0
    image = Image.new("RGB", (1240, 1700), "white")
    draw = ImageDraw.Draw(image)
    draw.text(
        (70, 75),
        "项目进度审核记录",
        font=ImageFont.truetype(font, 54, index=font_index),
        fill="black",
    )
    normal = ImageFont.truetype(font, 33, index=font_index)
    draw.text((70, 178), "Project progress review", font=normal, fill="black")
    draw.text((70, 245), "核对项目编号、状态和负责人。", font=normal, fill="black")
    grid = ("项目编号|当前状态|Owner", "A01|已完成|Chen", "A02|待审核|Wang", "A03|执行中|Lin")
    for row, values in enumerate(grid):
        for col, value in enumerate(values.split("|")):
            x, y = 70 + col * 355, 370 + row * 80
            draw.rectangle((x, y, x + 355, y + 80), outline="black", width=3)
            draw.text((x + 20, y + 16), value, font=normal, fill="black")
    degraded = Image.new("RGB", (650, 100), "white")
    ImageDraw.Draw(degraded).text((0, 10), "核对编号 QX0719", font=normal, fill="#8f8f8f")
    degraded = degraded.resize((180, 28)).resize((650, 100)).filter(ImageFilter.GaussianBlur(2.2))
    image.paste(degraded, (70, 840))
    image.save(path, "PDF", resolution=150.0)
