from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, update

from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.knowledge.index_models import KnowledgeIndex, KnowledgeTerm
from app.modules.knowledge.models import KnowledgeRegion
from app.modules.knowledge.service import get_version, published_scope, require_index_editable
from app.modules.knowledge.tokenizer import normal, surface_matches


def term_view(term):
    return {
        key: getattr(term, key)
        for key in (
            "id",
            "version_id",
            "region_id",
            "system_name",
            "canonical",
            "aliases",
            "quote",
            "quote_start",
            "disabled_at",
        )
    }


def _invalidate(session, version_id):
    session.execute(
        update(KnowledgeIndex)
        .where(KnowledgeIndex.version_id == version_id)
        .values(revision=-1, retry_at=None)
    )


def list_terms(session, actor_id, version_id):
    get_version(session, actor_id, version_id)
    return [
        term_view(term)
        for term in session.scalars(
            select(KnowledgeTerm)
            .where(KnowledgeTerm.version_id == version_id)
            .order_by(KnowledgeTerm.canonical, KnowledgeTerm.id)
        )
    ]


def add_term(session, actor_id, version_id, data):
    source = get_version(session, actor_id, version_id, write=True)
    if not source.version.system_code:
        raise invalid_input("请为来源资料指定适用系统后再登记术语")
    region = session.get(KnowledgeRegion, (version_id, data.region_id))
    if (
        region is None
        or region.published_at is None
        or region.disabled_at is not None
        or source.state.current_version_no != source.original.version_no
    ):
        raise not_found()

    canonical, system_name, quote = (
        data.canonical.strip(),
        data.system_name.strip(),
        data.quote.strip(),
    )
    aliases = list(dict.fromkeys(alias.strip() for alias in data.aliases))
    if not all((canonical, system_name, quote, *aliases)) or any(
        "\x00" in value for value in (canonical, system_name, quote, *aliases)
    ):
        raise invalid_input("请填写术语、别名、适用系统和原文摘录")
    if not any(surface_matches(quote, value) for value in (canonical, *aliases)):
        raise invalid_input("摘录应包含术语或一个已核实的别名")
    text = region.verification["text"] or region.source["text"]
    position = data.quote_start if data.quote_start is not None else text.find(quote)
    if position < 0 or text[position : position + len(quote)] != quote:
        raise invalid_input("摘录与已发布的来源条款不符")
    if data.quote_start is None and text.find(quote, position + 1) != -1:
        raise invalid_input("摘录在该条款中有多处，请扩大摘录或指定起始位置")

    entry_key = normal(canonical)
    surfaces = {normal(value) for value in (canonical, *aliases)}
    comparable = published_scope(actor_id).subquery()
    existing_terms = (
        select(KnowledgeTerm)
        .join(
            comparable,
            (comparable.c.version_id == KnowledgeTerm.version_id)
            & (comparable.c.id == KnowledgeTerm.region_id),
        )
        .where(
            comparable.c.project_code == source.document.project_code,
            comparable.c.system_code == source.version.system_code,
            KnowledgeTerm.disabled_at.is_(None),
            KnowledgeTerm.entry_key != entry_key,
        )
    )
    for other in session.scalars(existing_terms):
        if surfaces.intersection(normal(value) for value in (other.canonical, *other.aliases)):
            raise IdentityError(
                "knowledge_term_conflict", "同一项目和系统中已有含义冲突的词条", 409
            )
    existing = session.scalar(
        select(KnowledgeTerm.id).where(
            KnowledgeTerm.version_id == version_id,
            KnowledgeTerm.region_id == region.id,
            KnowledgeTerm.entry_key == entry_key,
            KnowledgeTerm.disabled_at.is_(None),
        )
    )
    if existing is not None:
        raise IdentityError("knowledge_term_exists", "该来源已登记此术语", 409)
    require_index_editable(session, version_id)
    term = KnowledgeTerm(
        version_id=version_id,
        region_id=region.id,
        system_name=system_name,
        canonical=canonical,
        aliases=aliases,
        quote=quote,
        quote_start=position,
        entry_key=entry_key,
    )
    session.add(term)
    session.flush()
    _invalidate(session, version_id)
    record(session, actor_id, "knowledge.term.add", "knowledge_term", term.id, "核实企业术语及出处")
    return term_view(term)


def disable_term(session, actor_id, version_id, term_id):
    get_version(session, actor_id, version_id, write=True)
    term = session.get(KnowledgeTerm, term_id)
    if term is None or term.version_id != version_id:
        raise not_found()
    if term.disabled_at is None:
        term.disabled_at = datetime.now(UTC)
        _invalidate(session, version_id)
        record(
            session, actor_id, "knowledge.term.disable", "knowledge_term", term.id, "停用企业术语"
        )


@dataclass
class Resolution:
    system_code: str | None
    projects: tuple[str, ...]
    expansions: dict[tuple[str, str], set[str]]
    options: list[dict]


def resolve(
    session,
    actor_id,
    query,
    *,
    projects=(),
    system_code=None,
    context_system_code=None,
    context_project_code=None,
    corpus_id=None,
):
    scope = published_scope(actor_id, corpus_id=corpus_id)
    if projects:
        scope = scope.where(scope.selected_columns.project_code.in_(projects))
    sources = scope.subquery()
    rows = list(
        session.execute(
            select(KnowledgeTerm, sources.c.project_code, sources.c.system_code)
            .join(
                sources,
                (sources.c.version_id == KnowledgeTerm.version_id)
                & (sources.c.id == KnowledgeTerm.region_id),
            )
            .where(sources.c.system_code.is_not(None), KnowledgeTerm.disabled_at.is_(None))
        )
    )
    visible = set(
        session.execute(
            select(sources.c.project_code, sources.c.system_code)
            .where(sources.c.system_code.is_not(None))
            .distinct()
        ).tuples()
    )
    mentioned = {(project, code) for project, code in visible if surface_matches(query, code)}
    mentioned.update(
        (project, code) for term, project, code in rows if surface_matches(query, term.system_name)
    )
    projects = tuple(projects)
    if system_code:
        selected = normal(system_code)
    elif len(mentioned) == 1:
        project, selected = next(iter(mentioned))
        projects = (project,)
    elif not mentioned and context_system_code:
        context = normal(context_system_code)
        selected = None
        if context_project_code is None:
            selected = context
        elif (context_project_code, context) in visible:
            selected, projects = context, (context_project_code,)
    else:
        selected = None
    recognized = defaultdict(list)
    for term, project, code in rows:
        if (selected is not None and code != selected) or (projects and project not in projects):
            continue
        for value in {normal(value) for value in (term.canonical, *term.aliases)}:
            if surface_matches(query, value):
                recognized[value].append((term, project, code))

    options = {}
    for alias, entries in sorted(recognized.items()):
        meanings = {term.entry_key for term, _, _ in entries}
        if len(meanings) > 1:
            for term, project, code in entries:
                surface = next(
                    value for value in (term.canonical, *term.aliases) if normal(value) == alias
                )
                options[(alias, project, code, term.entry_key)] = {
                    "term": surface,
                    "project_code": project,
                    "system_code": code,
                    "system_name": term.system_name,
                    "meaning": term.canonical,
                }
    expansions = defaultdict(set)
    for entries in recognized.values():
        for term, project, code in entries:
            expansions[(project, code)].update((term.canonical, *term.aliases))
    return Resolution(
        selected, projects, dict(expansions), [options[key] for key in sorted(options)]
    )
