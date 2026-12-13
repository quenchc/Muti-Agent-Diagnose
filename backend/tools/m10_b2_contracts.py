"""Host-only contract for benchmark authoring and confirmation."""

import hashlib
import json
import re
from collections import Counter
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator, model_validator

from app.modules.diagnosis.schemas import Card
from app.modules.evaluation.contracts import Behavior, Benchmark, Group, Record, RunSnapshot
from app.modules.evaluation.scoring import METRICS, na, score

Split = Literal["development", "acceptance"]
Language = Literal["zh", "en"]
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00]+$")]
Scope = Literal["normal", "no_result", "conflict", "insufficient"]
EXPECTED_COUNTS = {
    ("development", "qa"): 120,
    ("acceptance", "qa"): 60,
    ("development", "diagnosis"): 40,
    ("acceptance", "diagnosis"): 30,
}
EXPECTED_CROSS = {"development": 40, "acceptance": 20}


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def digest(value):
    return hashlib.sha256(json_bytes(value)).hexdigest()


class Subject(Record):
    id: Key
    group: Group
    prompt: Annotated[Text, Field(max_length=2_000)]
    projects: Annotated[list[Key], Field(min_length=1, max_length=50)]
    card: Card | None = None

    @model_validator(mode="after")
    def check_shape(self):
        if (self.group == "diagnosis") != (self.card is not None):
            raise ValueError("A diagnosis input needs its confirmed requirement card")
        if self.card and set(self.card.project_codes) != set(self.projects):
            raise ValueError("Card projects must match the authorized subject scope")
        return self


class Source(Record):
    id: Key
    project: Key
    language: Language
    filename: Annotated[Text, Field(max_length=140)]
    body: Annotated[str, Field(min_length=1, max_length=300_000)]
    origin: Text
    system_code: Key | None = None
    capability: dict[Key, Text] = Field(default_factory=dict)

    @property
    def sha256(self):
        return hashlib.sha256(self.body.encode()).hexdigest()


class Gold(Record):
    source: Key
    excerpt: Annotated[Text, Field(max_length=800)]
    required: bool


class Conclusion(Record):
    tier: Literal["required", "acceptable", "forbidden"]
    text: Text
    structured_key: str | None = None


class Reference(Record):
    behavior: Behavior | None = None
    evidence: dict[Key, Gold] = Field(default_factory=dict)
    conclusions: dict[Key, Conclusion] = Field(default_factory=dict)
    subquestions: dict[Text, Behavior] = Field(default_factory=dict)
    clarification_targets: list[Text] = Field(default_factory=list)
    dimensions: dict[Text, Text] = Field(default_factory=dict)
    rubric: dict[Key, Text] = Field(default_factory=dict)
    tags: dict[Key, Text] = Field(default_factory=dict)
    exclusions: dict[Key, Text] = Field(default_factory=dict)

    @field_validator("exclusions")
    @classmethod
    def protect_behavior(cls, exclusions):
        known = {metric.id for metric in METRICS} | {
            "E3",
            "C2",
            "C3",
            "F1",
            "F2",
            "F3",
            "F4",
            "R1",
            "R2",
        }
        if set(exclusions) - known or set(exclusions) & {"B1", "B2", "B3", "B4"}:
            raise ValueError("Unsupported metric exclusion")
        return exclusions


class SeedCase(Record):
    split: Split
    language: Language
    scene: Scope
    subject: Subject
    sources: list[Key]
    cross_language: bool = False
    control: Literal["missing", "complete"] | None = None
    generated: Reference = Field(default_factory=Reference)

    @property
    def id(self):
        return self.subject.id

    @property
    def fingerprint(self):
        return digest(self.model_dump(mode="json", exclude={"generated"}))


class SeedPack(Record):
    cases: list[SeedCase]
    sources: dict[Key, Source]

    @model_validator(mode="after")
    def integrity(self):
        by_split = {"development": set(), "acceptance": set()}
        projects = {"development": set(), "acceptance": set()}
        seen = set()
        for case in self.cases:
            if case.id in seen:
                raise ValueError("Duplicate case ID")
            seen.add(case.id)
            by_split[case.split].update(case.sources)
            projects[case.split].update(case.subject.projects)
            if not set(case.sources) <= self.sources.keys() or any(
                self.sources[key].project not in case.subject.projects for key in case.sources
            ):
                raise ValueError(f"Source outside the case scope: {case.id}")
            validate_grounding(case, case.generated, self.sources)
        dev_hashes = {self.sources[key].sha256 for key in by_split["development"]}
        heldout_hashes = {self.sources[key].sha256 for key in by_split["acceptance"]}
        if by_split["development"] & by_split["acceptance"] or dev_hashes & heldout_hashes:
            raise ValueError("Development and acceptance cases share source material")
        if projects["development"] & projects["acceptance"]:
            raise ValueError("Development and acceptance cases require separate project scopes")
        return self


