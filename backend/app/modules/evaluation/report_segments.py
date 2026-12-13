import re
from collections.abc import Iterator
from dataclasses import dataclass

from app.modules.diagnosis.fit_types import FitRow
from app.modules.evaluation.scoring import SEGMENT_CHARS
from app.modules.reports.schemas import StructuredReportSnapshot

BOUNDARY = re.compile(r"\n|(?<=[。！？；])|(?<=[.!?;])(?=\s)")
KEY_CHAPTERS = {
    "diagnosis_summary",
    "solution_reuse",
    "risks_and_actions",
    "next_steps_and_review",
}
INPUT_CHAPTERS = {"confirmed_requirement", "evidence_and_versions"}
FIT_STATUS = {
    "supported": "支持",
    "partial": "部分支持",
    "unsupported": "不支持",
    "unknown": "支持情况待确认",
}


@dataclass(frozen=True)
class Segment:
    chapter: str
    location: str
    offset: int
    text: str

    @property
    def critical(self):
        return self.chapter in KEY_CHAPTERS or self.chapter == "answer"


def split_text(text: str) -> Iterator[tuple[int, str]]:
    ends = [item.end() for item in BOUNDARY.finditer(text)]
    start, last = 0, 0
    for end in [*ends, len(text)]:
        if end == last:
            continue
        if end - start > SEGMENT_CHARS and last > start:
            yield start, text[start:last]
            start = last
        while end - start > SEGMENT_CHARS:
            boundary = start + SEGMENT_CHARS
            yield start, text[start:boundary]
            start = boundary
        last = end
    if last > start:
        yield start, text[start:last]


def _blocks(chapter, location, blocks):
    for index, block in enumerate(blocks):
        if block.origin == "human_review":
            continue
        text = "\n".join(filter(None, [block.title, block.summary, *block.details]))
        for offset, part in split_text(text):
            if part.strip():
                yield Segment(chapter, f"{location}/blocks/{index}", offset, part)


def _assessment_text(item, min_sources):
    scope = item.scope.project_code
    if item.scope.customer_code:
        scope += f" · 客户 {item.scope.customer_code}"
    status = "依据冲突，待核实" if item.conflict else FIT_STATUS[item.status]
    parts = [scope, status]
    if item.metric:
        amount = item.metric.amount
        if item.metric.unit == "months":
            parts.append(f"{amount} 个月")
        elif amount % 60 == 0:
            parts.append(f"{amount // 60} 分钟")
        else:
            parts.append(f"{amount} 秒")
    if min_sources == 2 and "supported" in (item.status, item.fact_status):
        parts.append(f"已核实 {item.source_count}/2 份独立来源")
    return " · ".join(parts)


def _matrix(rows):
    for raw in rows:
        row = FitRow.model_validate(raw)
        for code, cell in row.cells.items():
            location = f"solution_fit/rows/{row.number}/cells/{code}"
            heading = f"{row.number} {row.text} · {code}"
            text = f"{heading} · {FIT_STATUS[cell.status]}"
            yield Segment("solution_reuse", location, 0, text)
            for condition in cell.conditions:
                details = (
                    [_assessment_text(item, row.min_sources) for item in condition.scopes]
                    if condition.scopes
                    else [FIT_STATUS[condition.status]]
                )
                for index, detail in enumerate(details):
                    text = f"{heading} · {condition.label} · {detail}"
                    path = f"{location}/conditions/{condition.key}/{index}"
                    for offset, part in split_text(text):
                        yield Segment("solution_reuse", path, offset, part)


def response_segments(run):
    if run.group == "qa":
        return [
            Segment("answer", "answer", offset, text)
            for offset, text in split_text(run.answer or "")
            if text.strip()
        ]
    if run.answer is None:
        raise ValueError("Structured report not captured")
    report = StructuredReportSnapshot.model_validate(run.answer)
    segments = []
    supplements = {}
    for chapter in report.chapters:
        if chapter.key not in INPUT_CHAPTERS:
            segments.extend(_blocks(chapter.key, f"chapters/{chapter.key}", chapter.blocks))
        for item in chapter.supplements:
            supplements.setdefault((item.chapter_key, item.key), item)
    for item in report.supplements:
        existing = supplements.setdefault((item.chapter_key, item.key), item)
        if existing != item:
            raise ValueError("Conflicting report supplement records")
    for (chapter, key), supplement in supplements.items():
        if chapter not in INPUT_CHAPTERS:
            segments.extend(
                _blocks(chapter, f"chapters/{chapter}/supplements/{key}", supplement.blocks)
            )
    return [*segments, *_matrix(run.fit_rows)]
