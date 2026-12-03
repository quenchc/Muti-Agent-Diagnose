import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.modules.models.context_budget import (
    MAX_CANDIDATES,
    MAX_SEGMENTS,
    MAX_TOKENS,
    load_context_budget,
)
from app.modules.models.local_inference import InvalidModelInput, load_embeddings, load_reranker
from app.modules.models.local_parse import KNOWLEDGE_PDF_BYTES, MAX_PDF_BYTES, load_pdf_parser
from app.modules.models.local_queue import InferenceQueue, QueueFull
from app.modules.models.review import review_regions

logger = logging.getLogger(__name__)
Text = Annotated[str, Field(min_length=1, max_length=32_768)]
Batch = Annotated[list[Text], Field(min_length=1, max_length=16)]
TokenCeiling = Annotated[int, Field(ge=1, le=8192)]


class EmbeddingRequest(BaseModel):
    texts: Batch
    max_tokens: TokenCeiling = 512


class RerankRequest(BaseModel):
    query: Text
    passages: Batch
    max_tokens: TokenCeiling = 512


class ContextBudgetRequest(BaseModel):
    fragments: Annotated[list[Text], Field(min_length=1, max_length=MAX_CANDIDATES)]
    max_segments: Annotated[int, Field(ge=1, le=MAX_SEGMENTS)] = MAX_SEGMENTS
    max_tokens: Annotated[int, Field(ge=1, le=MAX_TOKENS)] = MAX_TOKENS


class ReviewRequest(BaseModel):
    regions: list[dict]
    corrections: dict[str, str]
    dependencies: dict[str, list[str]] = Field(default_factory=dict)


@asynccontextmanager
async def lifespan(_app):
    queues = {
        "embeddings": InferenceQueue("embeddings", load_embeddings),
        "rerank": InferenceQueue("rerank", load_reranker),
        "context_budget": InferenceQueue("context-budget", load_context_budget),
        "parse": InferenceQueue("parse", lambda: _parse_job(load_pdf_parser()), capacity=3),
    }
    try:
        yield {"model_queues": queues}
    finally:
        for queue in queues.values():
            queue.close()


router = APIRouter(prefix="/v1", lifespan=lifespan)


async def _run(request: Request, name: str, *args):
    try:
        return asdict(await request.state.model_queues[name].submit(*args))
    except QueueFull:
        raise HTTPException(429, f"{name} queue is full") from None
    except InvalidModelInput as error:
        raise HTTPException(422, str(error)) from None
    except Exception as error:
        if name == "parse":
            logger.warning("Local parsing failed (%s)", type(error).__name__)
        else:
            logger.exception("Local %s operation failed", name)
        raise HTTPException(503, f"{name} operation unavailable") from None


@router.get("/queues")
def queue_stats(request: Request):
    return {name: queue.stats() for name, queue in request.state.model_queues.items()}


@router.post("/embeddings")
async def embeddings(data: EmbeddingRequest, request: Request):
    return await _run(request, "embeddings", data.texts, data.max_tokens)


@router.post("/rerank")
async def rerank(data: RerankRequest, request: Request):
    return await _run(request, "rerank", data.query, data.passages, data.max_tokens)


@router.post("/context-budget")
async def context_budget(data: ContextBudgetRequest, request: Request):
    return await _run(request, "context_budget", data.fragments, data.max_segments, data.max_tokens)


def _parse_job(parse):
    def run(payload, options):
        return parse(payload, **options)

    return run


async def _read_visual(request, limit):
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > limit:
            raise HTTPException(413, f"File exceeds the {limit // (1024**2)} MiB limit")
        payload.extend(chunk)
    return bytes(payload)


@router.post("/parse")
async def parse(request: Request):
    if request.headers.get("content-type", "").split(";")[0] != "application/pdf":
        raise HTTPException(415, "Expected application/pdf")
    return await _run(request, "parse", await _read_visual(request, MAX_PDF_BYTES), {})


@router.post("/parse/knowledge")
async def parse_knowledge(request: Request):
    media_type = request.headers.get("content-type", "").split(";", 1)[0]
    if media_type not in {"application/pdf", "image/png", "image/jpeg"}:
        raise HTTPException(415, "Expected PDF, PNG or JPG")
    limit = KNOWLEDGE_PDF_BYTES if media_type == "application/pdf" else MAX_PDF_BYTES
    options = {"knowledge": True, "media_type": media_type}
    return await _run(request, "parse", await _read_visual(request, limit), options)


@router.post("/review")
def review(data: ReviewRequest):
    try:
        return review_regions(data.regions, data.corrections, data.dependencies)
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "Invalid region or correction data") from None