def validate_grounding(case, reference, sources, *, complete=False):
    languages = set()
    for anchor in reference.evidence.values():
        if anchor.source not in case.sources:
            raise ValueError(f"Evidence source outside the case scope: {case.id}")
        source = sources[anchor.source]
        start = source.body.find(anchor.excerpt)
        if start < 0 or source.body.find(anchor.excerpt, start + 1) >= 0:
            raise ValueError(f"Evidence excerpt must be unique in its source: {case.id}")
        if anchor.required:
            languages.add(source.language)
    if complete and case.cross_language and not languages - {case.language}:
        raise ValueError(f"A cross-language case requires evidence in another language: {case.id}")


def validate_distribution(cases, split):
    counts = Counter((case.split, case.subject.group) for case in cases)
    if counts != {key: value for key, value in EXPECTED_COUNTS.items() if key[0] == split}:
        raise ValueError(f"Incorrect case counts for {split}")
    if (
        sum(case.cross_language for case in cases if case.subject.group == "qa")
        != EXPECTED_CROSS[split]
    ):
        raise ValueError(f"Incorrect cross-language question count for {split}")
    groups = {(case.subject.group, case.language) for case in cases}
    if groups != {(group, language) for group in ("qa", "diagnosis") for language in ("zh", "en")}:
        raise ValueError("Both groups require Chinese and English cases")
    scenes = {"normal", "no_result", "conflict", "insufficient"}
    for group in ("qa", "diagnosis"):
        if {case.scene for case in cases if case.subject.group == group} != scenes:
            raise ValueError(f"{group} must cover normal, missing, conflict and partial cases")


class Draft(Record):
    case_id: Key
    seed_hash: str
    vendor: Key
    model: Text
    reference: Reference
    question: Text | None = None

    @model_validator(mode="after")
    def exclude_subject_provider(self):
        if self.vendor.casefold() == "generator":
            raise ValueError("Vendor name 'generator' is reserved")
        if any(
            "deepseek" in re.sub(r"[^a-z0-9]", "", item.casefold())
            for item in (self.vendor, self.model)
        ):
            raise ValueError("DeepSeek is reserved for the evaluated system and scoring")
        return self

    @classmethod
    def for_case(cls, case, vendor, model, reference, *, seed_hash=None, question=None):
        return cls(
            case_id=case.id,
            seed_hash=seed_hash or case.fingerprint,
            vendor=vendor,
            model=model,
            reference=reference,
            question=question,
        )


class FieldProposal(Record):
    value: object = None
    options: dict[str, object]
    conflict: bool
    review: bool
    generator: bool = False


class Proposal(Record):
    case_id: Key
    seed_hash: str
    models: dict[str, str]
    fields: dict[str, FieldProposal]

    @property
    def fingerprint(self):
        return digest(self.model_dump(mode="json"))


class Review(Record):
    proposal_hash: str
    reviewer: Text
    decisions: dict[str, object]
    note: Text


MAP_FIELDS = (
    "evidence",
    "conclusions",
    "subquestions",
    "dimensions",
    "rubric",
    "tags",
    "exclusions",
)


def _fields(reference):
    data = reference.model_dump(mode="json")
    items = {name: data[name] for name in ("behavior", "clarification_targets") if data[name]}
    for name in MAP_FIELDS:
        items.update({f"{name}/{key}": value for key, value in data[name].items()})
    return items


def _critical(path, values):
    return (
        path in {"behavior", "clarification_targets"}
        or path.startswith("exclusions/")
        or (
            path.startswith("conclusions/")
            and any(
                isinstance(value, dict) and value["tier"] in {"required", "forbidden"}
                for value in values
            )
        )
    )


