import hashlib
import json
import os
from uuid import UUID

from sqlalchemy import func, select, tuple_

from app.modules.identity.access import project_scope, readable_fields
from app.modules.knowledge import retrieval
from app.modules.knowledge.index_models import INDEX_SETTINGS, KnowledgeChunk, KnowledgeIndex
from app.modules.knowledge.models import KnowledgeVersion
from app.modules.knowledge.service import published_scope
from app.modules.knowledge.terminology import resolve
from app.modules.models.context_budget import TOKENIZER_ID
from app.modules.models.local_inference import BGE, RERANKER


def fingerprint(session, actor_id, query, *, corpus_id=None):
    projects = query.project_codes
    grants = project_scope(actor_id)
    scope = published_scope(actor_id, corpus_id=corpus_id)
    if projects:
        grants = grants.where(grants.selected_columns.project_code.in_(projects))
        scope = scope.where(scope.selected_columns.project_code.in_(projects))
    permissions = [
        (code, access, sorted(readable_fields(session, actor_id, code)))
        for code, access in session.execute(grants.order_by(grants.selected_columns.project_code))
    ]
    sources = scope.subquery()
    rows = session.execute(
        select(
            sources.c.version_id,
            sources.c.id,
            KnowledgeVersion.revision,
            KnowledgeIndex.revision,
            KnowledgeIndex.settings,
            KnowledgeChunk.generation,
            func.count(KnowledgeChunk.id),
            func.count().filter(KnowledgeChunk.embedding.is_not(None)),
        )
        .join(KnowledgeVersion, KnowledgeVersion.id == sources.c.version_id)
        .outerjoin(KnowledgeIndex, KnowledgeIndex.version_id == sources.c.version_id)
        .outerjoin(
            KnowledgeChunk,
            (KnowledgeChunk.version_id == sources.c.version_id)
            & (KnowledgeChunk.region_id == sources.c.id),
        )
        .group_by(
            sources.c.version_id,
            sources.c.id,
            KnowledgeVersion.revision,
            KnowledgeIndex.revision,
            KnowledgeIndex.settings,
            KnowledgeChunk.generation,
        )
        .order_by(sources.c.version_id, sources.c.id, KnowledgeChunk.generation)
    )
    snapshot = (
        query.model_dump(),
        corpus_id,
        permissions,
        [tuple(row) for row in rows],
        INDEX_SETTINGS,
        retrieval.PIPELINE_SETTINGS,
        BGE,
        RERANKER,
        TOKENIZER_ID,
        os.environ.get("CXO_MODEL_SERVICE_URL"),
    )
    encoded = json.dumps(snapshot, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def available_sources(session, actor_id, sources, *, corpus_id=None):
    keys = {(UUID(source["version_id"]), source["region_id"]) for source in sources}
    if not keys:
        return {}
    scope = published_scope(actor_id, current=False, corpus_id=corpus_id).subquery()
    current = {
        (row.version_id, row.id): row.text
        for row in session.execute(
            select(scope.c.version_id, scope.c.id, scope.c.text).where(
                tuple_(scope.c.version_id, scope.c.id).in_(keys)
            )
        )
    }
    return {
        number: source
        for number, source in enumerate(sources, 1)
        if current.get((UUID(source["version_id"]), source["region_id"]), "")[
            source["start"] : source["end"]
        ]
        == source["excerpt"]
    }


def clarification_options(session, actor_id, query, stored, *, corpus_id=None):
    if not stored:
        return []
    options = resolve(
        session,
        actor_id,
        query.query,
        projects=query.project_codes,
        system_code=query.system_code,
        context_system_code=query.context_system_code,
        context_project_code=query.context_project_code,
        corpus_id=corpus_id,
    ).options
    return [option for option in stored if option in options]
