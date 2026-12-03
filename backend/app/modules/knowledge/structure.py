import re

NUMBER = r"[0-9０-９一二三四五六七八九十百零〇两]+"
LABEL = rf"(?:(?:附表|附录|附件|表)\s*{NUMBER}|第\s*{NUMBER}\s*条)"
HEADING = re.compile(rf"^\s*(?:[#]{{1,6}}\s+)?({LABEL})(?![0-9０-９一二三四五六七八九十百零〇两])")
REFERENCE = re.compile(
    rf"(?:参见|详见|见|参照|依据|按照|依照|根据|除)\s*(?:本(?:文件|制度|规范)\s*)?({LABEL})"
    rf"|(?:参见|详见|见|参照|除)\s*(附表|附录|附件|第(?=\S{{1,4}}条))"
)
CHINESE_DIGITS = dict(zip("零一二三四五六七八九", range(10), strict=True)) | {"〇": 0, "两": 2}


def _canonical(label):
    label = re.sub(r"\s", "", label)

    def number(match):
        value = match[0]
        if value.isdecimal():
            return str(int(value))
        if all(char in CHINESE_DIGITS for char in value):
            return "".join(str(CHINESE_DIGITS[char]) for char in value).lstrip("0") or "0"
        total = digit = 0
        for char in value:
            if char in "十百":
                total += (digit or 1) * (10 if char == "十" else 100)
                digit = 0
            else:
                digit = CHINESE_DIGITS.get(char, 0)
        return str(total + digit)

    return re.sub(NUMBER, number, label)


def _table_text(rows):
    return "\n".join("\t".join(row) for row in rows).strip()


def _add_part(unit, part, text):
    unit["parts"].append(
        {
            "id": part.get("id"),
            "text": text,
            "pages": part.get("pages", []),
            "bbox": part.get("bbox", []),
            "box_pages": part.get("box_pages", []),
            "kind": part["kind"],
            "location": part.get("location"),
            "confidence": part.get("confidence"),
            "heading_level": part.get("heading_level"),
            "ocr_cells": part.get("ocr_cells", []),
        }
    )
    unit["issues"].extend(part.get("issues", []))
    confidence = part.get("confidence")
    if part.get("kind") == "ocr" and (confidence is None or confidence < 0.80):
        unit["issues"].append("low_ocr_confidence")


def build_regions(raw_regions, parser_dependencies=None):
    units = []
    current = None
    appendix = None
    appendix_tables = {}
    for raw in raw_regions:
        if raw["kind"] == "table":
            text = _table_text(raw["rows"])
            if not text:
                continue
            heading = HEADING.match(text) or HEADING.match(raw.get("location") or "")
            if appendix and heading and _canonical(heading[1]) != _canonical(appendix["label"]):
                appendix = None
            if appendix and appendix["kind"] == "text":
                current = appendix
                appendix["kind"] = "table"
            else:
                current = _unit(units, "table", heading)
                if appendix:
                    appendix_tables.setdefault(appendix["id"], set()).add(current["id"])
            current["rows"] = raw["rows"]
            _add_part(current, raw, text)
            current["parts"][-1]["table"] = True
            current = None
            continue
        if raw["kind"] == "gap":
            if current is None:
                current = _unit(units, "text", None)
            _add_part(current, raw, "")
            continue
        for offset, line in enumerate(raw.get("text", "").splitlines(), 1):
            if not line.strip():
                continue
            heading = HEADING.match(line)
            if current is None or heading:
                current = _unit(units, "text", heading)
            if heading:
                appendix = None if heading[1].startswith("第") else current
            part = (
                raw
                if raw.get("pages")
                else {**raw, "location": raw.get("location") or f"第 {offset} 行"}
            )
            _add_part(current, part, line)

    labels = {}
    for unit in units:
        if unit["label"]:
            labels.setdefault(_canonical(unit["label"]), []).append(unit["id"])

    raw_to_units = {}
    for unit in units:
        for part in unit["parts"]:
            raw_to_units.setdefault(part["id"], set()).add(unit["id"])

    for unit in units:
        unit["text"] = "\n".join(part["text"] for part in unit["parts"] if part["text"])
        unit["issues"] = sorted(set(unit["issues"]))
        unit["pages"] = sorted({page for part in unit["parts"] for page in part["pages"]})
        unit["locations"] = list(
            dict.fromkeys(part["location"] for part in unit["parts"] if part["location"])
        )
        references = []
        for part in unit["parts"]:
            for match in REFERENCE.finditer(part["text"]):
                label = match.group(1)
                candidates = labels.get(_canonical(label), []) if label else []
                references.append(
                    {
                        "id": str(len(references) + 1),
                        "quote": part["text"],
                        "label": label or match.group(2),
                        "pages": part["pages"],
                        "bbox": part["bbox"],
                        "location": part["location"],
                        "target_id": candidates[0] if len(candidates) == 1 else None,
                    }
                )
        unit["references"] = references
        for part in unit["parts"]:
            if part.pop("table", False):
                del part["text"]
        required = {
            dependency
            for part in unit["parts"]
            for raw_id in (parser_dependencies or {}).get(part["id"], [])
            for dependency in raw_to_units.get(raw_id, ())
        }
        required.update(appendix_tables.get(unit["id"], ()))
        unit["parser_dependencies"] = sorted(required - {unit["id"]})
    return units


def _unit(units, kind, heading):
    unit = {
        "id": f"r{len(units) + 1}",
        "kind": kind,
        "label": heading[1] if heading else None,
        "parts": [],
        "issues": [],
    }
    units.append(unit)
    return unit
