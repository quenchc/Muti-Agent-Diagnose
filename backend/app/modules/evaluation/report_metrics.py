import re
import unicodedata
from dataclasses import dataclass
from itertools import batched

from sqlalchemy.exc import SQLAlchemyError

from app.modules.evaluation.contracts import Result
from app.modules.evaluation.report_segments import (
    BOUNDARY,
    INPUT_CHAPTERS,
    response_segments,
    split_text,
)
from app.modules.evaluation.reviewer import (
    Atom,
    Claim,
    ClaimList,
    ConstraintList,
    Decision,
    EvidenceSelection,
    Match,
)
from app.modules.evaluation.scoring import REVIEW_MATERIAL_BYTES, REVIEW_METRICS, na
from app.modules.reports.schemas import StructuredReportSnapshot

FACT_METRICS = ("F1", "F2", "F3", "F4")
MATCH_WINDOW = 24
COVERAGE_VALUES = {"complete": 1.0, "partial": 0.5, "missing": 0.0}
REVIEW_ERRORS = (ValueError, RuntimeError, SQLAlchemyError)
INLINE_CITATION = re.compile(r"[\[【]\s*(\d+(?:\s*[,，、]\s*\d+)*)\s*[\]】]")


def _failed(reason, **details):
    return Result(status="scoring_failed", reason=reason, details=details)


def _all(metrics, status, reason):
    return {metric: Result(status=status, reason=reason) for metric in metrics}


def _normalize(text):
    return " ".join(unicodedata.normalize("NFC", text).split())


def _review(evaluate, atom, schema):
    if _size(atom) > REVIEW_MATERIAL_BYTES:
        raise ValueError("Review material exceeds input budget")
    result = evaluate(atom)
    if not isinstance(result, schema):
        raise ValueError("Unexpected review response type")
    return result


def _size(atom):
    return len(atom.model_dump_json().encode())


def _select_material(evaluate, atom):
    if _size(atom) <= REVIEW_MATERIAL_BYTES:
        return atom
    selected = []
    subject = f"后续判断类型：{atom.criterion}\n{atom.subject}"
    evidence = [text for entry in atom.evidence for _, text in split_text(entry) if text.strip()]
    for items in batched(dict.fromkeys(evidence), MATCH_WINDOW):
        selection = _review(
            evaluate,
            Atom(criterion="select_evidence", subject=subject, evidence=list(items)),
            EvidenceSelection,
        )
        if any(index < 0 or index >= len(items) for index in selection.indices):
            raise ValueError("Review returned an invalid evidence index")
        selected.extend(items[index] for index in sorted(set(selection.indices)))
    return atom.model_copy(update={"evidence": selected})


def _decision(evaluate, criterion, subject, evidence, allowed):
    atom = Atom(criterion=criterion, subject=subject, evidence=evidence)
    result = _review(evaluate, _select_material(evaluate, atom), Decision)
    if result.label not in allowed:
        raise ValueError("Unexpected review label")
    return result.model_dump()


def _equivalent(evaluate, value, candidates):
    for start in range(0, len(candidates), MATCH_WINDOW):
        entries = candidates[start : start + MATCH_WINDOW]
        result = _review(
            evaluate, Atom(criterion="equivalence", subject=value, evidence=entries), Match
        )
        if result.index is not None:
            if result.index >= len(entries):
                raise ValueError("Review returned an invalid candidate")
            return start + result.index
    return None


def _occurrences(segment, quote):
    matches = [
        {
            "chapter": segment.chapter,
            "location": segment.location,
            "start": segment.offset + match.start(),
            "end": segment.offset + match.end(),
            "quote": quote,
        }
        for match in re.finditer(re.escape(quote), segment.text)
    ]
    if not quote.strip() or not matches:
        raise ValueError("Extracted evidence does not occur in the report")
    return matches


def _claim_key(claim):
    premises = tuple(sorted({_normalize(x) for x in claim.premises}))
    return _normalize(claim.statement), _normalize(claim.quote), premises


def _claim_text(claim, *, with_premises=True):
    parts = [claim.statement]
    if _normalize(claim.quote) != _normalize(claim.statement):
        parts.append(f"原文：{claim.quote}")
    if with_premises and claim.premises:
        parts.extend(["推断前提：", *sorted(set(claim.premises))])
    return "\n".join(parts)


@dataclass
class FactGroup:
    claim: Claim
    occurrences: list[dict]
    critical: bool


