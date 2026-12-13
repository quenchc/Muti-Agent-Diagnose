from app.modules.identity.errors import IdentityError
from app.modules.knowledge import retrieval, search
from app.modules.knowledge.citations import DocumentCitations
from app.modules.knowledge.retrieval_models import RetrievalModelUnavailable, budget, rerank

STAGES = ("keyword", "vector", "fused", "expanded", "reranked", "context")
SNAPSHOT_FIELDS = ("version_id", "region_id", "position", "text", "locator", "index_revision")


def _same(candidate, current):
    return current is not None and all(candidate[key] == current[key] for key in SNAPSHOT_FIELDS)


def _trace(stages):
    return {
        name: [
            {
                "id": row["id"],
                "version_id": row["version_id"],
                "region_id": row["region_id"],
                "index_revision": row["index_revision"],
                "locator": {key: row["locator"][key] for key in ("start", "end")},
                **{
                    key: row[key]
                    for key in (
                        "keyword_rank",
                        "vector_rank",
                        "rrf_score",
                        "neighbors_of",
                        "rerank_score",
                    )
                    if key in row
                },
            }
            for row in stages[name]
        ]
        for name in STAGES
    }


def _result(initial, data):
    return {key: value for key, value in initial.items() if key not in {"keyword", "vector"}} | {
        "settings": retrieval.PIPELINE_SETTINGS,
        "neighbors_enabled": data.neighbors,
        "context": [],
        "context_text": "",
        "input_tokens": 0,
        "tokenizer": None,
        "trace": {key: [] for key in STAGES},
        "reranker": None,
    }


def _fragment(row, citation):
    status = "已定位" if citation["status"] == "verified" else "出处待核实，仅据此的结论待确认"
    return (
        f"[{row['id']}] {row['filename']} · v{row['version_no']} · {row['region_id']} · {status}\n"
        f"{row['text']}"
    )


def execute(session, actor_id, data, *, corpus_id=None):
    options = {"corpus_id": corpus_id} if corpus_id is not None else {}
    if corpus_id is not None:
        from app.modules.evaluation.corpus import require_replayable

        try:
            require_replayable(session, actor_id, corpus_id, data.project_codes)
        except IdentityError:
            return _result(
                {"state": "scope_changed", "options": [], "project_codes": [], "system_code": None},
                data,
            )
    initial = search.execute(session, actor_id, data, **options)
    result = _result(initial, data)
    if initial["state"] == "needs_clarification":
        return result
    stages = {key: [] for key in STAGES}
    stages["keyword"], stages["vector"] = initial["keyword"], initial["vector"]
    scope = (session, actor_id, initial["project_codes"], initial["system_code"])
    if corpus_id is not None:
        scope += (corpus_id,)
    initial_rows = stages["keyword"] + stages["vector"]
    if not initial_rows:
        statuses = {initial["keyword_status"], initial["vector_status"]}
        if "unavailable" in statuses:
            state = "sources_unavailable"
        elif "indexing" in statuses:
            state = "indexing"
        else:
            state = "no_result"
        return result | {"state": state}
    current = {row["id"]: row for row in search.lookup(*scope, ids={r["id"] for r in initial_rows})}
    if any(not _same(row, current.get(row["id"])) for row in initial_rows):
        return result | {"state": "scope_changed"}

    stages["fused"] = retrieval.fuse(stages["keyword"], stages["vector"])
    if data.neighbors:
        positions = retrieval.neighbor_positions(stages["fused"])
        neighbors = search.lookup(*scope, positions=positions)
        stages["expanded"] = retrieval.expand(stages["fused"], neighbors)
    else:
        stages["expanded"] = [row | {"neighbors_of": []} for row in stages["fused"]]
    candidates = stages["expanded"]
    current = {row["id"]: row for row in search.lookup(*scope, ids={r["id"] for r in candidates})}
    if any(not _same(row, current.get(row["id"])) for row in candidates):
        return result | {"state": "scope_changed"}
    try:
        passages = [
            "\n".join((*row["locator"].get("headings", ()), row["text"])) for row in candidates
        ]
        scores, metrics = rerank(data.query, passages)
        ranked = sorted(
            (row | {"rerank_score": score} for row, score in zip(candidates, scores, strict=True)),
            key=lambda row: -row["rerank_score"],
        )
        stages["reranked"] = ranked
        result["reranker"] = metrics
        documents = {}
        citations = []
        for row in ranked:
            version = row["version_id"]
            if version not in documents:
                documents[version] = DocumentCitations(session, actor_id, version, **options)
            citations.append(
                documents[version].cite(
                    row["region_id"], row["locator"]["start"], row["locator"]["end"]
                )
            )
        packed = budget(
            [_fragment(row, citation) for row, citation in zip(ranked, citations, strict=True)],
            data.max_segments,
            data.max_tokens,
        )
    except RetrievalModelUnavailable as error:
        return _checked(result | {"state": str(error)}, stages, scope)
    except IdentityError as error:
        if error.status not in {404, 422}:
            raise
        return result | {"state": "scope_changed", "reranker": None}

    stages["context"] = [ranked[index] for index in packed["indices"]]
    context = [ranked[index] | {"citation": citations[index]} for index in packed["indices"]]
    if not context:
        state = "budget_exhausted"
    elif all(item["citation"]["status"] != "verified" for item in context):
        state = "needs_verification"
    else:
        state = "ready"
    return _checked(
        result
        | {
            "state": state,
            "context": context,
            "context_text": packed["text"],
            "input_tokens": packed["tokens"],
            "tokenizer": packed["tokenizer"],
        },
        stages,
        scope,
    )


def _checked(result, stages, scope):
    attempted = stages["keyword"] + stages["vector"] + stages["expanded"]
    current = {row["id"]: row for row in search.lookup(*scope, ids={r["id"] for r in attempted})}
    if any(not _same(row, current.get(row["id"])) for row in attempted):
        return result | {
            "state": "scope_changed",
            "context": [],
            "context_text": "",
            "input_tokens": 0,
            "tokenizer": None,
            "reranker": None,
        }
    return result | {"trace": _trace(stages)}
