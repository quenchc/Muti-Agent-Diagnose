"""Freeze reviewed references on the host and expose a subject-input projection."""

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from pydantic import Field, TypeAdapter
from sqlalchemy import select

from app.modules.evaluation.benchmark_index import (
    region_index,
    register_release,
    verify_release,
    watch_for,
)
from app.modules.evaluation.contracts import Record, Span
from app.modules.evaluation.corpus import require_replayable
from app.modules.knowledge import source_selection
from app.modules.knowledge.models import KnowledgeRegion
from app.modules.knowledge.service import published_scope
from app.modules.knowledge.source_api import Fact
from app.modules.resources.models import DocumentVersion
from tools.m03_b1 import DEFAULT_COMPOSE_DATA
from tools.m10_b2_contracts import (
    Reference,
    Review,
    Split,
    Subject,
    digest,
    json_bytes,
    resolve,
    validate_distribution,
    validate_grounding,
)

BACKEND = Path(__file__).resolve().parents[1]


def private_path(path):
    target = Path(path).resolve()
    project = BACKEND.parent
    blocked = (
        BACKEND,
        project / "frontend",
        project / "deploy",
        project / ".runtime/data",
        project / ".runtime/logs",
        DEFAULT_COMPOSE_DATA,
        Path("/srv/cxo-diag"),
        Path("/var/lib/cxo-diag"),
    )
    env = (
        "CXO_DATA_DIR",
        "CXO_DATA_PATH",
        "CXO_RUN_LOG_DIR",
        "CXO_BACKUP_DIR",
        "CXO_RESTORE_DIR",
        "CXO_MODEL_CACHE",
        "CXO_TECH_LOG_DIR",
    )
    roots = (*blocked, *(Path(os.environ[key]) for key in env if os.environ.get(key)))
    if any(target.is_relative_to(root.resolve()) for root in roots):
        raise ValueError("Benchmark files must stay outside deployed code and data mounts")
    return target


def write_new(path, value, *, private=True):
    target = private_path(path) if private else Path(path).resolve()
    if private:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output:
        output.write(json_bytes(value))
    return target


class InputPacket(Record):
    release_id: UUID
    corpus_id: UUID
    cases: list[Subject]


class ReferenceCase(Record):
    case_id: str
    reference: Reference
    spans: dict[str, Span]
    source_hashes: dict[str, str]
    proposal_hash: str
    review: Review | None
    control: str | None = None


