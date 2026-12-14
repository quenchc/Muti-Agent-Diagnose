"""Prepare and validate the offline FR-13 acceptance review. Never sends model requests."""

import argparse
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.m10_b2 import _proposal, _read
from tools.m10_b2_contracts import (
    Review,
    SeedPack,
    resolve,
    validate_distribution,
    validate_grounding,
)
from tools.m10_b2_store import private_path, write_new


def render(rows):
    template = Path(__file__).with_name("m11_review.html").read_text(encoding="utf8")
    payload = json.dumps(rows, ensure_ascii=False).replace("<", r"\u003c")
    return template.replace("__CASES__", payload)


def import_reviews(pack, proposals, records, target):
    target = private_path(target)
    if target.exists():
        raise FileExistsError(target)
    if not isinstance(records, dict) or records.keys() != proposals.keys() or not proposals:
        raise ValueError("The review must cover exactly the acceptance cases")
    target.parent.mkdir(parents=True, exist_ok=True)
    cases = {case.id: case for case in pack.cases if case.split == "acceptance"}
    with TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp) / "verified"
        for key, proposal in proposals.items():
            case = cases[key]
            review = Review.model_validate(records[key])
            reference = resolve(case, proposal, review)
            validate_grounding(case, reference, pack.sources, complete=True)
            write_new(stage / f"{key}.json", review.model_dump(mode="json"))
        stage.rename(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidates", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--decisions", type=Path)
    args = parser.parse_args()
    pack = _read(args.candidates / "seed.json", SeedPack)
    summary = {}
    splits = {
        split: [c for c in pack.cases if c.split == split]
        for split in ("development", "acceptance")
    }
    for split, cases in splits.items():
        validate_distribution(cases, split)
        summary[split] = dict(Counter(c.subject.group for c in cases))
    proposals = {}
    rows = []
    for case in splits["acceptance"]:
        proposal = _proposal(case, pack, args.candidates / "drafts")
        if len(proposal.models) < 2:
            raise ValueError(f"Missing independent drafts: {case.id}")
        proposals[case.id] = proposal
        if args.decisions:
            continue
        rows.append(
            dict(
                id=case.id,
                subject=case.subject.model_dump(mode="json"),
                sources=[dict(id=k, body=pack.sources[k].body) for k in case.sources],
                fields=proposal.model_dump(mode="json")["fields"],
                fingerprint=proposal.fingerprint,
            )
        )
    if args.decisions:
        records = _read(args.decisions, dict[str, dict])
        import_reviews(pack, proposals, records, args.output)
    else:
        path = private_path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf8") as f:
            f.write(render(rows))
    summary["review_fields"] = sum(f.review for p in proposals.values() for f in p.fields.values())
    summary["conflicts"] = sum(f.conflict for p in proposals.values() for f in p.fields.values())
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
