"""Compare the same verified development facts with neighbor expansion on and off."""

import argparse
import json
import os
from pathlib import Path

import httpx2

from app.modules.knowledge.retrieval import coverage


def compare(retrieve, cases):
    comparison = []
    for case in cases:
        arms = {}
        for name, neighbors in (("off", False), ("on", True)):
            result = retrieve(case["query"] | {"neighbors": neighbors})
            traces = result["trace"]
            arms[name] = {
                "state": result["state"],
                "stage_trace": traces,
                "metrics": coverage(case["facts"], traces),
                "input_tokens": result["input_tokens"],
                "tokenizer": result["tokenizer"],
                "reranker": result["reranker"],
                "settings": result["settings"],
                "index_settings": result["index_settings"],
                "source_status": [result["keyword_status"], result["vector_status"]],
            }
        left, right = arms["off"], arms["on"]
        for key in ("settings", "index_settings", "tokenizer", "source_status"):
            if left[key] != right[key]:
                raise ValueError(
                    f"{case['id']}: index, model or source status changed between arms"
                )
        if left["state"] not in {"ready", "needs_verification", "budget_exhausted"} or right[
            "state"
        ] not in {
            "ready",
            "needs_verification",
            "budget_exhausted",
        }:
            raise ValueError(f"{case['id']}: evaluation did not produce comparable contexts")
        if left["reranker"]["model"] != right["reranker"]["model"]:
            raise ValueError(f"{case['id']}: reranker changed between arms")
        for channel in ("keyword", "vector", "fused"):
            if left["stage_trace"][channel] != right["stage_trace"][channel]:
                raise ValueError(
                    f"{case['id']}: the initial {channel} snapshot changed between arms"
                )
        before = set(left["metrics"]["stages"]["context"])
        after = set(right["metrics"]["stages"]["context"])
        comparison.append(
            {
                "id": case["id"],
                "query": case["query"],
                "facts": case["facts"],
                "recovered": sorted(after - before),
                "displaced": sorted(before - after),
                "token_delta": right["input_tokens"] - left["input_tokens"],
                **arms,
            }
        )
    return comparison


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("cases", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    with httpx2.Client(base_url=args.base_url, timeout=180, trust_env=False) as client:
        response = client.post(
            "/api/v1/auth/login",
            json={
                "username": os.environ["CXO_EVAL_USER"],
                "password": os.environ["CXO_EVAL_PASSWORD"],
            },
        )
        response.raise_for_status()

        def retrieve(query):
            response = client.post("/api/v1/knowledge/retrieve", json=query)
            response.raise_for_status()
            return response.json()

        results = compare(retrieve, cases)
    args.output.write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Compared {len(results)} development questions: {args.output}")


if __name__ == "__main__":
    main()
