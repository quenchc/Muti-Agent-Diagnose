from uuid import UUID

from app.modules.evaluation.contracts import Benchmark, Citation, Evidence, RunSnapshot, Span
from app.modules.evaluation.report_metrics import evaluate_report
from app.modules.evaluation.reviewer import Decision, version_manifest
from app.modules.evaluation.scoring import REVIEW_METRICS, SCORER_VERSION

VERSION = UUID(int=42)
EXCERPT_OWN = "仅允许查看本人负责项目的汇总进度。"
EXCERPT_OWNER = "里程碑字段由研发组维护。"


def _span(region_id, text):
    return Span(version_id=VERSION, region_id=region_id, start=0, end=len(text))


def _evidence(region_id, text, *, title="policy.md", version_no=1, project_code="rd1"):
    return Evidence(
        version_id=VERSION,
        region_id=region_id,
        start=0,
        end=len(text),
        text=text,
        title=title,
        version_no=version_no,
        project_code=project_code,
    )


def _citation(cid, region_id, text, *, verified=True):
    return Citation(id=cid, excerpt=text, span=_span(region_id, text), verified=verified)


def test_c2_registered_in_review_metrics_and_manifest():
    manifest = version_manifest()
    assert "C2" in REVIEW_METRICS
    assert "C2" in manifest["metrics"]
    assert manifest["scorer"] == SCORER_VERSION == "m10-c2-v1"


def test_c2_qa_inline_and_fallback_attachments():
    run = RunSnapshot(
        group="qa",
        state="answered",
        subject_input="权限和负责人分别是什么？",
        answer="可查看本人负责项目的汇总进度[1]。可查看所有项目的明细[2]。",
        context=[
            _evidence("r1", EXCERPT_OWN),
            _evidence("r2", EXCERPT_OWNER),
        ],
        citations=[
            _citation("1", "r1", EXCERPT_OWN),
            _citation("2", "r2", EXCERPT_OWNER),
        ],
    )
    seen = []

    def judge(atom):
        assert atom.criterion == "citation_support"
        seen.append((atom.subject, atom.evidence))
        if "本人负责项目" in atom.subject and any(EXCERPT_OWN in item for item in atom.evidence):
            return Decision(label="supported", reason="引用条款直接支持汇总进度权限")
        return Decision(label="unsupported", reason="引用条款未提及所有项目明细权限")

    result = evaluate_report(run, Benchmark(), judge, wanted=["C2"])["C2"]
    assert result.status == "ok"
    assert result.value == 0.5
    assert [row["binding"] for row in result.details["citations"]] == ["inline", "inline"]
    assert [row["label"] for row in result.details["citations"]] == ["supported", "unsupported"]
    assert seen[0][0] == "可查看本人负责项目的汇总进度。"
    assert "policy.md" in seen[0][1][0]
    assert seen[1][0] == "可查看所有项目的明细。"

    fallback_run = run.model_copy(update={"answer": "里程碑字段由研发组维护。"})
    fallback = evaluate_report(
        fallback_run,
        Benchmark(),
        lambda atom: Decision(
            label="supported" if any(EXCERPT_OWNER in e for e in atom.evidence) else "unsupported",
            reason="答复级核对",
        ),
        wanted=["C2"],
    )["C2"]
    assert fallback.status == "ok"
    assert fallback.value == 0.5
    assert [row["binding"] for row in fallback.details["citations"]] == [
        "answer_level",
        "answer_level",
    ]


def test_c2_unresolvable_citation_is_deterministically_unsupported():
    run = RunSnapshot(
        group="qa",
        state="answered",
        subject_input="里程碑由谁维护？",
        answer="里程碑由研发组维护[1]。详情见未定位条目[2]。",
        context=[_evidence("r2", EXCERPT_OWNER)],
        citations=[
            _citation("1", "r2", EXCERPT_OWNER, verified=True),
            Citation(id="2", excerpt="", span=None, verified=False),
        ],
    )
    calls = []

    def judge(atom):
        calls.append(atom)
        return Decision(label="supported", reason="原文支持")

    result = evaluate_report(run, Benchmark(), judge, wanted=["C2"])["C2"]
    assert result.status == "ok"
    assert result.value == 0.5
    assert len(calls) == 1
    assert result.details["citations"][1]["label"] == "unsupported"
    assert result.details["citations"][1]["verified"] is False


