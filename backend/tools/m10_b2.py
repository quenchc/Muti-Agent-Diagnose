"""Author, review and freeze host-only evaluation benchmarks."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy.exc import SQLAlchemyError

from app.database import session_scope
from app.modules.evaluation.benchmark_index import case_token, recheck_cases, verify_release
from app.modules.evaluation.corpus import create_corpus
from app.modules.identity.errors import IdentityError
from tools.m10_b2_contracts import (
    Draft,
    Reference,
    Review,
    SeedPack,
    merge,
    resolve,
    validate_grounding,
)
from tools.m10_b2_drafting import Provider, authoring_hash, generate_drafts
from tools.m10_b2_seed import generate
from tools.m10_b2_store import (
    create_release,
    load_subjects,
    private_path,
    read_manifest,
    registered_inputs,
    write_new,
)


def _read(path, annotation):
    return TypeAdapter(annotation).validate_json(private_path(path).read_bytes())


def _case(pack, identifier):
    for candidate in pack.cases:
        if candidate.id == identifier:
            return candidate
    raise ValueError(f"Unknown case: {identifier}")


def _proposal(case, pack, drafts):
    path = private_path(drafts / f"{case.id}.json") if drafts else None
    alternatives = _read(path, list[Draft]) if path and path.exists() else []
    for row in alternatives:
        validate_grounding(case, row.reference, pack.sources)
    return merge(case, alternatives, seed_hash=authoring_hash(case, pack.sources))


def export_sources(pack, split, destination):
    root = private_path(destination)
    if root.exists():
        raise FileExistsError(root)
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    keys = {key for case in pack.cases if case.split == split for key in case.sources}
    with TemporaryDirectory(dir=root.parent, prefix=".benchmark-material-") as temp:
        material = Path(temp) / "material"
        material.mkdir(mode=0o700)
        manifest = []
        for key in sorted(keys):
            source = pack.sources[key]
            filename = f"{source.id}.md"
            with (material / filename).open("xb") as output:
                output.write(source.body.encode())
            manifest.append(
                {
                    "source_id": key,
                    "project": source.project,
                    "file": filename,
                    "sha256": source.sha256,
                    "system_code": source.system_code,
                    "capability_statements": [
                        {
                            "topic": "capability",
                            "fact_key": condition,
                            "source_kind": "capability",
                            "value": "supported" if source.language == "en" else "支持",
                            "quote": quote,
                            "reviewed": True,
                            "valid_from": "2026-01-01",
                        }
                        for condition, quote in source.capability.items()
                    ],
                }
            )
        write_new(material / "import-manifest.json", manifest)
        write_new(material / "source-map.template.json", dict.fromkeys(sorted(keys)))
        material.rename(root)
    return root


def _freeze(args, pack):
    cases = [case for case in pack.cases if case.split == args.split]
    canonical = generate()
    generated_cases = {case.id: case for case in canonical.cases}
    for case in cases:
        if case.generated == Reference():
            continue
        original = generated_cases.get(case.id)
        if original != case or any(
            pack.sources[key] != canonical.sources[key] for key in case.sources
        ):
            raise ValueError(f"Generated reference differs from the canonical source: {case.id}")
    proposals = {case.id: _proposal(case, pack, args.drafts) for case in cases}
    reviews = {}
    for case in cases:
        path = private_path(args.reviews / f"{case.id}.json")
        if path.exists():
            reviews[case.id] = _read(path, Review)
    source_map = _read(args.source_map, dict[str, UUID])
    with session_scope() as session:
        return create_release(
            session,
            args.actor,
            args.corpus,
            args.output,
            cases,
            pack.sources,
            proposals,
            reviews,
            source_map,
        ).model_dump(mode="json")


def _dispatch(args):
    action = args.action
    if action == "seed":
        return write_new(args.output, generate().model_dump(mode="json"))
    if action == "snapshot":
        with session_scope() as session:
            corpus = create_corpus(session, args.actor)
            return {"corpus_id": str(corpus.id)}
    if action in {"export-inputs", "recheck"}:
        with session_scope() as session:
            if action == "export-inputs":
                packet = registered_inputs(session, args.actor, args.release)
                return write_new(args.output, packet.model_dump(mode="json"), private=False)
            manifest = read_manifest(args.release)
            verify_release(
                session, args.actor, manifest.release_id, manifest.corpus_id, manifest.manifest_hash
            )
            subjects = load_subjects(args.release, manifest.manifest_hash)
            affected = recheck_cases(session, args.actor, manifest.release_id, args.corpus)
            return {
                "release_id": str(manifest.release_id),
                "corpus_id": str(args.corpus),
                "needs_review": {
                    row.id: affected[token]
                    for row in subjects.cases
                    if (token := case_token(manifest.release_id, row.id)) in affected
                },
            }
    pack = _read(args.seed, SeedPack)
    if action == "material":
        return export_sources(pack, args.split, args.output)
    if action == "freeze":
        return _freeze(args, pack)
    case = _case(pack, args.case)
    if action == "draft":
        providers = _read(args.providers, list[Provider])
        drafts = generate_drafts(case, pack.sources, providers)
        return write_new(
            args.output / f"{case.id}.json", [draft.model_dump(mode="json") for draft in drafts]
        )
    proposal = _proposal(case, pack, args.drafts)
    if action == "review-template":
        suggestions = {key: field.value for key, field in proposal.fields.items() if field.review}
        return write_new(
            args.output,
            {
                "proposal": proposal.model_dump(mode="json"),
                "review": {
                    "proposal_hash": proposal.fingerprint,
                    "reviewer": "",
                    "decisions": suggestions,
                    "note": "",
                },
            },
        )
    review = _read(args.decision, Review)
    reference = resolve(case, proposal, review)
    validate_grounding(case, reference, pack.sources, complete=True)
    return write_new(args.output / f"{case.id}.json", review.model_dump(mode="json"))


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in (
        "seed",
        "material",
        "draft",
        "review-template",
        "record-review",
        "snapshot",
        "freeze",
        "export-inputs",
        "recheck",
    ):
        action = actions.add_parser(name)
        if name not in {"seed", "snapshot", "export-inputs", "recheck"}:
            action.add_argument("--seed", type=Path, required=True)
        if name not in {"snapshot", "recheck"}:
            action.add_argument("--output", type=Path, required=True)
        if name in {"draft", "review-template", "record-review"}:
            action.add_argument("--case", required=True)
        if name in {"snapshot", "freeze", "export-inputs", "recheck"}:
            action.add_argument("--actor", type=UUID, required=True)
        if name in {"freeze", "recheck"}:
            action.add_argument("--corpus", type=UUID, required=True)
        if name in {"material", "freeze"}:
            action.add_argument("--split", choices=["development", "acceptance"], required=True)
        if name == "draft":
            action.add_argument("--providers", type=Path, required=True)
        if name in {"review-template", "record-review", "freeze"}:
            action.add_argument("--drafts", type=Path)
        if name == "record-review":
            action.add_argument("--decision", type=Path, required=True)
        if name == "freeze":
            action.add_argument("--reviews", type=Path, required=True)
            action.add_argument("--source-map", type=Path, required=True)
        if name in {"export-inputs", "recheck"}:
            action.add_argument("--release", type=Path, required=True)
    return parser


def main():
    parser = _parser()
    try:
        outcome = _dispatch(parser.parse_args())
    except (OSError, IdentityError, ValueError) as exc:
        parser.exit(1, f"M10-B2: {exc}\n")
    except SQLAlchemyError:
        parser.exit(1, "M10-B2: benchmark database operation failed\n")
    print(json.dumps(outcome, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
