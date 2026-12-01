from hashlib import sha256
from io import BytesIO
from itertools import groupby
from os import environ
from pathlib import Path

from app.modules.models.local_inference import InvalidModelInput
from app.modules.models.review import classify_table, needs_ocr, review_regions

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 100


def _scan_pages(payload: bytes) -> list[bool]:
    import pypdfium2 as pdfium
    from pypdfium2.raw import FPDF_PAGEOBJ_IMAGE

    try:
        with pdfium.PdfDocument(payload) as pdf:
            if not 1 <= len(pdf) <= MAX_PDF_PAGES:
                raise InvalidModelInput(f"PDF must contain 1 through {MAX_PDF_PAGES} pages")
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


def load_pdf_parser():
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import ConversionStatus, InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling_core.types.doc import TableItem, TextItem
    from docling_core.types.io import DocumentStream

    converters = {}
    ocr_cache = Path(environ.get("CXO_MODEL_CACHE", "/var/lib/cxo-models")) / "rapidocr"

    def parse(payload: bytes):
        scan_pages = _scan_pages(payload)
        regions = []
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
                max_num_pages=MAX_PDF_PAGES,
            )
            if result.status != ConversionStatus.SUCCESS:
                raise InvalidModelInput(f"Docling conversion returned {result.status.value}")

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
                pages = sorted({entry.page_no for entry in getattr(item, "prov", [])})
                bounds = [entry.bbox.model_dump(mode="json") for entry in getattr(item, "prov", [])]
                region_id = f"item-{page_range[0]}-{len(regions)}"
                if isinstance(item, TableItem):
                    cells = item.data.table_cells
                    regions.append(
                        {
                            "id": region_id,
                            "kind": "table",
                            "pages": pages,
                            "bbox": bounds,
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
                    regions.append(
                        {
                            "id": region_id,
                            "kind": "text",
                            "pages": pages,
                            "bbox": bounds,
                            "text": item.text,
                        }
                    )

        tables = [region for region in regions if region["kind"] == "table" and region["rows"]]
        for previous, following in zip(tables, tables[1:], strict=False):
            if (
                previous["pages"]
                and following["pages"]
                and previous["pages"][-1] + 1 == following["pages"][0]
                and previous["rows"][0] == following["rows"][0]
            ):
                for region in (previous, following):
                    if "cross_page" not in region["issues"]:
                        region["issues"].append("cross_page")

        dependencies = {
            table["id"]: [
                region["id"]
                for region in regions
                if region["kind"] == "ocr"
                and set(table["pages"]) & set(region["pages"])
                and region["confidence"] < 0.8
            ]
            for table in tables
        }
        return {
            "source_sha256": sha256(payload).hexdigest(),
            "page_count": len(scan_pages),
            "ocr_pages": [page for page, scanned in enumerate(scan_pages, 1) if scanned],
            "regions": regions,
            "dependencies": dependencies,
            "review": review_regions(regions, {}, dependencies),
        }

    return parse