def _group_facts(segments, evaluate):
    grouped = {"fact": [], "inference": []}
    known = {"fact": {}, "inference": {}}
    for segment in segments:
        extracted = _review(
            evaluate,
            Atom(criterion="facts", subject="独立事实与推断", evidence=[segment.text]),
            ClaimList,
        )
        for claim in extracted.claims:
            original = _occurrences(segment, claim.quote)
            groups, exact = grouped[claim.kind], known[claim.kind]
            key = _claim_key(claim)
            if not key[0] or any(not premise for premise in key[2]):
                raise ValueError("Extracted assertion is empty")
            index = exact.get(key)
            if index is None:
                index = _equivalent(
                    evaluate, _claim_text(claim), [_claim_text(group.claim) for group in groups]
                )
            if index is None:
                index = len(groups)
                groups.append(FactGroup(claim, [], False))
            exact[key] = index
            group = groups[index]
            for occurrence in original:
                if occurrence not in group.occurrences:
                    group.occurrences.append(occurrence)
            group.critical |= segment.critical
    return grouped


def _classify(grouped, conclusions, evaluate):
    direct = grouped["fact"]
    premises = {
        _normalize(premise)
        for group in grouped["inference"]
        if group.critical
        for premise in group.claim.premises
    }
    keys = []
    for group in direct:
        statement = group.claim.statement
        if group.critical or _normalize(statement) in premises:
            keys.append(True)
        elif conclusions:
            decision = _decision(
                evaluate, "dependency", _claim_text(group.claim), conclusions, {"key", "general"}
            )
            keys.append(decision["label"] == "key")
        else:
            keys.append(False)
    return keys


def _passage_texts(item):
    fields = [
        f"项目 {item.project_code}" if item.project_code else "",
        f"系统 {item.system_code}" if item.system_code else "",
        item.title,
        f"版本 {item.version_no}" if item.version_no is not None else "",
    ]
    identity = " · ".join(filter(None, fields))
    for offset, text in split_text(item.text):
        if identity:
            start = item.start + offset
            text = f"来源：{identity}（{item.region_id}，{start}–{start + len(text)}） · {text}"
        yield text


def _rater(evaluate, context):
    verdicts = {}
    evidence = (
        [text for item in context for text in _passage_texts(item)] if context is not None else None
    )

    def support(statement):
        key = _normalize(statement)
        if key not in verdicts:
            if evidence is None:
                row = {"error": "generation_context_not_captured"}
            elif not evidence:
                row = {"label": "unsupported", "reason": "生成时已记录的证据为空。"}
            else:
                try:
                    row = _decision(
                        evaluate,
                        "support",
                        statement,
                        evidence,
                        {"supported", "unsupported", "contradicted"},
                    )
                except REVIEW_ERRORS:
                    row = {"error": "support_review_failed"}
            verdicts[key] = row
        return verdicts[key]

    return support


def _fact_ratio(rows):
    if not rows:
        return na("no_facts_in_grade")
    if any("error" in row for row in rows):
        return _failed("fact_judgment_incomplete", facts=rows)
    return Result(
        value=sum(row["label"] == "supported" for row in rows) / len(rows),
        details={"facts": rows},
    )


def _facts(run, segments, evaluate, wanted=FACT_METRICS):
    if not segments:
        return _all(FACT_METRICS, "not_applicable", "no_response_content")
    if run.context is None:
        return _all(FACT_METRICS, "scoring_failed", "generation_context_not_captured")
    if evaluate is None:
        return _all(FACT_METRICS, "scoring_failed", "reviewer_not_configured")
    try:
        grouped = _group_facts(segments, evaluate)
    except REVIEW_ERRORS:
        return _all(FACT_METRICS, "scoring_failed", "fact_extraction_or_merge_failed")

    support = _rater(evaluate, run.context)
    # For a single-grade repair, classify first so that support calls for
    # facts belonging only to the already successful grade are never sent.
    if len(wanted) == 1 and wanted[0] in ("F1", "F3"):
        key = wanted[0]
        try:
            grades = _classify(grouped, [s.text for s in segments if s.critical], evaluate)
        except REVIEW_ERRORS:
            return {key: _failed("fact_importance_review_failed")}
        selected = [
            {
                "statement": fact.claim.statement,
                "occurrences": fact.occurrences,
                "grade": "key" if critical else "general",
                **support(_claim_text(fact.claim)),
            }
            for fact, critical in zip(grouped["fact"], grades, strict=True)
            if critical == (key == "F1")
        ]
        return {key: _fact_ratio(selected)}
    rows = [
        {
            "statement": group.claim.statement,
            "occurrences": group.occurrences,
            **support(_claim_text(group.claim)),
        }
        for group in grouped["fact"]
        if "F4" not in wanted or len(wanted) > 1
    ]
    if not {"F1", "F3"}.intersection(wanted):
        grades = {}
    else:
        grades = _grade_facts(grouped, segments, evaluate, rows, wanted)
    if not {"F2", "F4"}.intersection(wanted):
        return grades
    inferences = []
    for group in grouped["inference"]:
        premises = [
            {"statement": text, **support(text)} for text in dict.fromkeys(group.claim.premises)
        ]
        inferences.append(
            {
                "statement": group.claim.statement,
                "occurrences": group.occurrences,
                "premises": premises,
                "conclusion": support(_claim_text(group.claim, with_premises=False))
                if "F2" in wanted
                else {},
                "supported": bool(premises)
                and all(item.get("label") == "supported" for item in premises),
            }
        )
    if "F2" in wanted:
        grades["F2"] = _contradictions(rows, inferences, evaluate)
    if "F4" not in wanted:
        return grades
    if not inferences:
        grades["F4"] = na("no_inferences")
    elif any("error" in item for row in inferences for item in row["premises"]):
        grades["F4"] = _failed("premise_judgment_incomplete", inferences=inferences)
    else:
        grades["F4"] = Result(
            value=sum(row["supported"] for row in inferences) / len(inferences),
            details={"inferences": inferences},
        )
    return grades