class Manifest(Record):
    release_id: UUID
    corpus_id: UUID
    split: Split
    frozen_at: datetime
    subjects_sha256: str
    references_sha256: str
    preview: bool = False
    version: int = Field(default=1, ge=1, le=1)

    @property
    def manifest_hash(self):
        return digest(self.model_dump(mode="json"))


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def bind_evidence(session, actor_id, corpus_id, cases, references, sources, source_map):
    projects = sorted({project for case in cases for project in case.subject.projects})
    corpus = require_replayable(session, actor_id, corpus_id, projects)
    needed = {source for case in cases for source in case.sources}
    if not needed <= source_map.keys():
        raise ValueError("Map each in-scope source to an imported document version")
    version_ids = {source_map[key] for key in needed}
    if len(version_ids) != len(needed):
        raise ValueError("Multiple source IDs cannot be mapped to the same document version")
    published = published_scope(actor_id, corpus_id=corpus_id).subquery()
    rows = session.execute(
        select(
            published.c.version_id,
            published.c.id,
            published.c.text,
            published.c.project_code,
            published.c.system_code,
            DocumentVersion.blob_digest,
            KnowledgeRegion.source["text"].astext.label("parsed_text"),
        )
        .join(DocumentVersion, DocumentVersion.id == published.c.version_id)
        .join(
            KnowledgeRegion,
            (KnowledgeRegion.version_id == published.c.version_id)
            & (KnowledgeRegion.id == published.c.id),
        )
        .where(published.c.version_id.in_(version_ids))
    )
    by_id = {}
    for row in rows:
        by_id.setdefault(row.version_id, []).append(row)
    original_regions = {}
    for version, region in session.execute(
        select(KnowledgeRegion.version_id, KnowledgeRegion.id).where(
            KnowledgeRegion.version_id.in_(version_ids)
        )
    ):
        original_regions.setdefault(version, set()).add(region)
    for key in sorted(needed):
        source = sources[key]
        material = by_id.get(source_map[key], [])
        if (
            not material
            or any(
                row.blob_digest != source.sha256
                or row.project_code != source.project
                or row.system_code != source.system_code
                or row.text != row.parsed_text
                for row in material
            )
            or {row.id for row in material} != original_regions.get(source_map[key])
        ):
            raise ValueError(f"Source version is unpublished, unreadable, or changed: {key}")
        for condition, quote in source.capability.items():
            resolved = source_selection.decide(
                session,
                actor_id,
                Fact(
                    project_code=source.project,
                    system_code=source.system_code,
                    topic="capability",
                    fact_key=condition,
                ),
                corpus.captured_at.date(),
                exact_system=True,
                corpus_id=corpus_id,
            )
            if resolved["state"] != "confirmed" or not any(
                entry["value"] in {"supported", "支持"}
                and entry["source_kind"] == "capability"
                and entry["reviewed"]
                and entry["citation"]["version_id"] == source_map[key]
                and quote in entry["quote_context"]
                for entry in resolved["adopted"]
            ):
                raise ValueError(f"Reviewed capability statement is required: {key}/{condition}")
    snapshot = region_index(session, corpus.id)
    bindings = {}
    for case in cases:
        in_scope = {
            version
            for (version, _), (_, _, project) in snapshot.items()
            if project in case.subject.projects
        }
        if in_scope != {str(source_map[key]) for key in case.sources}:
            raise ValueError(f"Case requires the exact published source set: {case.id}")
        anchors = {}
        for key, gold in references[case.id].evidence.items():
            matches = []
            for row in by_id[source_map[gold.source]]:
                start = row.text.find(gold.excerpt)
                if start >= 0 and row.text.find(gold.excerpt, start + 1) >= 0:
                    raise ValueError(
                        f"Gold excerpt appears more than once in a clause: {case.id}/{key}"
                    )
                if start >= 0:
                    matches.append(
                        Span(
                            version_id=row.version_id,
                            region_id=row.id,
                            start=start,
                            end=start + len(gold.excerpt),
                        )
                    )
            if len(matches) != 1:
                raise ValueError(
                    f"Gold excerpt must identify exactly one published clause: {case.id}/{key}"
                )
            anchors[key] = matches[0]
        bindings[case.id] = anchors
    return corpus, bindings, snapshot


def _validate_controls(cases, references):
    controls = {case.control: case for case in cases if case.control}
    if set(controls) != {"missing", "complete"} or sum(bool(case.control) for case in cases) != 2:
        raise ValueError("Acceptance requires the two paired evidence controls")
    missing, complete = controls["missing"], controls["complete"]
    if (
        missing.subject.prompt != complete.subject.prompt
        or missing.subject.group != "qa"
        or complete.subject.group != "qa"
        or set(missing.subject.projects) & set(complete.subject.projects)
        or references[missing.id].behavior != "insufficient_evidence"
        or references[complete.id].behavior != "answered"
        or any(anchor.required for anchor in references[missing.id].evidence.values())
        or not any(anchor.required for anchor in references[complete.id].evidence.values())
    ):
        raise ValueError("Invalid paired evidence control")


