from hashlib import sha256
from io import BytesIO
from itertools import groupby
from os import environ
from pathlib import Path

from app.modules.models.local_inference import InvalidModelInput
from app.modules.models.review import classify_table, needs_ocr, review_regions

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 100
KNOWLEDGE_PDF_BYTES = 50 * 1024 * 1024
KNOWLEDGE_PDF_PAGES = 300


def _scan_pages(payload: bytes, page_limit: int = MAX_PDF_PAGES) -> list[bool]:
    import pypdfium2 as pdfium
    from pypdfium2.raw import FPDF_PAGEOBJ_IMAGE

    try:
        with pdfium.PdfDocument(payload) as pdf:
            if not 1 <= len(pdf) <= page_limit:
                raise InvalidModelInput(f"PDF must contain 1 through {page_limit} pages")
            pages = []
            for page in pdf:
                try:
                    text_page = page.get_textpage()
                    try:
                        text = text_page.get_text_range()
                    finally:
                        text_page.close()
                    image = next(page.get_objects(filter=(FPDF_PAGEOBJ_IMAGE,)), None) is not None
                    pages.append(needs_ocr(text, image))
                finally:
                    page.close()
            return pages
    except pdfium.PdfiumError:
        raise InvalidModelInput("Unable to open PDF") from None


def _image_as_pdf(payload: bytes, media_type: str) -> bytes:
    from PIL import Image, ImageOps

    image_format = {"image/png": "PNG", "image/jpeg": "JPEG"}[media_type]
    output = BytesIO()
    try:
        with Image.open(BytesIO(payload), formats=[image_format]) as image:
            if image.width * image.height > 40_000_000:
                raise InvalidModelInput("Image exceeds 40 million pixels")
            with ImageOps.exif_transpose(image).convert("RGBA") as upright:
                with Image.new("RGB", upright.size, "white") as page:
                    page.paste(upright, mask=upright.getchannel("A"))
                    page.save(output, "PDF", resolution=144, quality=95)
    except (OSError, Image.DecompressionBombError):
        raise InvalidModelInput("Unable to open image or image exceeds 40 million pixels") from None
    return output.getvalue()


def _layout_regions(regions, dimensions):
    from docling_core.types.doc import BoundingBox

    def boxes(region):
        return [
            (page, BoundingBox.model_validate(box).to_top_left_origin(dimensions[page]))
            for page, box in zip(
                region.get("box_pages", region["pages"]), region["bbox"], strict=False
            )
            if page in dimensions
        ]

    by_page = {}
    positioned = [(region, boxes(region)) for region in regions]
    for region, bounds in positioned:
        if region["kind"] == "table":
            for page, bound in bounds:
                by_page.setdefault(page, []).append((region, bound))

    result = []
    for region, bounds in positioned:
        if region["kind"] == "ocr" and bounds:
            page, line = bounds[0]
            match = next(
                (
                    table
                    for table, bound in by_page.get(page, ())
                    if line.intersection_area_with(bound) > line.area() * 0.5
                ),
                None,
            )
            if match:
                match.setdefault("ocr_cells", []).append(region)
                if region["confidence"] is None or region["confidence"] < 0.80:
                    if "low_ocr_confidence" not in match["issues"]:
                        match["issues"].append("low_ocr_confidence")
                continue
        result.append((region, bounds))

    def position(entry):
        region, bounds = entry
        return min(region["pages"], default=0), (bounds[0][1].t if bounds else 0)

    return [region for region, _ in sorted(result, key=position)]


def _table_bounds(region, page, height):
    for box_page, box in zip(
        region.get("box_pages", region["pages"]), region["bbox"], strict=False
    ):
        if box_page == page:
            top, bottom = box["t"], box["b"]
            if box["coord_origin"] == "BOTTOMLEFT":
                top, bottom = height - top, height - bottom
            return box["l"], box["r"], top, bottom
    return None


def _continues_table(previous, following, dimensions):
    if not previous["pages"] or not following["pages"]:
        return False
    last_page, next_page = previous["pages"][-1], following["pages"][0]
    if last_page + 1 != next_page:
        return False

    first_header, second_header = previous["rows"][0], following["rows"][0]
    if len(first_header) != len(second_header):
        return False
    if any(cell.strip() for cell in first_header) and all(
        "".join(a.split()) == "".join(b.split())
        for a, b in zip(first_header, second_header, strict=True)
    ):
        return True

    last_height, next_height = dimensions.get(last_page), dimensions.get(next_page)
    if not last_height or not next_height:
        return False
    end = _table_bounds(previous, last_page, last_height)
    start = _table_bounds(following, next_page, next_height)
    if not end or not start or end[3] < last_height * 0.75 or start[2] > next_height * 0.25:
        return False
    overlap = min(end[1], start[1]) - max(end[0], start[0])
    span = max(end[1], start[1]) - min(end[0], start[0])
    return span > 0 and overlap >= span * 0.8