def test_c2_diagnosis_report_blocks_supplements_and_exclusions():
    structured = {
        "chapters": [
            {
                "key": "diagnosis_summary",
                "order": 1,
                "title": "诊断摘要",
                "status": "populated",
                "status_label": "有结果",
                "blocks": [
                    {
                        "origin": "ai_analysis",
                        "origin_label": "AI 分析",
                        "title": "复用建议",
                        "summary": "仅支持查看本人负责项目的汇总进度。",
                        "evidence_codes": ["E1", "D1"],
                    },
                    {
                        "origin": "human_review",
                        "origin_label": "人工意见",
                        "title": "人工补充",
                        "summary": "人工审核备注不计入自动引用评分。",
                        "evidence_codes": ["E1"],
                    },
                ],
                "supplements": [
                    {
                        "key": "source_conflicts",
                        "title": "资料冲突与采用理由",
                        "chapter_key": "risks_and_actions",
                        "trigger_reason": "conflict",
                        "blocks": [
                            {
                                "origin": "ai_analysis",
                                "origin_label": "AI 分析",
                                "title": "冲突说明",
                                "summary": "里程碑字段由市场部维护。",
                                "evidence_codes": ["E2"],
                            }
                        ],
                    }
                ],
            },
            {
                "key": "confirmed_requirement",
                "order": 2,
                "title": "已确认需求",
                "status": "populated",
                "status_label": "有结果",
                "blocks": [
                    {
                        "origin": "system_record",
                        "origin_label": "版本与记录",
                        "title": "需求输入",
                        "summary": "输入章节不应作为生成陈述评分。",
                        "evidence_codes": ["E1"],
                    }
                ],
            },
        ],
        "evidence": [
            {
                "code": "E1",
                "kind": "knowledge_clause",
                "title": "policy.md",
                "version_label": "v1",
                "excerpt": EXCERPT_OWN,
                "referenced_by": ["diagnosis_summary"],
            },
            {
                "code": "E2",
                "kind": "knowledge_clause",
                "title": "owner.md",
                "version_label": "v1",
                "excerpt": EXCERPT_OWNER,
                "referenced_by": ["risks_and_actions"],
            },
        ],
    }
    run = RunSnapshot(
        group="diagnosis",
        state="answered",
        answer=structured,
        context=[_evidence("r1", EXCERPT_OWN), _evidence("r2", EXCERPT_OWNER)],
        citations=[
            _citation("E1", "r1", EXCERPT_OWN),
            _citation("E2", "r2", EXCERPT_OWNER),
        ],
    )

    def judge(atom):
        assert atom.criterion == "citation_support"
        if "本人负责项目" in atom.subject:
            return Decision(label="supported", reason="引用条款支持")
        return Decision(label="contradicted", reason="原文说明由研发组而非市场部维护")

    result = evaluate_report(run, Benchmark(), judge, wanted=["C2"])["C2"]
    assert result.status == "ok"
    assert result.value == 0.5
    rows = result.details["citations"]
    assert len(rows) == 2
    assert [row["citation_id"] for row in rows] == ["E1", "E2"]
    assert [row["label"] for row in rows] == ["supported", "contradicted"]
    assert rows[1]["location"].startswith("chapters/risks_and_actions/supplements/source_conflicts")


def test_c2_four_states_and_partial_failure():
    base = RunSnapshot(group="qa", state="answered", answer="回答内容[1]。")
    assert (
        evaluate_report(base, Benchmark(), wanted=["C2"])["C2"].reason == "citations_not_captured"
    )

    empty = base.model_copy(update={"citations": []})
    res_empty = evaluate_report(empty, Benchmark(), wanted=["C2"])["C2"]
    assert res_empty.status == "not_applicable" and res_empty.reason == "no_citations"

    unverified = base.model_copy(
        update={"citations": [Citation(id="1", excerpt=EXCERPT_OWN, verified=None)]}
    )
    res_unverified = evaluate_report(unverified, Benchmark(), wanted=["C2"])["C2"]
    assert res_unverified.status == "scoring_failed"
    assert res_unverified.reason == "citation_verification_not_captured"

    verified_run = base.model_copy(update={"citations": [_citation("1", "r1", EXCERPT_OWN)]})
    no_reviewer = evaluate_report(verified_run, Benchmark(), None, wanted=["C2"])["C2"]
    assert (
        no_reviewer.status == "scoring_failed" and no_reviewer.reason == "reviewer_not_configured"
    )

    def timeout(_atom):
        raise RuntimeError("timeout")

    failed = evaluate_report(verified_run, Benchmark(), timeout, wanted=["C2"])["C2"]
    assert failed.status == "scoring_failed"
    assert failed.reason == "citation_support_judgment_incomplete"
    assert failed.details["citations"][0]["error"] == "citation_support_review_failed"

    subject_failed = verified_run.model_copy(
        update={"state": "generation_failed", "behavior": None}
    )
    sf = evaluate_report(subject_failed, Benchmark(), wanted=["C2"])["C2"]
    assert sf.status == "subject_failed" and sf.reason == "generation_failed"
