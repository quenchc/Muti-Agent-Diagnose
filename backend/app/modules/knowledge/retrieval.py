from collections import defaultdict

RRF_K = 60
FUSED_LIMIT = 30
PIPELINE_SETTINGS = "m04-b3-v1"


def source_position(row):
    location = row["locator"]
    return row["version_id"], row["region_id"], location["start"], location["end"]


def fuse(keyword, vector):
    fused = {}
    for route, rows in (("keyword_rank", keyword), ("vector_rank", vector)):
        seen = set()
        for rank, row in enumerate(rows, 1):
            key = source_position(row)
            if key in seen:
                continue
            seen.add(key)
            item = fused.setdefault(key, row | {"keyword_rank": None, "vector_rank": None})
            item[route] = rank
    for item in fused.values():
        ranks = (item["keyword_rank"], item["vector_rank"])
        item["rrf_score"] = sum(1 / (RRF_K + rank) for rank in ranks if rank is not None)
    # Prefer the best individual route on a tie, then keep a deterministic source order.
    return sorted(
        fused.values(),
        key=lambda item: (
            -item["rrf_score"],
            min(rank for rank in (item["keyword_rank"], item["vector_rank"]) if rank is not None),
            source_position(item),
        ),
    )[:FUSED_LIMIT]


def _position(row):
    return row["version_id"], row["region_id"], row["position"]


def _neighbors(row):
    locator = row["locator"]
    if not locator.get("structured") or not locator.get("section"):
        return ()
    version, region, position = _position(row)
    return tuple(
        (version, region, target) for target in (position - 1, position + 1) if target >= 0
    )


def neighbor_positions(fused):
    return {key for row in fused for key in _neighbors(row)} - {_position(row) for row in fused}


def expand(fused, authorized_neighbors):
    by_position = {_position(row): row for row in [*fused, *authorized_neighbors]}
    result = {source_position(row): row | {"neighbors_of": []} for row in fused}
    for direct in fused:
        for key in _neighbors(direct):
            row = by_position.get(key)
            if row is None or not row["locator"].get("structured"):
                continue
            if row["locator"].get("section") != direct["locator"].get("section"):
                continue
            if row.get("index_revision") != direct.get("index_revision"):
                continue
            item = result.setdefault(
                source_position(row),
                row
                | {
                    "keyword_rank": None,
                    "vector_rank": None,
                    "rrf_score": None,
                    "neighbors_of": [],
                },
            )
            item["neighbors_of"].append(direct["id"])
    return list(result.values())


def coverage(facts, stages, *, overlap=False):
    found = {}
    for stage, rows in stages.items():
        intervals = defaultdict(list)
        for row in rows:
            version, region, start, end = source_position(row)
            intervals[(str(version), region)].append((start, end))
        fact_ids = []
        for fact in facts:
            candidates = intervals[(str(fact["version_id"]), fact["region_id"])]
            matched = (
                any(start < fact["end"] and fact["start"] < end for start, end in candidates)
                if overlap
                else _covers(candidates, fact)
            )
            if matched:
                fact_ids.append(fact["id"])
        found[stage] = fact_ids
    return {
        "stages": found,
        "required": len(facts),
        "context_recall": len(found.get("context", ())) / len(facts) if facts else None,
    }


def _covers(intervals, fact):
    cursor = fact["start"]
    for lower, upper in sorted(intervals):
        if lower > cursor:
            break
        cursor = max(cursor, upper)
        if cursor >= fact["end"]:
            return True
    return False
