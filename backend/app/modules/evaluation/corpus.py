from collections import defaultdict
from contextlib import contextmanager

from sqlalchemy import func, insert, literal, select

from app.database import session_scope
from app.modules.evaluation.models import Corpus, CorpusRegion
from app.modules.identity.access import has_permission, project_scope, readable_fields
from app.modules.identity.errors import IdentityError, not_found
from app.modules.knowledge.index_models import KnowledgeTerm
from app.modules.knowledge.models import KnowledgeVersion
from app.modules.knowledge.service import evaluation_index_lock, published_scope
from app.modules.resources.models import Document, DocumentVersion


def digest(text):
    return func.encode(func.sha256(func.convert_to(text, "UTF8")), "hex")


def _active_terms(session, corpus_id, projects):
    rows = session.execute(
        select(Document.project_code, KnowledgeTerm.id)
        .select_from(CorpusRegion)
        .join(DocumentVersion, DocumentVersion.id == CorpusRegion.version_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .join(
            KnowledgeTerm,
            (KnowledgeTerm.version_id == CorpusRegion.version_id)
            & (KnowledgeTerm.region_id == CorpusRegion.region_id),
        )
        .where(
            CorpusRegion.corpus_id == corpus_id,
            Document.project_code.in_(projects),
            KnowledgeTerm.disabled_at.is_(None),
        )
        .order_by(KnowledgeTerm.id)
    )
    terms = defaultdict(list)
    for project, term in rows:
        terms[project].append(str(term))
    return dict(terms)


def create_corpus(session, actor_id):
    if not has_permission(session, actor_id, "start_evaluation"):
        raise not_found()
    grants = {
        project: {"access": access, "fields": sorted(readable_fields(session, actor_id, project))}
        for project, access in session.execute(project_scope(actor_id))
    }
    corpus = Corpus(actor_id=actor_id, readable_scope=grants)
    session.add(corpus)
    session.flush()
    source = published_scope(actor_id).subquery()
    session.execute(
        insert(CorpusRegion).from_select(
            ["corpus_id", "version_id", "region_id", "revision", "text_length", "text_hash"],
            select(
                literal(corpus.id),
                source.c.version_id,
                source.c.id,
                KnowledgeVersion.revision,
                func.char_length(source.c.text),
                digest(source.c.text),
            )
            .join(KnowledgeVersion, KnowledgeVersion.id == source.c.version_id)
            .where(source.c.text.is_not(None), source.c.project_code.in_(grants)),
        )
    )
    terms = _active_terms(session, corpus.id, grants)
    corpus.readable_scope = {
        project: scope | {"term_ids": terms.get(project, [])} for project, scope in grants.items()
    }
    from app.modules.evaluation.benchmark_index import check_new_corpus

    check_new_corpus(session, corpus)
    return corpus


def own_corpus(session, actor_id, corpus_id):
    corpus = session.get(Corpus, corpus_id)
    if (
        corpus is None
        or corpus.actor_id != actor_id
        or not has_permission(session, actor_id, "start_evaluation")
    ):
        raise not_found()
    return corpus


def lengths(session, actor_id, corpus_id):
    own_corpus(session, actor_id, corpus_id)
    return {
        (row.version_id, row.region_id): row.text_length
        for row in session.scalars(select(CorpusRegion).where(CorpusRegion.corpus_id == corpus_id))
    }


def require_replayable(session, actor_id, corpus_id, projects=()):
    corpus = own_corpus(session, actor_id, corpus_id)
    return require_materials(session, actor_id, corpus, projects, replay=True)


def require_materials(session, actor_id, corpus, projects, *, replay=False):
    corpus_id = corpus.id
    frozen = set(corpus.readable_scope)
    requested = set(projects) if projects else frozen
    scope = published_scope(
        actor_id, current=False, corpus_id=corpus_id if replay else None
    ).subquery()
    missing = (
        select(1)
        .select_from(CorpusRegion)
        .join(DocumentVersion, DocumentVersion.id == CorpusRegion.version_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .outerjoin(
            scope,
            (scope.c.version_id == CorpusRegion.version_id)
            & (scope.c.id == CorpusRegion.region_id)
            & (digest(scope.c.text) == CorpusRegion.text_hash),
        )
        .where(
            CorpusRegion.corpus_id == corpus_id,
            Document.project_code.in_(requested),
            scope.c.id.is_(None),
        )
        .limit(1)
    )
    live_projects = set(session.scalars(project_scope(actor_id)))
    if not requested <= frozen & live_projects or session.scalar(missing):
        raise IdentityError("evaluation_corpus_changed", "评测快照的资料或读取权限已变化", 409)
    if not replay:
        return corpus
    terms = _active_terms(session, corpus_id, requested)
    if any(
        terms.get(project, []) != corpus.readable_scope[project].get("term_ids", [])
        for project in requested
    ):
        raise IdentityError("evaluation_corpus_changed", "评测快照的术语索引已变化", 409)
    return corpus


@contextmanager
def acceptance_window(actor_id, corpus_id):
    """Protect captured index revisions during an independent acceptance run."""
    with session_scope() as session:
        own_corpus(session, actor_id, corpus_id)
        versions = session.scalars(
            select(CorpusRegion.version_id)
            .where(CorpusRegion.corpus_id == corpus_id)
            .distinct()
            .order_by(CorpusRegion.version_id)
        ).all()
        for version in versions:
            key = evaluation_index_lock(version)
            session.execute(select(func.pg_advisory_xact_lock_shared(key)))
        require_replayable(session, actor_id, corpus_id)
        yield