def load_pdf_parser():
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import ConversionStatus, InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling_core.types.doc import TableItem, TextItem
    from docling_core.types.io import DocumentStream

    converters = {}
    ocr_cache = Path(environ.get("CXO_MODEL_CACHE", "/var/lib/cxo-models")) / "rapidocr"

    def parse(payload: bytes, *, knowledge=False, media_type="application/pdf"):
        source_digest = sha256(payload).hexdigest()
        page_limit = KNOWLEDGE_PDF_PAGES if knowledge else MAX_PDF_PAGES
        if media_type != "application/pdf":
            payload = _image_as_pdf(payload, media_type)
        scan_pages = _scan_pages(payload, page_limit)
        regions = []
        dimensions = {}
        for use_ocr, group in groupby(enumerate(scan_pages, 1), key=lambda item: item[1]):
            page_range = [page for page, _ in group]
            if use_ocr not in converters:
                options = PdfPipelineOptions(
                    accelerator_options=AcceleratorOptions(
                        device=AcceleratorDevice.CPU, num_threads=2
                    ),
                    do_ocr=use_ocr,
                    generate_parsed_pages=use_ocr,
                    do_table_structure=True,
                    ocr_options=RapidOcrOptions(
                        backend="onnxruntime",
                        lang=["ch"],
                        text_score=0.0,
                        force_full_page_ocr=True,
                        rapidocr_params={"Global.model_root_dir": str(ocr_cache)},
                    ),
                )
                converters[use_ocr] = DocumentConverter(
                    allowed_formats=[InputFormat.PDF],
                    format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)},
                )
            result = converters[use_ocr].convert(
                DocumentStream(name="sample.pdf", stream=BytesIO(payload)),
                page_range=(page_range[0], page_range[-1]),
                max_num_pages=page_limit,
            )
            if result.status != ConversionStatus.SUCCESS:
                message = f"Docling conversion returned {result.status.value}"
                if knowledge:
                    raise RuntimeError(message)
                raise InvalidModelInput(message)

            dimensions.update(
                {page: item.size.height for page, item in result.document.pages.items()}
            )

            if use_ocr:
                for page in result.pages:
                    for cell in page.cells:
                        if cell.from_ocr and cell.text.strip():
                            regions.append(
                                {
                                    "id": f"ocr-{page.page_no}-{len(regions)}",
                                    "kind": "ocr",
                                    "pages": [page.page_no],
                                    "text": cell.text,
                                    "bbox": [cell.rect.to_bounding_box().model_dump(mode="json")],
                                    "confidence": cell.confidence,
                                }
                            )
            for item, _ in result.document.iterate_items():
                provenance = getattr(item, "prov", [])
                pages = sorted({entry.page_no for entry in provenance})
                bounds = [entry.bbox.model_dump(mode="json") for entry in provenance]
                extra = {"box_pages": [entry.page_no for entry in provenance]} if knowledge else {}
                region_id = f"item-{page_range[0]}-{len(regions)}"
                if isinstance(item, TableItem):
                    cells = item.data.table_cells
                    regions.append(
                        {
                            "id": region_id,
                            "kind": "table",
                            "pages": pages,
                            "bbox": bounds,
                            **extra,
                            "rows": [[cell.text for cell in row] for row in item.data.grid],
                            "issues": classify_table(
                                [cell.start_row_offset_idx for cell in cells if cell.column_header],
                                sum(cell.row_span > 1 or cell.col_span > 1 for cell in cells),
                                len(cells),
                                len(pages) > 1,
                            ),
                        }
                    )
                elif isinstance(item, TextItem) and not use_ocr and item.text.strip():
                    if knowledge and item.label.value in {"title", "section_header"}:
                        extra["heading_level"] = getattr(item, "level", 1)
                    regions.append(
                        {
                            "id": region_id,
                            "kind": "text",
                            "pages": pages,
                            "bbox": bounds,
                            **extra,
                            "text": item.text,
                        }
                    )

        if knowledge:
            regions = _layout_regions(regions, dimensions)
            represented = {
                page
                for region in regions
                if region["kind"] != "table"
                or any(cell.strip() for row in region["rows"] for cell in row)
                for page in region["pages"]
            }
            for page, scanned in enumerate(scan_pages, 1):
                if scanned and page not in represented:
                    regions.append(
                        {
                            "id": f"gap-{page}",
                            "kind": "gap",
                            "pages": [page],
                            "bbox": [],
                            "issues": ["scan_without_text"],
                        }
                    )
            regions.sort(key=lambda region: min(region["pages"], default=0))
        tables = [region for region in regions if region["kind"] == "table" and region["rows"]]
        continuations = {}
        for previous, following in zip(tables, tables[1:], strict=False):
            if _continues_table(previous, following, dimensions):
                for region in (previous, following):
                    if "cross_page" not in region["issues"]:
                        region["issues"].append("cross_page")
                continuations.setdefault(previous["id"], []).append(following["id"])
                continuations.setdefault(following["id"], []).append(previous["id"])

        dependencies = (
            {
                table["id"]: [
                    region["id"]
                    for region in regions
                    if region["kind"] == "ocr"
                    and set(table["pages"]) & set(region["pages"])
                    and region["confidence"] is not None
                    and region["confidence"] < 0.8
                ]
                for table in tables
            }
            if not knowledge
            else continuations
        )
        return {
            "source_sha256": source_digest,
            "page_count": len(scan_pages),
            "ocr_pages": [page for page, scanned in enumerate(scan_pages, 1) if scanned],
            "regions": regions,
            "dependencies": dependencies,
            "review": review_regions(regions, {}, dependencies) if not knowledge else None,
        }

    return parse
