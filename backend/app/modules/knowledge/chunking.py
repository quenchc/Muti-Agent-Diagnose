import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

from app.modules.knowledge.structure import NUMBER, _canonical, _table_text

HAN = r"[\u3400-\u9fff\U00020000-\U000323af]"
IDENTIFIER = r"[a-z0-9_]+(?:[.-]+[a-z0-9_]+)*"
CHINESE = re.compile(HAN)
IDENTIFIERS = re.compile(IDENTIFIER, re.I)
MARKDOWN = re.compile(r"^\s*(#{1,6})\s+(\S.*?)\s*#*\s*$")
CHAPTER = re.compile(rf"^\s*(第\s*{NUMBER}\s*([章节条款])).*$")
ENGLISH = re.compile(r"^\s*(chapter|section|article)\s+(\d{1,6}(?:\.\d{1,6}){0,5})(?![\d.])", re.I)
NUMBERED = re.compile(r"^\s*(\d{1,3}(?:\.\d{1,3}){1,5})[\s、：:]+[^\s\d]")
LEVEL = {"章": 1, "节": 2, "条": 3, "款": 4, "chapter": 1, "section": 2, "article": 3}


@dataclass(frozen=True, slots=True)
class Chunk:
    start: int
    end: int
    text: str
    headings: tuple[str, ...]
    section: str | None
    structured: bool
    pages: tuple[int, ...]
    locations: tuple[str, ...]
    precise: bool


def _heading(line):
    if len(line.strip()) > 512:
        return None
    markdown = MARKDOWN.match(line)
    title = markdown[2] if markdown else line.strip()
    if (match := CHAPTER.match(title)) and len(match[1]) <= 64:
        digits = re.search(r"\d+", _canonical(match[1]))
        if digits:
            level = len(markdown[1]) if markdown else LEVEL[match[2]]
            return level, title, (int(digits[0]),)
    if match := ENGLISH.match(title):
        level = len(markdown[1]) if markdown else LEVEL[match[1].lower()]
        return level, title, tuple(map(int, match[2].split(".")))
    if match := NUMBERED.match(title):
        number = tuple(map(int, match[1].split(".")))
        return len(markdown[1]) if markdown else len(number), title, number
    if markdown:
        return len(markdown[1]), title, None
    return None


def _layout(regions, parts):
    hierarchy = {}
    last_number = {}
    layout = {}
    previous_position = None
    for region in regions:
        position = region.get("position")
        if previous_position is not None and position != previous_position + 1:
            hierarchy.clear()
            last_number.clear()
        previous_position = position
        if region["kind"] == "table":
            layout[region["id"]] = [(0, tuple(title for _, title in hierarchy.values()), None)]
            continue
        styles = {
            start: part["heading_level"]
            for start, _, part in parts[region["id"]]
            if part.get("heading_level")
        }
        starts = []
        for line in re.finditer(r"[^\n]+", region["text"]):
            heading = _heading(line[0])
            styled = styles.get(line.start())
            if styled and len(line[0].strip()) <= 512:
                heading = styled, line[0].strip(), heading[2] if heading else None
            if heading is None:
                continue
            if not starts and line.start():
                starts.append((0, tuple(value[1] for value in hierarchy.values()), None))
            level, title, number = heading
            hierarchy = {parent: entry for parent, entry in hierarchy.items() if parent < level}
            parents = tuple(location for location, _ in hierarchy.values())
            if number is not None:
                key = (parents, level)
                if key in last_number and number <= last_number[key]:
                    return None
                last_number[key] = number
            anchor = f"{region['id']}:{line.start()}"
            hierarchy[level] = (anchor, title)
            starts.append((line.start(), tuple(value[1] for value in hierarchy.values()), anchor))
        if not starts:
            starts.append((0, tuple(value[1] for value in hierarchy.values()), None))
        layout[region["id"]] = starts
    return layout


