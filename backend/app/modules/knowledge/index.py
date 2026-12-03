import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4, uuid5

from sqlalchemy import Text, case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.database import get_engine, session_scope
from app.modules.knowledge.chunking import split_version
from app.modules.knowledge.index_models import (
    INDEX_SETTINGS,
    KnowledgeChunk,
    KnowledgeIndex,
    KnowledgeTerm,
    Vector,
)
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeRegion, KnowledgeVersion
from app.modules.knowledge.service import live_sources
from app.modules.knowledge.tokenizer import lexemes
from app.modules.knowledge.vectors import VectorUnavailable, embed, vector_value
from app.modules.operations.schema import LOCK_KEY
from app.modules.resources.models import DocumentVersion

INDEX_LOCK = 403
BACKOFF = timedelta(seconds=30)
logger = logging.getLogger(__name__)


def _pending_version(session):
    any_published = (
        select(1)
        .where(
            KnowledgeRegion.version_id == KnowledgeVersion.id,
            KnowledgeRegion.published_at.is_not(None),
            KnowledgeRegion.disabled_at.is_(None),
        )
        .exists()
    )
    return session.scalar(
        select(KnowledgeVersion)
        .join(DocumentVersion, DocumentVersion.id == KnowledgeVersion.id)
        .join(
            KnowledgeDocument,
            (KnowledgeDocument.id == DocumentVersion.document_id)
            & (KnowledgeDocument.current_version_no == DocumentVersion.version_no),
        )
        .outerjoin(KnowledgeIndex, KnowledgeIndex.version_id == KnowledgeVersion.id)
        .where(
            or_(any_published, KnowledgeIndex.version_id.is_not(None)),
            or_(KnowledgeIndex.retry_at.is_(None), KnowledgeIndex.retry_at <= func.now()),
            or_(
                KnowledgeIndex.revision.is_(None),
                KnowledgeIndex.revision != KnowledgeVersion.revision,
                KnowledgeIndex.settings != INDEX_SETTINGS,
            ),
        )
        .order_by(KnowledgeVersion.imported_at, KnowledgeVersion.id)
        .limit(1)
        .with_for_update(of=KnowledgeVersion, skip_locked=True)
    )


def _prepare(session):
    version = _pending_version(session)
    if version is None:
        return False
    version_id = version.id
    try:
        with session.begin_nested():
            _prepare_version(session, version)
    except Exception as error:
        logger.warning("Knowledge indexing delayed for %s (%s)", version_id, type(error).__name__)
        retry_at = datetime.now(UTC) + BACKOFF
        statement = insert(KnowledgeIndex).values(
            version_id=version_id,
            revision=-1,
            settings=INDEX_SETTINGS,
            retry_at=retry_at,
        )
        session.execute(
            statement.on_conflict_do_update(
                index_elements=[KnowledgeIndex.version_id],
                set_={"retry_at": retry_at},
            )
        )
    return True


def _prepare_version(session, version):
    rows = [
        dict(row)
        for row in session.execute(
            live_sources()
            .add_columns(KnowledgeRegion.source)
            .where(KnowledgeVersion.id == version.id)
            .order_by(KnowledgeRegion.position)
        ).mappings()
    ]
    chunks = split_version(rows)
    current_ids = set(chunks)
    glossary = sorted(
        {
            value
            for term in session.scalars(
                select(KnowledgeTerm).where(
                    KnowledgeTerm.version_id == version.id,
                    KnowledgeTerm.disabled_at.is_(None),
                )
            )
            if term.region_id in current_ids
            for value in (term.canonical, *term.aliases)
        }
    )
    generation = uuid4()
    batch = []
    for region in rows:
        for position, part in enumerate(chunks[region["id"]]):
            batch.append(
                {
                    "id": uuid5(version.id, f"{region['id']}:{position}"),
                    "version_id": version.id,
                    "region_id": region["id"],
                    "position": position,
                    "text": part.text,
                    "locator": {
                        "start": part.start,
                        "end": part.end,
                        "pages": part.pages,
                        "locations": part.locations,
                        "headings": part.headings,
                        "section": part.section,
                        "structured": part.structured,
                        "precise": part.precise,
                    },
                    "terms": " ".join(
                        lexemes("\n".join((*part.headings, part.text)), extra=glossary)
                    ),
                    "generation": generation,
                }
            )
            if len(batch) == 200:
                _upsert(session, batch)
                batch.clear()
    if batch:
        _upsert(session, batch)
    session.execute(
        delete(KnowledgeChunk).where(
            KnowledgeChunk.version_id == version.id,
            KnowledgeChunk.generation != generation,
        )
    )
    state = insert(KnowledgeIndex).values(
        version_id=version.id, revision=version.revision, settings=INDEX_SETTINGS
    )
    session.execute(
        state.on_conflict_do_update(
            index_elements=[KnowledgeIndex.version_id],
            set_={
                "revision": state.excluded.revision,
                "settings": state.excluded.settings,
                "retry_at": None,
            },
        )
    )


def _upsert(session, batch):
    statement = insert(KnowledgeChunk)
    incoming = statement.excluded
    unchanged = KnowledgeChunk.text == incoming.text
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[KnowledgeChunk.id],
            set_={
                "text": incoming.text,
                "locator": incoming.locator,
                "terms": incoming.terms,
                "generation": incoming.generation,
                "embedding": case((unchanged, KnowledgeChunk.embedding)),
                "retry_at": case((unchanged, KnowledgeChunk.retry_at)),
            },
        ),
        batch,
    )


def _pending_vectors(session):
    sources = live_sources().subquery()
    return session.execute(
        select(KnowledgeChunk.id, KnowledgeChunk.text)
        .join(
            sources,
            (sources.c.version_id == KnowledgeChunk.version_id)
            & (sources.c.id == KnowledgeChunk.region_id),
        )
        .where(
            KnowledgeChunk.embedding.is_(None),
            or_(
                KnowledgeChunk.retry_at.is_(None),
                KnowledgeChunk.retry_at <= func.now(),
            ),
        )
        .order_by(KnowledgeChunk.retry_at.asc().nulls_first(), KnowledgeChunk.id)
        .limit(8)
    ).all()


def run_pending():
    engine = get_engine()
    with engine.begin() as lock:
        if not lock.exec_driver_sql(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", (LOCK_KEY, INDEX_LOCK)
        ).scalar_one():
            return
        for _ in range(4):
            with session_scope(engine) as session:
                if not _prepare(session):
                    break
        with session_scope(engine) as session:
            pending = _pending_vectors(session)
        if not pending:
            return
        try:
            vectors = [vector_value(value) for value in embed([row.text for row in pending])]
        except VectorUnavailable as error:
            logger.warning("Knowledge embeddings delayed (%s)", type(error).__name__)
            with session_scope(engine) as session:
                session.execute(
                    update(KnowledgeChunk)
                    .where(
                        KnowledgeChunk.id.in_([row.id for row in pending]),
                        KnowledgeChunk.embedding.is_(None),
                    )
                    .values(retry_at=datetime.now(UTC) + BACKOFF)
                )
            return
        with session_scope(engine) as session:
            for row, vector in zip(pending, vectors, strict=True):
                session.execute(
                    update(KnowledgeChunk)
                    .where(
                        KnowledgeChunk.id == row.id,
                        KnowledgeChunk.text == row.text,
                    )
                    .values(embedding=cast(cast(vector, Text), Vector()), retry_at=None)
                )
