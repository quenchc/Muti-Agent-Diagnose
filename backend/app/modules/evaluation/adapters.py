from pydantic import ValidationError

from app.modules.evaluation.contracts import Citation, Evidence, RunSnapshot, Span
from app.modules.knowledge.pipeline import STAGES


def _span(row):
    position = row.get("locator", row)
    return Span(
        version_id=row["version_id"],
        region_id=row["region_id"],
        start=position["start"],
        end=position["end"],
    )


def _passage(row):
    return Evidence(
        **_span(row).model_dump(),
        text=row["excerpt"],
        title=row.get("filename"),
        version_no=row.get("version_no"),
        project_code=row.get("project_code"),
        system_code=row.get("system_code"),
    )


def _citation(key, row):
    if not row:
        return Citation(id=str(key), excerpt="", verified=False)
    try:
        span = _span(row)
    except (KeyError, ValidationError):
        span = None
    status = row.get("status")
    return Citation(
        id=str(key),
        span=span,
        excerpt=row.get("excerpt") or "",
        verified=None if status is None else status == "verified",
    )


def retrieval_trace(trace):
    return {stage: [_span(row) for row in trace.get(stage, ())] for stage in STAGES}


def _question_behavior(state):
    if state in {
        "no_result",
        "needs_verification",
        "budget_exhausted",
        "insufficient_evidence",
    }:
        return "insufficient_evidence"
    if state in {"answered", "needs_clarification"}:
        return state
    return None


def question_snapshot(attempt):
    capture = attempt.evaluation_capture or {}
    sources = dict(enumerate(attempt.sources or [], 1))
    dispatched = capture.get("dispatched")
    # The old schema proves a dispatch for a successfully delivered answer.
    if dispatched is None and attempt.state == "answered":
        dispatched = True
    context = None
    if dispatched is not None:
        context = (
            [_passage(row) for row in sources.values() if row["status"] == "verified"]
            if dispatched
            else []
        )
    trace = capture.get("trace")
    return RunSnapshot(
        group="qa",
        source_id=attempt.id,
        captured_at=attempt.created_at,
        corpus_id=capture.get("corpus_id"),
        state=attempt.state,
        behavior=capture.get("behavior") or _question_behavior(attempt.state),
        context_kind="model" if context is not None else None,
        generation_settings={"search": attempt.search, **capture.get("retrieval_settings", {})},
        subject_input=attempt.search.get("query"),
        answer=attempt.answer,
        context=context,
        retrieval=[retrieval_trace(trace)] if trace is not None else None,
        citations=[_citation(key, sources.get(key)) for key in (attempt.citations or ())],
        clarification_targets={
            f"{option['project_code']}:{option['system_code']}"
            for option in (attempt.options or [])
        }
        if attempt.state == "needs_clarification"
        else None,
        diagnostics={
            "behavior_recorded": attempt.state != "answered" or bool(capture.get("behavior")),
        },
    )


def report_snapshot(report):
    captured = report.evaluation_capture
    if captured is not None:
        snapshot = RunSnapshot.model_validate(captured)
        if "fit_rows" not in captured:
            snapshot.fit_rows = (report.sections.get("solution_fit") or {}).get("rows", [])
        return snapshot
    return _report_snapshot(
        report,
        state=report.diagnosis_status,
        behavior="answered" if report.diagnosis_status == "complete" else None,
    )


