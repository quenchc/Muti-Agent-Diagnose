import re
from pathlib import PurePosixPath
from urllib.parse import urlencode

from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter, range_boundaries
from sqlalchemy import func, select

from app.modules.identity.errors import invalid_input, not_found
from app.modules.knowledge.chunking import _layout, _part_intervals
from app.modules.knowledge.models import KnowledgeRegion
from app.modules.knowledge.service import published_scope
from app.modules.knowledge.structure import _table_text

MAX_EXCERPT = 300
GRID = {".xlsx", ".csv"}
VISUAL = {".pdf", ".png", ".jpg", ".jpeg"}
LOCATIONS = {".md": ("lines", "行"), ".txt": ("lines", "行"), ".docx": ("paragraphs", "段")}


def _intervals(region):
    return region["intervals"] if "intervals" in region else _part_intervals(region)


def _span_parts(region, start, end):
    intervals = [(a, b, part) for a, b, part in _intervals(region) if a < end and start < b]
    covering = sum(
        right - left - region["text"].count("\n", left, right)
        for a, b, _ in intervals
        for left, right in [(max(start, a), min(end, b))]
    )
    if covering != end - start - region["text"].count("\n", start, end):
        return []
    return intervals


def _boxes(part):
    boxes = part.get("bbox", [])
    pages = part.get("box_pages") or part.get("pages", [])
    if len(pages) == 1:
        pages = pages * len(boxes)
    if len(pages) != len(boxes):
        return []
    ocr = part.get("kind") == "ocr" or str(part.get("id", "")).startswith("ocr-")
    return [
        {"page": page, "coordinates": box, "kind": "ocr" if ocr else "text"}
        for page, box in zip(pages, boxes, strict=True)
    ]


def _visual(parts, suffix):
    areas = []
    for _, _, part in parts:
        groups = part.get("ocr_cells") or [part]
        page_areas = [box for group in groups for box in _boxes(group)]
        if not page_areas:
            return None
        areas.extend(page_areas)
    if suffix != ".pdf" and any(area["kind"] != "ocr" for area in areas):
        return None
    return {"kind": "pdf" if suffix == ".pdf" else "image", "areas": areas} if areas else None


def _grid(region, parts, start, end, suffix):
    rows = region.get("source", {}).get("rows", [])
    table = _table_text(rows)
    match = next(((a, part) for a, _, part in parts if part.get("text") == table), None)
    if not table or not match:
        return None
    table_start, part = match
    start, end = start - table_start, end - table_start
    if start < 0 or end > len(table):
        return None
    raw = "\n".join("\t".join(row) for row in rows)
    cursor = -(len(raw) - len(raw.lstrip()))
    coordinates = []
    for number, row in enumerate(rows, 1):
        for column, cell in enumerate(row, 1):
            cell_end = cursor + len(cell)
            if cell and cursor < end and start < cell_end:
                if suffix == ".xlsx":
                    name, _, _ = cell.partition(" ")
                    if not re.fullmatch(r"[A-Z]{1,3}[1-9]\d*", name):
                        return None
                    coordinates.append(coordinate_to_tuple(name))
                else:
                    coordinates.append((number, column))
            cursor = cell_end + 1
        if not row:
            cursor += 1
        if cursor >= end:
            break
    if not coordinates:
        return None
    a, b = min(r for r, _ in coordinates), max(r for r, _ in coordinates)
    c, d = min(c for _, c in coordinates), max(c for _, c in coordinates)
    return {
        "kind": "spreadsheet",
        "sheet": part.get("location") or "CSV",
        "cells": f"{get_column_letter(c)}{a}:{get_column_letter(d)}{b}",
    }