def _fits(text, chinese):
    # The byte ceiling bounds tokenizer input even for a single enormous identifier or word.
    return (not chinese or len(text) <= 800) and (
        len(text.encode()) <= 8_000 and len(text.split()) <= 500
    )


def _ranges(text, start, end):
    chinese = bool(CHINESE.search(text, start, end))
    boundaries = [start + match.end() for match in re.finditer(r"\n\s*\n|\n", text[start:end])]
    boundaries.append(end)
    cursor = start
    best = cursor
    for boundary in boundaries:
        if _fits(text[cursor:boundary], chinese):
            best = boundary
            continue
        if best > cursor:
            yield cursor, best
            cursor = best
        while not _fits(text[cursor:boundary], chinese):
            lo, hi = cursor + 1, boundary
            while lo + 1 < hi:
                middle = (lo + hi) // 2
                if _fits(text[cursor:middle], chinese):
                    lo = middle
                else:
                    hi = middle
            fragment = text[cursor:lo]
            breaks = [
                match.end() for match in re.finditer(r"[。！？；!?;]\s*|\.(?=\s)|\s+", fragment)
            ]
            cut = cursor + breaks[-1] if breaks and breaks[-1] > len(fragment) // 2 else lo
            for identifier in IDENTIFIERS.finditer(text, cursor, boundary):
                if identifier.start() >= cut:
                    break
                if cursor < identifier.start() < cut < identifier.end():
                    cut = identifier.start()
                    break
            yield cursor, cut
            cursor = cut
        best = boundary
    if cursor < best:
        yield cursor, best


def _part_intervals(region):
    source = region.get("source", {})
    parts = source.get("parts", ())
    if source.get("kind") == "table" and source.get("rows") and parts:
        table = _table_text(source["rows"])
        parts = [part if "text" in part else part | {"text": table} for part in parts]
    parts = [part for part in parts if part.get("text")]
    original = [part["text"] for part in parts]
    if "\n".join(original) != source.get("text"):
        return []
    corrected = region["text"].split("\n") if source["text"] != region["text"] else original
    starts = [0]
    for line in corrected:
        starts.append(starts[-1] + len(line) + 1)
    if corrected == original:
        mapping = enumerate(range(len(parts)))
    else:
        blocks = SequenceMatcher(None, original, corrected).get_matching_blocks()
        before, after = Counter(original), Counter(corrected)
        mapping = (
            (block.a + i, block.b + i)
            for block in blocks
            for i in range(block.size)
            if before[original[block.a + i]] == after[corrected[block.b + i]] == 1
        )
    return [(starts[current], starts[current + 1] - 1, parts[old]) for old, current in mapping]


def split_version(regions):
    located_parts = {region["id"]: _part_intervals(region) for region in regions}
    layout = _layout(regions, located_parts)
    result = {}
    for region in regions:
        text = region["text"]
        parts = located_parts[region["id"]]
        sections = layout[region["id"]] if layout is not None else [(0, (), None)]
        chunks = []
        for (start, headings, section), (end, _, _) in zip(
            sections, [*sections[1:], (len(text), (), None)], strict=True
        ):
            for left, right in _ranges(text, start, end):
                excerpt = text[left:right].strip()
                if not excerpt:
                    continue
                left = left + len(text[left:right]) - len(text[left:right].lstrip())
                right = left + len(excerpt)
                intervals = [(a, b, part) for a, b, part in parts if a < right and left < b]
                covered = sum(min(b, right) - max(a, left) for a, b, _ in intervals)
                precise = covered >= len(excerpt) - excerpt.count("\n")
                located = [part for _, _, part in intervals] if precise else []
                pages = sorted({page for part in located for page in part["pages"]})
                positions = dict.fromkeys(part["location"] for part in located if part["location"])
                chunks.append(
                    Chunk(
                        left,
                        right,
                        excerpt,
                        headings,
                        section,
                        section is not None,
                        tuple(pages or region["pages"]),
                        tuple(positions or region["locations"]),
                        precise,
                    )
                )
        result[region["id"]] = chunks
    return result