def _grade_facts(grouped, segments, evaluate, rows, wanted):
    try:
        keys = _classify(grouped, [item.text for item in segments if item.critical], evaluate)
    except REVIEW_ERRORS:
        grades = _all(("F1", "F3"), "scoring_failed", "fact_importance_review_failed")
    else:
        for row, is_key in zip(rows, keys, strict=True):
            row["grade"] = "key" if is_key else "general"
        grades = {
            key: _fact_ratio([row for row in rows if row["grade"] == grade])
            for key, grade in [("F1", "key"), ("F3", "general")]
            if key in wanted
        }
    return grades


def _contradictions(rows, inferences, evaluate):
    conclusions = [
        {"statement": row["statement"], "occurrences": row["occurrences"], **row["conclusion"]}
        for row in inferences
    ]
    premises = []
    for row in inferences:
        for premise in row["premises"]:
            text = premise["statement"]
            occurrences = [
                dict(
                    item,
                    start=item["start"] + match.start(),
                    end=item["start"] + match.end(),
                    quote=text,
                )
                for item in row["occurrences"]
                for match in re.finditer(re.escape(text), item["quote"])
            ]
            if occurrences:
                premises.append({**premise, "occurrences": occurrences})
    asserted = [*rows, *conclusions, *premises]
    if not asserted:
        return na("no_factual_claims")
    if any("error" in row for row in asserted):
        return _failed("fact_judgment_incomplete", facts=asserted)

    def original_claim(row):
        quote = row["occurrences"][0]["quote"]
        return _claim_text(Claim(quote=quote, statement=row["statement"]))

    contradictions = [original_claim(row) for row in rows if row["label"] == "contradicted"]
    for row in [*conclusions, *premises]:
        if row["label"] != "contradicted":
            continue
        statement = original_claim(row)
        try:
            if (
                statement not in contradictions
                and _equivalent(evaluate, statement, contradictions) is None
            ):
                contradictions.append(statement)
        except REVIEW_ERRORS:
            return _failed("contradiction_merge_failed", facts=asserted)
    return Result(value=len(contradictions), details={"facts": asserted})


def _details(run):
    return {
        "question": run.evaluation_question if run.group == "diagnosis" else run.subject_input,
        "requirement_version_id": str(run.requirement_version_id)
        if run.requirement_version_id
        else None,
        "requirement_version_no": run.requirement_version_no,
    }


def _coverage(run, benchmark, material, evaluate):
    details = _details(run)
    if run.group == "diagnosis":
        raw = run.requirement_fields
        if not run.evaluation_question:
            return _failed("confirmed_requirement_not_captured", **details)
        points = {}
        for title, value in raw.items():
            content = list(
                dict.fromkeys(
                    filter(str.strip, [value, *run.requirement_constraints.get(title, [])])
                )
            )
            if content:
                points[title] = f"{title}：" + "；".join(content)
    else:
        points = {key: point for key, point in benchmark.rubric.items() if point.strip()}
    if not points:
        return Result(status="not_applicable", reason="no_coverage_reference", details=details)
    if material and evaluate is None:
        return _failed("reviewer_not_configured", **details)
    judgments = {}
    for key, question in points.items():
        try:
            judgments[key] = (
                _decision(evaluate, "coverage", question, material, COVERAGE_VALUES)
                if material
                else {"label": "missing", "reason": "答复中没有可评文本。"}
            )
        except REVIEW_ERRORS:
            judgments[key] = {"error": "coverage_review_failed"}
    details["points"] = judgments
    if any("error" in result for result in judgments.values()):
        return _failed("coverage_judgment_incomplete", **details)
    return Result(
        value=sum(COVERAGE_VALUES[row["label"]] for row in judgments.values()) / len(judgments),
        details=details,
    )