def _physical(region, start, end):
    suffix = PurePosixPath(region.get("filename", "")).suffix.lower()
    parts = _span_parts(region, start, end)
    if not parts:
        return None
    if suffix in VISUAL:
        return _visual(parts, suffix)
    if suffix in GRID:
        return _grid(region, parts, start, end, suffix)
    if suffix in LOCATIONS:
        field, unit = LOCATIONS[suffix]
        positions = []
        for _, _, part in parts:
            marker = re.fullmatch(rf"第 (\d+) {unit}", part.get("location") or "")
            if not marker:
                return None
            positions.append(int(marker[1]))
        return {
            "kind": "docx" if suffix == ".docx" else "text",
            field: [min(positions), max(positions)],
        }
    return None


def _headings(region, start, end):
    layout = region.get("layout", [])
    for offset, headings, anchor in reversed(layout):
        if offset <= start:
            if not anchor or any(start < other < end for other, _, _ in layout):
                return ()
            return headings
    return ()


def _occurrences(regions, excerpt):
    if excerpt:
        for region in regions:
            start = region["text"].find(excerpt)
            while start >= 0:
                yield region, start
                start = region["text"].find(excerpt, start + 1)


def _disjoint(first, second):
    if first["kind"] != second["kind"]:
        return False
    for field in ("lines", "paragraphs"):
        if field in first:
            a, b = first[field]
            c, d = second[field]
            return b < c or d < a
    if first["kind"] == "spreadsheet":
        if first["sheet"] != second["sheet"]:
            return True
        l1, t1, r1, b1 = range_boundaries(first["cells"])
        l2, t2, r2, b2 = range_boundaries(second["cells"])
        return r1 < l2 or r2 < l1 or b1 < t2 or b2 < t1
    for a in first.get("areas", ()):
        for b in second.get("areas", ()):
            if a["page"] != b["page"]:
                continue
            left, right = a["coordinates"], b["coordinates"]
            if left.get("coord_origin") != right.get("coord_origin"):
                return False
            if not all(key in left and key in right for key in ("l", "r", "t", "b")):
                return False
            low_a, high_a = sorted((left["t"], left["b"]))
            low_b, high_b = sorted((right["t"], right["b"]))
            if (
                left["l"] < right["r"]
                and right["l"] < left["r"]
                and low_a < high_b
                and low_b < high_a
            ):
                return False
    return True


def _unique(regions, target, start, excerpt, physical, headings):
    matched = False
    for region, offset in _occurrences(regions, excerpt):
        if region["id"] == target["id"] and offset == start:
            matched = True
            continue
        end = offset + len(excerpt)
        alternative = _physical(region, offset, end) if physical else None
        if physical and alternative and _disjoint(physical, alternative):
            continue
        heading = _headings(region, offset, end) if headings else ()
        if headings and heading and heading != headings:
            continue
        return False
    return matched


