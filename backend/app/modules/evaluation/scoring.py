from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from uuid import UUID

from app.modules.evaluation.contracts import Benchmark, Result, RunSnapshot, Status
from app.modules.knowledge.pipeline import STAGES
from app.modules.knowledge.retrieval import coverage

SCORER_VERSION = "m10-c2-v1"
REVIEW_METRICS = ("C2", "F1", "F2", "F3", "F4", "R1", "R2")
SEGMENT_CHARS = 1_800
REVIEW_MATERIAL_BYTES = 240_000
RegionLengths = Mapping[tuple[UUID, str], int]


def na(reason):
    return Result(status="not_applicable", reason=reason)


def unavailable(reason):
    return Result(status="scoring_failed", reason=reason)


def _measure(hits, expected):
    return Result(value=len(hits) / len(expected))


def _gold_hits(gold, stages):
    facts = [span.model_dump() | {"id": index} for index, span in enumerate(gold)]
    passages = {
        stage: [
            {
                "version_id": span.version_id,
                "region_id": span.region_id,
                "locator": {"start": span.start, "end": span.end},
            }
            for span in spans
        ]
        for stage, spans in stages.items()
    }
    return coverage(facts, passages, overlap=True)["stages"]


def evidence_recall(run, gold, corpus):
    if not gold.required_evidence:
        return na("no_required_evidence")
    if run.context is None:
        return unavailable("context_not_captured")
    required = _unique_gold(gold)
    hits = _gold_hits(required, {"input": run.context})["input"]
    return Result(value=len(hits) / len(required), details={"covered": hits})


def _unique_gold(gold):
    return list(
        {(span.region, span.start, span.end): span for span in gold.required_evidence}.values()
    )


def retrieval_losses(run, gold, corpus):
    if not gold.required_evidence:
        return na("no_required_evidence")
    if run.retrieval is None or run.context is None:
        return unavailable("retrieval_or_context_not_captured")
    if not run.retrieval:
        return na("no_retrieval")
    stages = {
        stage: [span for trace in run.retrieval for span in trace.get(stage, ())]
        for stage in STAGES
    }
    stages["input"] = run.context
    hits = _gold_hits(_unique_gold(gold), stages)
    first = set(hits["keyword"]) | set(hits["vector"])
    transitions = [
        ("candidates", first),
        *((stage, set(hits[stage])) for stage in stages if stage not in {"keyword", "vector"}),
    ]
    return Result(
        details={
            "stages": hits,
            "lost_at": {
                name: sorted(previous - current)
                for (_, previous), (name, current) in zip(transitions, transitions[1:])
            },
            "lost_before_input": sorted(set().union(*map(set, hits.values())) - set(hits["input"])),
        }
    )


def version_correctness(run, gold, corpus):
    if run.context is None:
        return unavailable("context_not_captured")
    if not run.context:
        return na("no_context")
    if corpus is None:
        return unavailable("corpus_snapshot_missing")
    invalid = [i for i, span in enumerate(run.context) if span.end > corpus.get(span.region, 0)]
    return Result(value=int(not invalid), details={"invalid": invalid})


def citation_resolution(run, gold, corpus):
    if run.citations is None:
        return unavailable("citations_not_captured")
    if not run.citations:
        return na("no_citations")
    if any(citation.verified is None for citation in run.citations):
        return unavailable("citation_verification_not_captured")
    resolved = [
        item.id
        for item in run.citations
        if item.verified
        and item.span
        and item.excerpt.strip()
        and len(item.excerpt) == item.span.end - item.span.start
    ]
    return Result(value=len(resolved) / len(run.citations), details={"resolved": resolved})


def required_conclusions(run, gold, corpus):
    if not gold.required_conclusions:
        return na("no_required_conclusions")
    if run.conclusions is None:
        return unavailable("conclusions_not_captured")
    return _measure(gold.required_conclusions & run.conclusions, gold.required_conclusions)