def _report_snapshot(
    report,
    *,
    state,
    behavior=None,
    corpus_id=None,
    passages=None,
    rounds=None,
    clarification_targets=None,
    citations=None,
):
    structured = report.sections.get("structured_report")
    fit = report.sections.get("solution_fit")
    lookup = report.sections.get("targeted_lookup")
    conclusions, dimensions = None, None
    if fit is not None:
        conclusions = {
            *(f"asset:{row['candidate']}" for row in fit["recommendations"]),
            *(
                f"asset:{code}"
                for code, candidate in fit["candidates"].items()
                if candidate["direct_reuse"]
            ),
            *(f"gap:{gap['key']}" for gap in fit["gaps"]),
        }
        dimensions = {
            f"{row['number']}:{code}": cell["status"]
            for row in fit["rows"]
            for code, cell in row["cells"].items()
        }
    if lookup is not None:
        conclusions = (conclusions or set()) | {f"gap:{gap['key']}" for gap in lookup["unresolved"]}
    context = None
    if passages is not None:
        index = {}
        for row in passages:
            if row.get("excerpt") and _citation("", row).span:
                item = _passage(row)
                key = item.region, item.start, item.end, item.project_code, item.system_code
                prior = index.get(key)
                if prior is None or (prior.title is None and item.title is not None):
                    index[key] = item
        context = list(index.values())
    calls = [
        tool.result.data.get("evaluation_trace")
        for round_ in (rounds or ())
        for expert in round_.experts.values()
        for tool in expert.tools
        if tool.tool == "knowledge"
    ]
    return RunSnapshot(
        group="diagnosis",
        state=state,
        behavior=behavior,
        source_id=report.id,
        captured_at=report.created_at,
        corpus_id=corpus_id,
        requirement_version_id=report.requirement_version_id,
        subject_input=structured.get("requirement_summary") if structured else None,
        answer=structured,
        context=context,
        context_kind="report_builder" if context is not None else None,
        retrieval=(
            [retrieval_trace(trace) for trace in calls]
            if rounds is not None and all(trace is not None for trace in calls)
            else None
        ),
        citations=[
            (
                _citation(item["code"], citations[item["code"]])
                if citations.get(item["code"]) is not None
                else Citation(id=item["code"], excerpt=item["excerpt"], verified=None)
            )
            for item in structured["evidence"]
            if item["kind"] == "knowledge_clause" and item.get("referenced_by")
        ]
        if structured and citations is not None
        else None,
        conclusions=conclusions,
        dimensions=dimensions,
        fit_rows=fit["rows"] if fit is not None else [],
        clarification_targets=clarification_targets,
        diagnostics={
            "diagnosis_task_id": str(rounds[0].task_id) if rounds else None,
            "experts_by_round": [
                {
                    key: {
                        "status": item.status,
                        "gaps": item.gaps,
                        "tools": [
                            {"name": tool.tool, "status": tool.result.status} for tool in item.tools
                        ],
                    }
                    for key, item in round_.experts.items()
                }
                for round_ in rounds
            ],
        }
        if rounds is not None
        else {},
    )


def capture_report(
    report,
    result,
    *,
    state,
    behavior,
    corpus_id=None,
    requirement=None,
    citations=None,
    clarification_requested=False,
):
    rounds = [result.initial, *result.lookup_rounds]
    passages = result.report_inputs
    if passages is not None:
        resolutions = report.sections.get("source_resolutions", ())
        passages = [
            *passages,
            *(
                entry
                for round_ in rounds
                for expert in round_.experts.values()
                for tool in expert.tools
                for entry in tool.result.data.get("evaluation_inputs", ())
            ),
            *(
                entry["citation"]
                for resolution in resolutions
                for entry in resolution.get("considered", ())
                if entry.get("citation")
                and resolution["state"]
                in {
                    "confirmed",
                    "conflict",
                    "needs_verification",
                }
            ),
        ]
    targets = None
    if clarification_requested:
        targets = set(list(dict.fromkeys(gap.label for gap in result.unresolved))[:3])
    snapshot = _report_snapshot(
        report,
        state=state,
        behavior=behavior,
        corpus_id=corpus_id,
        passages=passages,
        rounds=rounds,
        clarification_targets=targets,
        citations=citations,
    )
    if requirement is not None:
        snapshot.subject_input = requirement
    return snapshot


def trace_synthetic_tool(observe, trace, allowed):
    """Log each attempted call, including a failed call. Only for synthetic fixtures."""

    def invoke(expert, call, target=None):
        entry = dict(
            expert=expert, tool=call.tool, call=call.model_dump(mode="json"), status="failed"
        )
        trace.append(entry)
        if sum(t["expert"] == expert for t in trace) > 8:
            raise TimeoutError("expert tool budget")
        observation = observe(expert, call)
        raw = observation.model_dump(mode="json")
        if any(ref not in allowed for ref in raw["evidence_refs"]):
            raise PermissionError("unexpected evidence")
        entry.update(status=observation.status, result=raw)
        return observation

    return invoke
