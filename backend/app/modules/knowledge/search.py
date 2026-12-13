from sqlalchemy import (
    Float,
    Text,
    and_,
    case,
    cast,
    func,
    literal,
    literal_column,
    or_,
    select,
    tuple_,
)

from app.modules.knowledge.index_models import (
    INDEX_SETTINGS,
    TOP_K,
    KnowledgeChunk,
    KnowledgeIndex,
    Vector,
)
from app.modules.knowledge.models import KnowledgeVersion
from app.modules.knowledge.service import published_scope
from app.modules.knowledge.terminology import resolve
from app.modules.knowledge.tokenizer import query_expression
from app.modules.knowledge.vectors import VectorUnavailable, embed, vector_value

SIMPLE = literal_column("'simple'::regconfig")


def _join(sources):
    return and_(
        sources.c.version_id == KnowledgeChunk.version_id, sources.c.id == KnowledgeChunk.region_id
    )


def _candidates(sources, score):
    return (
        select(
            KnowledgeChunk.id,
            KnowledgeChunk.region_id,
            KnowledgeChunk.position,
            KnowledgeChunk.text,
            KnowledgeChunk.locator,
            sources.c.document_id,
            sources.c.version_id,
            sources.c.version_no,
            sources.c.filename,
            sources.c.project_code,
            sources.c.system_code,
            sources.c.label,
            sources.c.index_revision,
            score.label("score"),
        )
        .select_from(KnowledgeChunk)
        .join(sources, _join(sources))
    )


def _keywords(session, sources, query, expansions):
    original = query_expression(query, ())
    if not original:
        return []
    base = func.to_tsquery(SIMPLE, original)
    match = [KnowledgeChunk.tsv.bool_op("@@")(base)]
    ranked = []
    for (project, system), variants in sorted(expansions.items()):
        condition = and_(sources.c.project_code == project, sources.c.system_code == system)
        expanded = func.to_tsquery(SIMPLE, query_expression(query, sorted(variants)))
        match.append(and_(condition, KnowledgeChunk.tsv.bool_op("@@")(expanded)))
        ranked.append((condition, expanded))
    expression = case(*ranked, else_=base) if ranked else base
    score = func.ts_rank_cd(KnowledgeChunk.tsv, expression)
    return [
        dict(row)
        for row in session.execute(
            _candidates(sources, score)
            .where(or_(*match))
            .order_by(score.desc(), KnowledgeChunk.id)
            .limit(TOP_K)
        ).mappings()
    ]


def _vectors(session, sources, vector):
    # Rank the authorized set exactly so a selective ACL does not exhaust an ANN shortlist.
    authorized = (
        select(KnowledgeChunk.id, KnowledgeChunk.embedding)
        .join(sources, _join(sources))
        .where(KnowledgeChunk.embedding.is_not(None))
        .cte("authorized_vectors")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    distance = authorized.c.embedding.op("<=>", return_type=Float())(
        cast(cast(vector, Text), Vector())
    )
    ranked = (
        select(authorized.c.id, distance.label("distance"))
        .order_by(distance, authorized.c.id)
        .limit(TOP_K)
        .subquery()
    )
    query = (
        _candidates(sources, 1.0 - ranked.c.distance)
        .join(ranked, ranked.c.id == KnowledgeChunk.id)
        .order_by(ranked.c.distance, KnowledgeChunk.id)
    )
    return [dict(row) for row in session.execute(query).mappings()]


def _scope(actor_id, projects, system_code, corpus_id=None):
    scope = published_scope(actor_id, corpus_id=corpus_id)
    if projects:
        scope = scope.where(scope.selected_columns.project_code.in_(projects))
    if system_code:
        scope = scope.where(KnowledgeVersion.system_code == system_code)
    return scope.subquery()


def _indexed_sources(sources):
    # A chunk can inherit a heading from another clause. Exclude an old revision until
    # its published hierarchy has been rebuilt, even if the chunk's own clause is active.
    return (
        select(sources, KnowledgeIndex.revision.label("index_revision"))
        .join(KnowledgeVersion, KnowledgeVersion.id == sources.c.version_id)
        .join(
            KnowledgeIndex,
            (KnowledgeIndex.version_id == sources.c.version_id)
            & (KnowledgeIndex.revision == KnowledgeVersion.revision)
            & (KnowledgeIndex.settings == INDEX_SETTINGS),
        )
        .subquery()
    )


def lookup(session, actor_id, projects, system_code, corpus_id=None, *, ids=(), positions=()):
    if not (ids or positions):
        return []
    filters = []
    if ids:
        filters.append(KnowledgeChunk.id.in_(ids))
    if positions:
        filters.append(
            tuple_(
                KnowledgeChunk.version_id, KnowledgeChunk.region_id, KnowledgeChunk.position
            ).in_(positions)
        )
    sources = _indexed_sources(_scope(actor_id, projects, system_code, corpus_id))
    return [
        dict(row)
        for row in session.execute(
            _candidates(sources, literal(None)).where(or_(*filters))
        ).mappings()
    ]


def execute(session, actor_id, data, *, corpus_id=None):
    projects = data.project_codes or data.context_project_codes
    intent = resolve(
        session,
        actor_id,
        data.query,
        projects=projects,
        system_code=data.system_code,
        context_system_code=data.context_system_code,
        context_project_code=data.context_project_code,
        corpus_id=corpus_id,
    )
    result = {
        "state": "candidates",
        "options": intent.options,
        "system_code": intent.system_code,
        "project_codes": intent.projects,
        "keyword": [],
        "vector": [],
        "keyword_status": "not_requested",
        "vector_status": "not_requested",
        "index_settings": INDEX_SETTINGS,
    }
    if intent.options:
        return result | {"state": "needs_clarification"}

    sources = _scope(actor_id, intent.projects, intent.system_code, corpus_id)
    unfinished = session.scalar(
        select(1)
        .select_from(sources)
        .join(KnowledgeVersion, KnowledgeVersion.id == sources.c.version_id)
        .outerjoin(KnowledgeIndex, KnowledgeIndex.version_id == sources.c.version_id)
        .where(
            or_(
                KnowledgeIndex.revision.is_(None),
                KnowledgeIndex.revision != KnowledgeVersion.revision,
                KnowledgeIndex.settings != INDEX_SETTINGS,
            )
        )
        .limit(1)
    )
    sources = _indexed_sources(sources)
    if data.channel != "vector":
        result["keyword"] = _keywords(session, sources, data.query, intent.expansions)
        result["keyword_status"] = "indexing" if unfinished else "ready"
    if data.channel != "keyword":
        vector_pending = unfinished or session.scalar(
            select(1)
            .select_from(KnowledgeChunk)
            .join(sources, _join(sources))
            .where(KnowledgeChunk.embedding.is_(None))
            .limit(1)
        )
        result["vector_status"] = "indexing" if vector_pending else "ready"
        if session.scalar(
            select(1)
            .select_from(KnowledgeChunk)
            .join(sources, _join(sources))
            .where(KnowledgeChunk.embedding.is_not(None))
            .limit(1)
        ):
            try:
                vector = vector_value(embed([data.query])[0])
                result["vector"] = _vectors(session, sources, vector)
            except VectorUnavailable:
                result["vector_status"] = "unavailable"
    return result
