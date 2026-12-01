def needs_ocr(text: str, has_image: bool) -> bool:
    return has_image and sum(not char.isspace() for char in text) < 20


def classify_table(header_rows: list[int], merged: int, cells: int, crosses_pages: bool):
    issues = []
    if crosses_pages:
        issues.append("cross_page")
    if len(set(header_rows)) > 1:
        issues.append("nested_header")
    if cells and merged * 5 > cells:
        issues.append("merged_cells")
    return issues


def review_regions(
    regions: list[dict], corrections: dict[str, str], dependencies: dict[str, list[str]]
):
    known = {region["id"] for region in regions}
    referenced_regions = corrections.keys() | dependencies.keys()
    if len(known) != len(regions) or not referenced_regions <= known:
        raise ValueError("Corrections and clauses must refer to unique parsed regions")
    if any(not text.strip() for text in corrections.values()):
        raise ValueError("A correction needs verified text")

    blocked = {
        region["id"]
        for region in regions
        if region["id"] not in corrections
        and (region.get("issues") or region.get("confidence", 1) < 0.80)
    }
    while True:
        unresolved = {
            clause
            for clause, required in dependencies.items()
            if any(item in blocked or item not in known for item in required)
        }
        if unresolved <= blocked:
            break
        blocked.update(unresolved)
    return {
        "blocked": [region["id"] for region in regions if region["id"] in blocked],
        "publishable": [region["id"] for region in regions if region["id"] not in blocked],
        "corrected_text": dict(corrections),
    }