def locate(regions, target, start, end):
    text = target["text"]
    limit = min(end, start + MAX_EXCERPT)
    margin = MAX_EXCERPT - (limit - start)
    # Try the exact passage first, then add continuous source context to disambiguate it.
    left = max(0, start - margin)
    right = min(len(text), limit + margin)
    windows = dict.fromkeys(
        [
            (start, limit),
            (left, min(len(text), left + MAX_EXCERPT)),
            (max(0, right - MAX_EXCERPT), right),
        ]
    )
    if end > limit:
        for offset in range(start + MAX_EXCERPT // 2, end - MAX_EXCERPT, MAX_EXCERPT // 2):
            windows[(offset, offset + MAX_EXCERPT)] = None
        windows[(end - MAX_EXCERPT, end)] = None
    answer = None
    for a, b in windows:
        excerpt = text[a:b]
        head = _headings(target, a, b)
        physical = _physical(target, a, b)
        hit = {
            "status": "verified",
            "excerpt": excerpt,
            "start": a,
            "end": b,
            "headings": list(head),
            "location": physical or {"kind": "excerpt"},
        }
        raw = target.get("source", {}).get("text")
        consistent = physical is not None or raw is None or raw == text or raw.count(excerpt) == 1
        if consistent and _unique(regions, target, a, excerpt, physical, head):
            if physical is None and any(
                region.get("source", {}).get("text", region["text"]).count(excerpt)
                > region["text"].count(excerpt)
                for region in regions
            ):
                continue
            return hit
        if answer is None:
            answer = hit
    return answer | {"status": "needs_verification"}


def link(source, start=None, end=None):
    path = (
        f"/api/v1/documents/{source['document_id']}/versions/{source['version_no']}"
        f"/clauses/{source['id']}/read"
    )
    return path if start is None else f"{path}?{urlencode({'start': start, 'end': end})}"


class DocumentCitations:
    def __init__(self, session, actor_id, version_id, *, corpus_id=None):
        self.session = session
        self.actor_id = actor_id
        self.version_id = version_id
        visible = (
            published_scope(actor_id, current=False, corpus_id=corpus_id)
            .where(
                KnowledgeRegion.version_id == version_id,
            )
            .order_by(KnowledgeRegion.position)
        )
        self.published = {row["id"]: dict(row) for row in session.execute(visible).mappings()}
        if not self.published:
            raise not_found()
        source = KnowledgeRegion.source
        stored = (
            select(
                KnowledgeRegion.id,
                KnowledgeRegion.position,
                source,
                source["kind"].astext.label("kind"),
                func.coalesce(
                    KnowledgeRegion.verification["text"].astext, source["text"].astext
                ).label("text"),
            )
            .where(KnowledgeRegion.version_id == version_id)
            .order_by(KnowledgeRegion.position)
        )
        filename = next(iter(self.published.values()))["filename"]
        self.regions = {
            row["id"]: dict(row) | {"filename": filename}
            for row in session.execute(stored).mappings()
        }
        for region in self.regions.values():
            region["intervals"] = _part_intervals(region)
        intervals = {key: row["intervals"] for key, row in self.regions.items()}
        all_layout = _layout(list(self.regions.values()), intervals) or {}
        public_layout = _layout([self.regions[key] for key in self.published], intervals) or {}
        for key, region in self.regions.items():
            region["layout"] = all_layout.get(key, [])
        for key, region in self.published.items():
            region["intervals"] = intervals[key]
            region["source"] = self.regions[key]["source"]
            # A title inherited from unpublished content cannot be used to locate this evidence.
            region["layout"] = [
                entry for entry in public_layout.get(key, ()) if entry in all_layout.get(key, ())
            ]

    def cite(self, region_id, start, end):
        region = self.published.get(region_id)
        if region is None:
            raise not_found()
        if not 0 <= start < end <= len(region["text"]) or not region["text"][start:end].strip():
            raise invalid_input("引用位置不在已发布正文内")
        result = locate(self.regions.values(), region, start, end)
        return result | {
            "document_id": region["document_id"],
            "version_id": region["version_id"],
            "version_no": region["version_no"],
            "filename": region["filename"],
            "region_id": region_id,
            "label": region["label"],
            "read_url": link(region, result["start"], result["end"]),
        }

    def read(self, region_id, start, end):
        region = self.published.get(region_id)
        if region is None:
            raise not_found()
        citation = self.cite(
            region_id, start, min(start + MAX_EXCERPT, len(region["text"])) if end is None else end
        )
        related = [
            self.published[key]
            for key in (region.get("dependencies") or ())
            if key in self.published
        ]
        current = set(
            self.session.scalars(
                published_scope(self.actor_id, current=False)
                .with_only_columns(KnowledgeRegion.id, maintain_column_froms=True)
                .where(
                    KnowledgeRegion.version_id == self.version_id,
                    KnowledgeRegion.id.in_([region_id, *(item["id"] for item in related)]),
                )
            )
        )
        if region_id not in current:
            raise not_found()
        return {
            "citation": citation,
            "text": region["text"],
            "pages": region["pages"],
            "references": [
                {
                    "region_id": item["id"],
                    "label": item["label"],
                    "kind": item["kind"],
                    "read_url": link(item),
                }
                for item in related
                if item["id"] in current
            ],
        }
