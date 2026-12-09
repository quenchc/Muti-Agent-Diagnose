import json
import os

import httpx2
from psycopg import Error as DatabaseError

from app.modules.knowledge.index_models import DIMENSIONS
from app.modules.operations.recovery_state import model_available


class VectorUnavailable(RuntimeError):
    pass


def vector_value(values):
    if (
        not isinstance(values, list)
        or len(values) != DIMENSIONS
        or any(
            type(value) not in (int, float) or not -1.00001 <= value <= 1.00001 for value in values
        )
        or not any(values)
    ):
        raise VectorUnavailable("Invalid embedding vector")
    return json.dumps(values, separators=(",", ":"))


def embed(texts):
    base = os.environ.get("CXO_MODEL_SERVICE_URL", "http://model-svc:8001").rstrip("/")
    try:
        if not model_available("embedding"):
            raise VectorUnavailable("Recovered embedding weights must pass checksum verification")
        # CPU embedding can take longer on the first request while BGE-M3 loads.
        with httpx2.Client(timeout=httpx2.Timeout(90, connect=3), trust_env=False) as client:
            response = client.post(
                f"{base}/v1/embeddings", json={"texts": texts, "max_tokens": 8192}
            )
            response.raise_for_status()
            vectors = response.json()["value"]
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise ValueError("Embedding service returned the wrong batch size")
        for vector in vectors:
            vector_value(vector)
        return vectors
    except (httpx2.HTTPError, DatabaseError, KeyError, ValueError, TypeError) as error:
        raise VectorUnavailable("BGE-M3 embeddings are temporarily unavailable") from error
