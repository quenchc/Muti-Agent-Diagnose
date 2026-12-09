import math
import os
from time import perf_counter

import httpx2
from psycopg import Error as DatabaseError

from app.modules.models.context_budget import SEPARATOR, TOKENIZER_ID
from app.modules.models.local_inference import RERANKER
from app.modules.operations.recovery_state import model_available


class RetrievalModelUnavailable(RuntimeError):
    pass


def _client():
    base = os.environ.get("CXO_MODEL_SERVICE_URL", "http://model-svc:8001").rstrip("/")
    return httpx2.Client(base_url=base, timeout=httpx2.Timeout(90, connect=3), trust_env=False)


def _post(client, path, payload):
    response = client.post(path, json=payload)
    response.raise_for_status()
    return response.json()


def rerank(query, passages):
    started = perf_counter()
    scores = []
    execution = 0.0
    batches = 0
    peak = 0
    device = None
    try:
        if not model_available("rerank"):
            raise RetrievalModelUnavailable("rerank_unavailable")
        with _client() as client:
            offset = 0
            while offset < len(passages):
                group = passages[offset : offset + 4]
                if max(len(text.encode()) for text in group) + len(query.encode()) > 3_600:
                    group = group[:1]
                result = _post(
                    client, "/v1/rerank", {"query": query, "passages": group, "max_tokens": 8192}
                )
                value = result["value"]
                ranked = value["scores"]
                device = value.get("device", "")
                if (
                    len(ranked) != len(group)
                    or not device.startswith("cuda")
                    or any(
                        type(score) not in (int, float) or not 0.0 <= score <= 1.0
                        for score in ranked
                    )
                ):
                    raise ValueError("Unexpected reranker response")
                scores.extend(ranked)
                peak = max(peak, value.get("gpu_peak_allocated_bytes", 0))
                execution += result["execution_seconds"]
                batches += 1
                offset += len(group)
        if not math.isfinite(execution) or execution < 0:
            raise ValueError("Invalid reranker timing")
    except (
        httpx2.HTTPError,
        DatabaseError,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
    ) as error:
        raise RetrievalModelUnavailable("rerank_unavailable") from error
    return scores, {
        "model": f"BAAI/{RERANKER[0]}@{RERANKER[1]}",
        "device": device,
        "execution_seconds": execution,
        "elapsed_seconds": perf_counter() - started,
        "gpu_peak_allocated_bytes": peak,
        "batches": batches,
    }


def budget(fragments, max_segments, max_tokens):
    try:
        if not model_available("context_budget"):
            raise RetrievalModelUnavailable("budget_unavailable")
        with _client() as client:
            value = _post(
                client,
                "/v1/context-budget",
                {
                    "fragments": fragments,
                    "max_segments": max_segments,
                    "max_tokens": max_tokens,
                },
            )["value"]
        indices, tokens = value["indices"], value["tokens"]
        if (
            not isinstance(indices, list)
            or len(indices) > max_segments
            or any(type(index) is not int or not 0 <= index < len(fragments) for index in indices)
            or indices != sorted(set(indices))
            or type(tokens) is not int
            or not 0 <= tokens <= max_tokens
            or bool(indices) != bool(tokens)
            or value["tokenizer"] != TOKENIZER_ID
        ):
            raise ValueError("Unexpected context tokenizer response")
    except (httpx2.HTTPError, DatabaseError, KeyError, TypeError, ValueError) as error:
        raise RetrievalModelUnavailable("budget_unavailable") from error
    return {
        "indices": indices,
        "tokens": tokens,
        "tokenizer": value["tokenizer"],
        "text": SEPARATOR.join(fragments[i] for i in indices),
    }