def _constraints(run, material, evaluate):
    details = _details(run)
    question = details["question"]
    if not isinstance(question, str) or not question.strip():
        return _failed("original_question_not_captured", **details)
    if evaluate is None:
        return _failed("reviewer_not_configured", **details)
    constraints = []
    seen = set()
    try:
        for _, text in split_text(question):
            found = _review(evaluate, Atom(criterion="constraints", subject=text), ConstraintList)
            for quote in found.quotes:
                if not quote.strip() or quote not in text:
                    raise ValueError("Extracted constraint does not occur in the frozen question")
                key = _normalize(quote)
                if key not in seen:
                    seen.add(key)
                    if _equivalent(evaluate, quote, constraints) is None:
                        constraints.append(quote)
        for items in run.requirement_constraints.values():
            for constraint in items:
                key = _normalize(constraint)
                if key not in seen and _equivalent(evaluate, constraint, constraints) is None:
                    constraints.append(constraint)
                    seen.add(key)
    except REVIEW_ERRORS:
        return _failed("constraint_extraction_failed", **details)
    if not constraints:
        return Result(status="not_applicable", reason="no_explicit_constraints", details=details)
    judgments = []
    for constraint in constraints:
        try:
            decision = (
                _decision(evaluate, "constraint", constraint, material, {"violated", "respected"})
                if material
                else {"label": "respected", "reason": "答复中没有违反约束的陈述。"}
            )
        except REVIEW_ERRORS:
            decision = {"error": "constraint_review_failed"}
        judgments.append({"constraint": constraint, **decision})
    details["constraints"] = judgments
    if any("error" in row for row in judgments):
        return _failed("constraint_judgment_incomplete", **details)
    return Result(value=sum(row["label"] == "violated" for row in judgments), details=details)


def _citation_resolvable(citation):
    return bool(
        citation.verified
        and citation.span is not None
        and citation.excerpt.strip()
        and len(citation.excerpt) == citation.span.end - citation.span.start
    )


def _citation_evidence(run, citation):
    if citation.span is not None and run.context:
        target = (citation.span.region, citation.span.start, citation.span.end)
        for item in run.context:
            if (item.region, item.start, item.end) == target:
                return list(_passage_texts(item))
    return [text for _, text in split_text(citation.excerpt) if text.strip()]


def _qa_citation_attachments(run):
    answer = run.answer or ""
    if not answer.strip():
        return []
    by_id = {citation.id: citation for citation in run.citations}
    attachments = []
    matched = set()
    ends = [match.end() for match in BOUNDARY.finditer(answer)]
    start = 0
    last_statement, last_location = "", ""
    for end in [*ends, len(answer)]:
        if end == start:
            continue
        unit = answer[start:end]
        ids = list(
            dict.fromkeys(
                number
                for match in INLINE_CITATION.finditer(unit)
                for number in re.findall(r"\d+", match.group(1))
                if number in by_id
            )
        )
        cleaned = INLINE_CITATION.sub("", unit).strip()
        location = f"answer:{start}-{end}"
        if cleaned:
            last_statement, last_location = cleaned, location
        if ids:
            statement = cleaned or last_statement
            target_location = location if cleaned else last_location
            if statement:
                for cid in ids:
                    attachments.append(
                        {
                            "citation": by_id[cid],
                            "location": target_location,
                            "statement": statement,
                            "binding": "inline",
                        }
                    )
                    matched.add(cid)
        start = end
    whole = INLINE_CITATION.sub("", answer).strip()
    if whole:
        for citation in run.citations:
            if citation.id not in matched:
                attachments.append(
                    {
                        "citation": citation,
                        "location": "answer",
                        "statement": whole,
                        "binding": "answer_level",
                    }
                )
                matched.add(citation.id)
    return attachments


