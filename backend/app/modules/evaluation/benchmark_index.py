"""Track benchmark validity using metadata without reference answers."""

import hashlib
import json
from collections import defaultdict

from sqlalchemy import select

from app.modules.evaluation.corpus import own_corpus
from app.modules.evaluation.models import BenchmarkRecheck, BenchmarkRelease, Corpus, CorpusRegion
from app.modules.identity.errors import not_found
from app.modules.resources.models import Document, DocumentVersion


def _hash(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def case_token(release, case_id):
    return _hash([str(release), case_id])


def region_index(session, corpus_id):
    rows = session.execute(
        select(
            CorpusRegion.version_id,
            CorpusRegion.region_id,
            CorpusRegion.text_length,
            CorpusRegion.text_hash,
            Document.project_code,
        )
        .join(DocumentVersion, DocumentVersion.id == CorpusRegion.version_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(CorpusRegion.corpus_id == corpus_id)
    )
    return {
        (str(version), region): (length, text_hash, project)
        for version, region, length, text_hash, project in rows
    }


def _readable_scope_digest(corpus, regions, projects):
    return _hash(
        [
            dict((code, corpus.readable_scope.get(code)) for code in projects),
            sorted(
                (version, region, text_hash)
                for (version, region), (_, text_hash, project) in regions.items()
                if project in projects
            ),
        ]
    )


def watch_for(session, corpus, release, case_id, projects, spans, watch_scope, *, regions=None):
    if regions is None:
        regions = region_index(session, corpus.id)
    token = case_token(release, case_id)
    refs = set()
    for span in spans:
        key = str(span.version_id), span.region_id
        row = regions.get(key)
        if row is None or span.end > row[0] or row[2] not in projects:
            raise ValueError("Gold evidence must belong to the authorized corpus scope")
        refs.add((key[0], _hash([token, *key, row[1]])))
    return {
        "case": token,
        "projects": sorted(set(projects)),
        "references": sorted(refs),
        "scope_digest": _readable_scope_digest(corpus, regions, projects) if watch_scope else None,
    }


def register_release(session, actor_id, release_id, corpus_id, split, manifest_hash, watches):
    own_corpus(session, actor_id, corpus_id)
    session.add(
        BenchmarkRelease(
            id=release_id,
            corpus_id=corpus_id,
            split=split,
            manifest_hash=manifest_hash,
            watches=watches,
        )
    )
    session.flush()


def _owned_release(session, actor_id, release_id):
    release = session.get(BenchmarkRelease, release_id)
    if release is None:
        raise not_found()
    own_corpus(session, actor_id, release.corpus_id)
    return release


def verify_release(session, actor_id, release_id, corpus_id, manifest_hash):
    release = _owned_release(session, actor_id, release_id)
    if release.corpus_id != corpus_id or release.manifest_hash != manifest_hash:
        raise ValueError("Frozen benchmark digest or corpus does not match its registration")


def check_new_corpus(session, corpus):
    releases = session.scalars(
        select(BenchmarkRelease)
        .join(Corpus, Corpus.id == BenchmarkRelease.corpus_id)
        .where(Corpus.actor_id == corpus.actor_id)
    ).all()
    if not releases:
        return
    indexed = region_index(session, corpus.id)
    by_version = defaultdict(list)
    for (version, region), (_, text_hash, _) in indexed.items():
        by_version[version].append((region, text_hash))
    for release in releases:
        for watch in release.watches:
            token = watch["case"]
            reasons = []
            if any(
                fingerprint
                not in {
                    _hash([token, version, region, text_hash])
                    for region, text_hash in by_version[version]
                }
                for version, fingerprint in watch["references"]
            ):
                reasons.append("evidence_changed")
            projects = watch["projects"]
            if not set(projects) <= corpus.readable_scope.keys():
                reasons.append("project_scope_changed")
            expected = watch["scope_digest"]
            if expected is not None and expected != _readable_scope_digest(
                corpus, indexed, projects
            ):
                reasons.append("absence_scope_changed")
            if reasons:
                session.add(
                    BenchmarkRecheck(
                        release_id=release.id,
                        corpus_id=corpus.id,
                        case_token=token,
                        reasons=reasons,
                    )
                )


def recheck_cases(session, actor_id, release_id, corpus_id):
    _owned_release(session, actor_id, release_id)
    own_corpus(session, actor_id, corpus_id)
    rows = session.scalars(
        select(BenchmarkRecheck).where(
            BenchmarkRecheck.release_id == release_id, BenchmarkRecheck.corpus_id == corpus_id
        )
    )
    return {row.case_token: row.reasons for row in rows}