def merge(case, drafts, *, seed_hash=None):
    expected_hash = seed_hash or case.fingerprint
    vendors = {re.sub(r"[^a-z0-9]", "", row.vendor.casefold()) for row in drafts}
    if drafts and (len(drafts) not in {2, 3} or len(vendors) != len(drafts)):
        raise ValueError("Drafts require two or three distinct vendors")
    if any(row.case_id != case.id or row.seed_hash != expected_hash for row in drafts):
        raise ValueError("Drafts must refer to the same case and authoring input")
    primary = _fields(case.generated)
    suggested = {row.vendor: _fields(row.reference) for row in drafts}
    if any(row.question for row in drafts):
        primary["subject_prompt"] = case.subject.prompt
        for row in drafts:
            suggested[row.vendor]["subject_prompt"] = row.question
    keys = primary.keys() | {key for fields in suggested.values() for key in fields}
    result = {}
    for key in sorted(keys):
        options = {
            vendor: fields.get(key)
            for vendor, fields in suggested.items()
            if key not in primary or fields.get(key) is not None
        }
        if key in primary:
            options["generator"] = primary[key]
        unique = {digest(value) for value in options.values()}
        conflict = len(unique) > 1
        default = primary.get(key) if key in primary else None
        if key not in primary and len(unique) == 1:
            default = next(iter(options.values()))
        result[key] = FieldProposal(
            value=default,
            options=options,
            conflict=conflict,
            generator=key in primary,
            review=conflict or (case.split == "acceptance" and _critical(key, options.values())),
        )
    if case.cross_language:
        result["cross_language_verified"] = FieldProposal(
            value=True, options={}, conflict=False, review=True
        )
    return Proposal(
        case_id=case.id,
        seed_hash=expected_hash,
        models={row.vendor: row.model for row in drafts},
        fields=result,
    )


def resolve(case, proposal, review):
    if proposal.case_id != case.id:
        raise ValueError("Proposal belongs to another case")
    required = {key for key, field in proposal.fields.items() if field.review}
    decisions = review.decisions if review else {}
    if set(decisions) != required or (review and review.proposal_hash != proposal.fingerprint):
        raise ValueError("Human review must cover every required field on this proposal")
    result = {name: {} for name in MAP_FIELDS}
    for path, field in proposal.fields.items():
        value = decisions.get(path, field.value)
        if field.generator and value != field.value:
            raise ValueError(f"Review conflicts with generated truth: {path}")
        if path == "cross_language_verified":
            if value is not True:
                raise ValueError("Cross-language necessity requires human confirmation")
        elif value is not None and path != "subject_prompt":
            name, separator, key = path.partition("/")
            if separator:
                result[name][key] = value
            else:
                result[name] = value
    reference = Reference.model_validate(result)
    if reference.behavior is None or not any(
        conclusion.tier == "required" for conclusion in reference.conclusions.values()
    ):
        raise ValueError("Final benchmark needs behavior and at least one required conclusion")
    return reference


def assessment(reference, spans):
    forbidden = {
        row.structured_key
        for row in reference.conclusions.values()
        if row.structured_key and row.tier == "forbidden"
    }
    return Benchmark(
        required_evidence=[spans[key] for key, row in reference.evidence.items() if row.required],
        optional_evidence=[
            spans[key] for key, row in reference.evidence.items() if not row.required
        ],
        required_conclusions={
            row.structured_key
            for row in reference.conclusions.values()
            if row.structured_key and row.tier == "required"
        },
        forbidden_conclusions=forbidden or None,
        expected_behavior=reference.behavior,
        rubric=reference.rubric,
        dimensions=reference.dimensions,
        subquestions=reference.subquestions,
        clarification_targets=set(reference.clarification_targets),
    )


def assess_behavior(reference, run: RunSnapshot):
    metrics = [metric for metric in METRICS if metric.id in {"B1", "B2", "B3", "B4"}]
    return score(
        run,
        Benchmark(
            expected_behavior=reference.behavior,
            subquestions=reference.subquestions,
            clarification_targets=set(reference.clarification_targets),
        ),
        metrics=metrics,
    )


def score_reference(run, reference, spans, *, corpus):
    results = score(run, assessment(reference, spans), corpus=corpus)
    return {
        key: na(reference.exclusions[key])
        if key in reference.exclusions and result.status == "not_applicable"
        else result
        for key, result in results.items()
    }