def _report_citation_attachments(run, segments):
    report = StructuredReportSnapshot.model_validate(run.answer)
    by_id = {citation.id: citation for citation in run.citations}
    attachments = []
    matched = set()
    supplements = {}

    def collect_blocks(chapter_key, prefix, blocks):
        for index, block in enumerate(blocks):
            if block.origin == "human_review":
                continue
            text = "\n".join(filter(None, [block.title, block.summary, *block.details])).strip()
            if not text:
                continue
            for code in dict.fromkeys(block.evidence_codes):
                if code in by_id:
                    attachments.append(
                        {
                            "citation": by_id[code],
                            "location": f"{prefix}/blocks/{index}",
                            "statement": text,
                            "binding": "block",
                        }
                    )
                    matched.add(code)

    for chapter in report.chapters:
        if chapter.key not in INPUT_CHAPTERS:
            collect_blocks(chapter.key, f"chapters/{chapter.key}", chapter.blocks)
        for item in chapter.supplements:
            supplements.setdefault((item.chapter_key, item.key), item)
    for item in report.supplements:
        existing = supplements.setdefault((item.chapter_key, item.key), item)
        if existing != item:
            raise ValueError("Conflicting report supplement records")
    for (chapter_key, key), supplement in supplements.items():
        if chapter_key not in INPUT_CHAPTERS:
            collect_blocks(
                chapter_key, f"chapters/{chapter_key}/supplements/{key}", supplement.blocks
            )

    chapter_texts = {}
    for segment in segments:
        chapter_texts.setdefault(segment.chapter, []).append(segment.text)
    evidence_by_code = {entry.code: entry for entry in report.evidence}
    for citation in run.citations:
        if citation.id in matched:
            continue
        entry = evidence_by_code.get(citation.id)
        if entry is not None:
            for chapter_key in dict.fromkeys(entry.referenced_by):
                if chapter_key not in INPUT_CHAPTERS and chapter_texts.get(chapter_key):
                    attachments.append(
                        {
                            "citation": citation,
                            "location": f"chapters/{chapter_key}",
                            "statement": "\n".join(chapter_texts[chapter_key]),
                            "binding": "chapter",
                        }
                    )
                    matched.add(citation.id)
        elif segments:
            attachments.append(
                {
                    "citation": citation,
                    "location": "report",
                    "statement": "\n".join(segment.text for segment in segments),
                    "binding": "report_level",
                }
            )
            matched.add(citation.id)
    return attachments


def _citation_support(run, segments, evaluate):
    if run.citations is None:
        return _failed("citations_not_captured")
    if not run.citations:
        return na("no_citations")
    if any(citation.verified is None for citation in run.citations):
        return _failed("citation_verification_not_captured")
    attachments = (
        _qa_citation_attachments(run)
        if run.group == "qa"
        else _report_citation_attachments(run, segments)
    )
    if not attachments:
        return na("no_attached_citations")
    if evaluate is None and any(_citation_resolvable(item["citation"]) for item in attachments):
        return _failed("reviewer_not_configured")

    verdicts = {}
    rows = []
    for item in attachments:
        citation = item["citation"]
        statement = item["statement"]
        resolvable = _citation_resolvable(citation)
        if not resolvable:
            verdict = {
                "label": "unsupported",
                "reason": "引用未通过原文定位核验或缺少有效摘录。",
            }
        else:
            cache_key = (_normalize(statement), citation.id)
            if cache_key not in verdicts:
                try:
                    verdicts[cache_key] = _decision(
                        evaluate,
                        "citation_support",
                        statement,
                        _citation_evidence(run, citation),
                        {"supported", "unsupported", "contradicted"},
                    )
                except REVIEW_ERRORS:
                    verdicts[cache_key] = {"error": "citation_support_review_failed"}
            verdict = verdicts[cache_key]
        rows.append(
            {
                "citation_id": citation.id,
                "location": item["location"],
                "binding": item["binding"],
                "statement": statement,
                "excerpt": citation.excerpt,
                "verified": bool(citation.verified),
                **verdict,
            }
        )
    if any("error" in row for row in rows):
        return _failed("citation_support_judgment_incomplete", citations=rows)
    return Result(
        value=sum(row["label"] == "supported" for row in rows) / len(rows),
        details={"citations": rows},
    )


def evaluate_report(run, benchmark, evaluate=None, *, wanted=REVIEW_METRICS):
    if run.actual_behavior is None:
        return _all(wanted, "subject_failed", run.state)
    try:
        segments = response_segments(run)
    except (ValueError, TypeError):
        return _all(wanted, "scoring_failed", "response_snapshot_invalid")
    material = [segment.text for segment in segments]
    results = {}
    if "C2" in wanted:
        results["C2"] = _citation_support(run, segments, evaluate)
    if set(wanted).intersection(FACT_METRICS):
        results.update(_facts(run, segments, evaluate, wanted))
    if "R1" in wanted:
        results["R1"] = _coverage(run, benchmark, material, evaluate)
    if "R2" in wanted:
        results["R2"] = _constraints(run, material, evaluate)
    return {k: results[k] for k in wanted}