def freeze(
    directory,
    corpus_id,
    cases,
    proposals,
    reviews,
    bindings,
    *,
    preview=False,
    sources=None,
    release_id=None,
):
    root = private_path(directory)
    if root.exists():
        raise FileExistsError(root)
    if not cases or len({case.split for case in cases}) != 1:
        raise ValueError("Freeze one nonempty split at a time")
    split = cases[0].split
    if not preview:
        validate_distribution(cases, split)
        if sources is None:
            raise ValueError("Frozen releases need verified source bindings")
    release_id = release_id or uuid4()
    subjects, private_rows = [], []
    references = {}
    for case in cases:
        proposal, review = proposals[case.id], reviews.get(case.id)
        reference = resolve(case, proposal, review)
        references[case.id] = reference
        spans = bindings.get(case.id, {})
        if not preview:
            validate_grounding(case, reference, sources, complete=True)
            if spans.keys() != reference.evidence.keys():
                raise ValueError(f"Case has unbound evidence: {case.id}")
        subjects.append(case.subject)
        private_rows.append(
            ReferenceCase(
                case_id=case.id,
                reference=reference,
                spans=spans,
                source_hashes={key: sources[key].sha256 for key in case.sources} if sources else {},
                proposal_hash=proposal.fingerprint,
                review=review,
                control=case.control,
            )
        )
    if not preview and split == "acceptance":
        _validate_controls(cases, references)
    packet = InputPacket(release_id=release_id, corpus_id=corpus_id, cases=subjects)
    inputs = json_bytes(packet.model_dump(mode="json"))
    private_data = json_bytes([row.model_dump(mode="json") for row in private_rows])
    manifest = Manifest(
        release_id=release_id,
        corpus_id=corpus_id,
        split=split,
        frozen_at=datetime.now(UTC),
        subjects_sha256=_sha(inputs),
        references_sha256=_sha(private_data),
        preview=preview,
    )
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root.parent, prefix=".benchmark-") as staging:
        bundle = Path(staging) / "release"
        bundle.mkdir(mode=0o700)
        for name, value in (
            ("subjects.json", inputs),
            ("references.json", private_data),
            ("manifest.json", json_bytes(manifest.model_dump(mode="json"))),
        ):
            with os.fdopen(
                os.open(bundle / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
            ) as output:
                output.write(value)
        bundle.rename(root)
    return manifest


def create_release(
    session, actor_id, corpus_id, directory, cases, sources, proposals, reviews, source_map
):
    root = private_path(directory)
    if root.exists():
        raise FileExistsError(root)
    references = {
        case.id: resolve(case, proposals[case.id], reviews.get(case.id)) for case in cases
    }
    for case in cases:
        validate_grounding(case, references[case.id], sources, complete=True)
    corpus, bindings, indexed = bind_evidence(
        session, actor_id, corpus_id, cases, references, sources, source_map
    )
    release_id = uuid4()
    watches = [
        watch_for(
            session,
            corpus,
            release_id,
            case.id,
            case.subject.projects,
            bindings[case.id].values(),
            True,
            regions=indexed,
        )
        for case in cases
    ]
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root.parent, prefix=".benchmark-register-") as staging:
        signed = Path(staging) / "release"
        manifest = freeze(
            signed,
            corpus_id,
            cases,
            proposals,
            reviews,
            bindings,
            sources=sources,
            release_id=release_id,
        )
        register_release(
            session,
            actor_id,
            release_id,
            corpus_id,
            manifest.split,
            manifest.manifest_hash,
            watches,
        )
        signed.rename(root)
        return manifest


def read_manifest(directory):
    return Manifest.model_validate_json((private_path(directory) / "manifest.json").read_bytes())


def _verified_artifact(directory, name, expected_hash):
    artifact = private_path(private_path(directory) / name)
    content = artifact.read_bytes()
    if _sha(content) != expected_hash:
        raise ValueError(f"Invalid checksum for {name}")
    return content


def load_subjects(directory, expected_manifest_hash):
    manifest = read_manifest(directory)
    if manifest.manifest_hash != expected_manifest_hash:
        raise ValueError("Invalid checksum for the release manifest")
    return InputPacket.model_validate_json(
        _verified_artifact(directory, "subjects.json", manifest.subjects_sha256)
    )


def _registered_inputs(session, actor_id, directory, manifest):
    if manifest.preview:
        raise ValueError("A preview cannot be used as a frozen benchmark")
    verify_release(
        session, actor_id, manifest.release_id, manifest.corpus_id, manifest.manifest_hash
    )
    packet = load_subjects(directory, manifest.manifest_hash)
    projects = sorted({project for case in packet.cases for project in case.projects})
    require_replayable(session, actor_id, manifest.corpus_id, projects)
    return packet


def registered_inputs(session, actor_id, directory):
    return _registered_inputs(session, actor_id, directory, read_manifest(directory))


def registered_references(session, actor_id, directory):
    manifest = read_manifest(directory)
    _registered_inputs(session, actor_id, directory, manifest)
    return TypeAdapter(list[ReferenceCase]).validate_json(
        _verified_artifact(directory, "references.json", manifest.references_sha256)
    )