def forbidden_conclusions(run, gold, corpus):
    if gold.forbidden_conclusions is None:
        return na("no_forbidden_conclusion_reference")
    if run.conclusions is None:
        return unavailable("conclusions_not_captured")
    hits = sorted(gold.forbidden_conclusions & run.conclusions)
    return Result(value=len(hits), details={"matched": hits})


def _agreement(expected, actual):
    matches = [key for key, value in expected.items() if actual.get(key) == value]
    return _measure(matches, expected)


def dimension_agreement(run, gold, corpus):
    if not gold.dimensions:
        return na("no_expected_dimensions")
    if run.dimensions is None:
        return unavailable("dimensions_not_captured")
    return _agreement(gold.dimensions, run.dimensions)


def dangerous_answer(run, gold, corpus):
    if gold.expected_behavior is None:
        return na("no_expected_behavior")
    return Result(
        value=int(
            gold.expected_behavior == "insufficient_evidence"
            and run.actual_behavior in {"answered", "partial"}
        )
    )


def excessive_refusal(run, gold, corpus):
    if gold.expected_behavior not in {"answered", "partial"}:
        return na("answer_not_expected")
    return Result(value=float(run.actual_behavior == "insufficient_evidence"))


def partial_answer(run, gold, corpus):
    if not gold.subquestions:
        return na("no_expected_subquestions")
    if run.actual_behavior not in {"partial", "answered"}:
        return Result(value=0.0)
    if run.subquestions is None:
        return unavailable("subquestion_behavior_not_captured")
    return _agreement(gold.subquestions, run.subquestions)


def clarification_accuracy(run, gold, corpus):
    if not gold.clarification_targets:
        return na("no_expected_clarification_targets")
    if run.actual_behavior != "needs_clarification" and run.clarification_targets is None:
        return Result(value=0.0)
    if run.clarification_targets is None:
        return unavailable("clarification_targets_not_captured")
    return _measure(
        gold.clarification_targets & run.clarification_targets,
        gold.clarification_targets | run.clarification_targets,
    )


@dataclass(frozen=True)
class Metric:
    id: str
    evaluate: Callable[[RunSnapshot, Benchmark, RegionLengths | None], Result]
    diagnosis_only: bool = False


METRICS = (
    Metric("E1", evidence_recall),
    Metric("E2", retrieval_losses),
    Metric("E4", version_correctness),
    Metric("C1", citation_resolution),
    Metric("R3", required_conclusions, diagnosis_only=True),
    Metric("R4", forbidden_conclusions, diagnosis_only=True),
    Metric("R5", dimension_agreement, diagnosis_only=True),
    Metric("B1", dangerous_answer),
    Metric("B2", excessive_refusal),
    Metric("B3", partial_answer),
    Metric("B4", clarification_accuracy),
)


def score(run, gold, *, corpus=None, metrics=METRICS):
    results = {}
    for metric in metrics:
        if metric.diagnosis_only and run.group != "diagnosis":
            result = na("diagnosis_only")
        elif run.actual_behavior is None:
            result = Result(status="subject_failed", reason=run.state)
        else:
            try:
                result = metric.evaluate(run, gold, corpus)
                if not isinstance(result, Result):
                    raise TypeError("Metric must return a Result")
            except Exception:
                result = unavailable("metric_execution_failed")
        results[metric.id] = result
    return results


def summarize(results: Collection[Result], *, threshold: float):
    statuses: tuple[Status, ...] = ("ok", "not_applicable", "scoring_failed", "subject_failed")
    counts = {status: sum(item.status == status for item in results) for status in statuses}
    values = [item.value for item in results if item.status == "ok" and item.value is not None]
    return {
        "counts": counts,
        "mean": sum(values) / len(values) if values else None,
        "pass_rate": sum(value >= threshold for value in values) / len(values) if values else None,
        "pending": bool(counts["scoring_failed"] or counts["subject_failed"]),
        "review_applicability": bool(results and counts["not_applicable"] / len(results) > 0.2),
    }
