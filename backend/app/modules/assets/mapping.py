from collections.abc import Iterable, Mapping


def resolve_project(
    mappings: Iterable[Mapping[str, str | None]], source_system: str, source_project_no: str
) -> str | None:
    matches = [
        row
        for row in mappings
        if (row["source_system"], row["source_project_no"]) == (source_system, source_project_no)
    ]
    if len(matches) != 1:
        return None
    match = matches[0]
    if match["verification_status"] == "verified" and (match["verification_ref"] or "").strip():
        return match["project_id"]
    return None
