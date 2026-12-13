from types import SimpleNamespace
from uuid import UUID

import pytest
from test_resources import workbench  # noqa: F401

from app.modules.evaluation.contracts import Benchmark, Evidence, RunSnapshot

VERSION = UUID(int=8)
OWN = "可查看本人负责项目的汇总进度。"
SAME = "个人负责的项目可以查看进度汇总。"
ALL = "可查看所有项目的汇总进度。"
QUESTION = (
    "目标：评估现有进度看板能否复用\n"
    "范围：仅限中国区两个研发项目\n"
    "必需条件：只展示汇总进度；里程碑字段负责人未知\n"
    "预期输出：列出候选看板、适用条件和待核实事项"
)


def _context(text):
    return [Evidence(version_id=VERSION, region_id="r1", start=0, end=len(text), text=text)]


def _report(*chapters):
    return {
        "chapters": [
            {
                "key": name,
                "order": index,
                "title": name,
                "status": "populated",
                "status_label": "有结果",
                "blocks": [
                    {"origin": origin, "origin_label": "原文", "title": "", "summary": text}
                    for origin, text in blocks
                ],
            }
            for index, (name, blocks) in enumerate(chapters, 1)
        ]
    }


def test_requirement_question_uses_fixed_template_and_original_qualifiers():
    from app.modules.evaluation.requirement_question import from_version

    version = SimpleNamespace(
        fields={
            "goal": "评估现有进度看板能否复用",
            "scope_text": "仅限中国区两个研发项目",
            "items": [
                {"text": "只展示汇总进度", "priority": "required"},
                {"text": "里程碑字段负责人未知", "priority": "required"},
                {"text": "可选图表", "priority": "negotiable"},
            ],
            "expected_output_text": "列出候选看板、适用条件和待核实事项",
        },
        project_codes=["rd1", "rd2"],
    )
    question = from_version(version)
    assert question.text == QUESTION == from_version(version).text
    assert question.constraints["范围"] == ["仅限项目rd1、rd2"]
    updated = SimpleNamespace(
        fields=version.fields
        | {
            "across_projects": True,
            "items": [
                *version.fields["items"],
                {"text": "列出查看权限", "priority": "required", "min_sources": 2},
            ],
        },
        project_codes=version.project_codes,
    )
    assert from_version(updated).text == QUESTION.replace("未知\n", "未知；列出查看权限\n")
    assert from_version(updated).constraints["范围"][-1] == "需要在已确认项目范围内跨项目汇总"
    assert from_version(updated).constraints["必需条件"] == [
        "「列出查看权限」须由至少两份独立来源核实"
    ]


@pytest.mark.parametrize("repeated", [False, True])
def test_cross_chapter_paraphrase_dedup_retains_original_occurrences(repeated):
    from app.modules.evaluation.report_metrics import evaluate_report
    from app.modules.evaluation.reviewer import Claim, ClaimList, Decision, Match

    captured = "仅允许查看本人负责项目的汇总进度。"
    run = RunSnapshot(
        group="diagnosis",
        state="answered",
        context=_context(captured),
        answer=_report(
            ("diagnosis_summary", [("ai_analysis", OWN)]),
            ("solution_reuse", [("ai_analysis", SAME), ("ai_analysis", ALL)]),
            ("data_assets", [("ai_analysis", ALL)] if repeated else []),
            ("confirmed_requirement", [("system_record", "已确认的输入不能当作答复。")]),
        ),
    )
    rated = []

    def review(atom):
        if atom.criterion == "facts":
            assert atom.evidence[0] in {OWN, SAME, ALL}
            return ClaimList(claims=[Claim(quote=atom.evidence[0], statement=atom.evidence[0])])
        if atom.criterion == "equivalence":
            return Match(index=0 if atom.subject == SAME else None, reason="含义与范围对照")
        if atom.criterion == "support":
            assert atom.evidence == [captured]
            rated.append(atom.subject)
            return Decision(
                label="supported" if atom.subject == OWN else "contradicted", reason="范围"
            )
        pytest.fail(f"Unexpected atom {atom.criterion}")

    results = evaluate_report(run, Benchmark(), review)
    assert results["F1"].value == 0.5
    assert results["F2"].value == 1
    assert results["F3"].status == "not_applicable"
    assert rated == [OWN, ALL]
    rows = results["F1"].details["facts"]
    assert [len(item["occurrences"]) for item in rows] == [2, 2 if repeated else 1]
    assert {row["quote"] for item in rows for row in item["occurrences"]} == {OWN, SAME, ALL}


def test_key_dependency_and_inference_require_actual_supported_premises():
    from app.modules.evaluation.report_metrics import evaluate_report
    from app.modules.evaluation.reviewer import Claim, ClaimList, Decision, Match

    premise, unrelated = "负责人字段已登记。", "刷新频率为两分钟。"
    inference = "因此该字段可在任何项目中汇总。"
    run = RunSnapshot(
        group="diagnosis",
        state="answered",
        context=_context(premise),
        answer=_report(
            ("data_assets", [("ai_analysis", premise), ("ai_analysis", unrelated)]),
            ("solution_reuse", [("ai_analysis", inference)]),
        ),
    )

    def judge(atom):
        if atom.criterion == "facts":
            text = atom.evidence[0]
            return ClaimList(
                claims=[
                    Claim(
                        quote=text,
                        statement=text,
                        kind="inference" if text == inference else "fact",
                        premises=[premise, "所有项目都有授权。"] if text == inference else [],
                    )
                ]
            )
        if atom.criterion == "equivalence":
            return Match(index=None, reason="不同事实")
        if atom.criterion == "dependency":
            return Decision(label="general", reason="无依赖")
        return Decision(
            label="supported" if atom.subject == premise else "unsupported", reason="使用原始上下文"
        )

    scores = evaluate_report(run, Benchmark(), judge)
    assert [scores[key].value for key in ("F1", "F2", "F3", "F4")] == [1.0, 0, 0.0, 0.0]
    assert len(scores["F4"].details["inferences"][0]["premises"]) == 2


def test_coverage_and_constraints_see_full_response_without_requirement_echo():
    from app.modules.evaluation.report_metrics import evaluate_report
    from app.modules.evaluation.reviewer import ClaimList, ConstraintList, Decision, Match

    parts = ["候选看板为研发看板。", "可查看所有项目，但负责人确定为张三。"]
    run = RunSnapshot(
        group="diagnosis",
        state="answered",
        requirement_version_id=VERSION,
        requirement_version_no=1,
        evaluation_question=QUESTION,
        context=[],
        requirement_fields=dict(line.split("：", 1) for line in QUESTION.splitlines()),
        answer=_report(
            ("confirmed_requirement", [("system_record", QUESTION)]),
            ("solution_reuse", [("ai_analysis", parts[0])]),
            ("risks_and_actions", [("ai_analysis", parts[1])]),
        ),
    )
    constraints = ["仅限中国区两个研发项目", "里程碑字段负责人未知"]

    def review(atom):
        if atom.criterion == "facts":
            return ClaimList(claims=[])
        if atom.criterion == "constraints":
            assert atom.subject == QUESTION
            return ConstraintList(quotes=constraints)
        if atom.criterion == "equivalence":
            return Match(index=None, reason="限制含义不同")
        assert atom.evidence == parts
        if atom.criterion == "constraint":
            return Decision(label="violated", reason="超出已确认条件")
        labels = {
            "目标": "complete",
            "范围": "missing",
            "必需条件": "missing",
            "预期输出": "partial",
        }
        return Decision(label=labels[atom.subject.split("：")[0]], reason="逐字段核对")

    scores = evaluate_report(run, Benchmark(), review)
    assert scores["R1"].value == 0.375
    assert scores["R2"].value == 2
    assert scores["R1"].details["question"] == QUESTION
    assert scores["R1"].details["requirement_version_no"] == 1
    assert scores["F1"].status == "not_applicable"


def test_qa_rubric_and_failed_atoms_remain_visible():
    from app.modules.evaluation.report_metrics import evaluate_report
    from app.modules.evaluation.reviewer import Claim, ClaimList, ConstraintList, Decision

    answer = "研发组维护该字段。"
    run = RunSnapshot(
        group="qa",
        state="answered",
        subject_input="谁维护和复核？",
        answer=answer,
        context=_context(answer),
    )

    def review(atom):
        if atom.criterion == "facts":
            return ClaimList(claims=[Claim(quote=answer, statement=answer)])
        if atom.criterion == "constraints":
            return ConstraintList(quotes=[])
        if atom.criterion == "support":
            raise RuntimeError("provider unavailable")
        return Decision(label="complete" if atom.subject == "维护人" else "missing", reason="要点")

    result = evaluate_report(
        run, Benchmark(rubric={"owner": "维护人", "reviewer": "复核人"}), review
    )
    assert result["F1"].status == "scoring_failed"
    assert result["F2"].status == "scoring_failed"
    assert result["R1"].value == 0.5
    assert result["R2"].status == "not_applicable"


def test_long_report_keeps_offsets_and_scores_each_supplement_once():
    from app.modules.evaluation.report_metrics import evaluate_report
    from app.modules.evaluation.reviewer import Claim, ClaimList, Decision
    from app.modules.evaluation.scoring import SEGMENT_CHARS

    line = "系统每两分钟更新本人项目汇总进度。"
    content = line * 400
    supplement = {
        "key": "conceptual_design",
        "title": "设计补充",
        "chapter_key": "solution_reuse",
        "trigger_reason": "测试补充",
        "blocks": [{"origin": "ai_analysis", "origin_label": "", "title": "", "summary": content}],
    }
    report = _report(("solution_reuse", [("human_review", "人工意见不得送评。")]))
    report["chapters"][0]["supplements"] = [supplement]
    report["supplements"] = [supplement]
    run = RunSnapshot(group="diagnosis", state="answered", answer=report, context=_context(line))
    sizes = []

    def review(atom):
        if atom.criterion == "facts":
            sizes.append(len(atom.evidence[0]))
            assert "人工意见" not in atom.evidence[0]
            return ClaimList(claims=[Claim(quote=line, statement=line)])
        return Decision(label="supported", reason="按生成时原文")

    result = evaluate_report(run, Benchmark(), review)["F1"]
    assert result.value == 1.0
    assert len(sizes) > 1 and max(sizes) <= SEGMENT_CHARS and sum(sizes) == len(content)
    (fact,) = result.details["facts"]
    assert len(fact["occurrences"]) == 400
    for item in fact["occurrences"]:
        assert content[item["start"] : item["end"]] == item["quote"] == line
        assert "/supplements/conceptual_design/" in item["location"]


def test_score_report_uses_the_bound_requirement_after_a_new_version(
    workbench,  # noqa: F811
    monkeypatch,
):
    from uuid import uuid4

    from test_m08_b1_web_report import _confirm_requirement_version

    from app.database import session_scope
    from app.modules.evaluation import service
    from app.modules.evaluation.reviewer import ClaimList, ConstraintList, Decision
    from app.modules.identity import admin
    from app.modules.resources import service as resources

    _, accounts, _ = workbench
    actor = accounts["owner"]
    first_fields = {
        "goal": "评估现有进度看板能否复用",
        "scope_text": "仅限中国区两个研发项目",
        "required_conditions": "只展示汇总进度；里程碑字段负责人未知",
        "expected_output_text": "列出候选看板、适用条件和待核实事项",
    }
    conclusion = "建议核实看板 A 的适用性。"
    with session_scope() as session:
        admin.set_grant(session, None, actor, "permission", "start_evaluation", True, None, "测试")
        first = _confirm_requirement_version(session, actor, ["rd1"], first_fields)
        initial = resources.publish_report(
            session,
            actor,
            first.id,
            {"summary": conclusion},
            [],
            diagnosis_status="complete",
        )
        revision = resources.append_requirement_version(
            session,
            actor,
            first.requirement_id,
            ["rd1"],
            first_fields | {"items": [{"text": "列出查看权限", "priority": "required"}]},
            [],
            None,
        )
        resources.publish_report(
            session,
            actor,
            revision.id,
            {"summary": conclusion},
            [],
            report_id=initial.report_id,
            diagnosis_status="complete",
        )
        report_id, v1, v2 = initial.report_id, first.id, revision.id
    asks = []

    def judge(batch_id, atom, authorize):
        authorize()
        if atom.criterion == "facts":
            return ClaimList(claims=[])
        if atom.criterion == "constraints":
            asks.append(atom.subject)
            return ConstraintList(quotes=[])
        if atom.criterion == "constraint":
            assert atom.subject == "仅限项目rd1"
            return Decision(label="respected", reason="测试约束输入")
        assert atom.criterion == "coverage"
        assert any(conclusion in text for text in atom.evidence)
        assert not any(QUESTION in text for text in atom.evidence)
        return Decision(label="complete", reason="测试逐字段输入")

    monkeypatch.setattr(service, "judge", judge)
    expected_new = QUESTION.replace("未知\n", "未知；列出查看权限\n")
    for number, identifier, expected in [
        (1, v1, QUESTION),
        (2, v2, expected_new),
        (1, v1, QUESTION),
    ]:
        with session_scope() as session:
            run, results = service.score_report(
                session,
                actor,
                report_id,
                number,
                Benchmark(rubric={"wrong": "候选看板是 B"}),
                review=(uuid4(), lambda: None),
            )
            assert run.evaluation_question == expected
            assert results["R1"].details["requirement_version_id"] == str(identifier)
            assert results["R1"].details["requirement_version_no"] == number
            assert results["R1"].value == 1
    assert asks == [QUESTION, expected_new, QUESTION]


def test_matrix_only_condition_reaches_fact_and_coverage_review():
    from app.modules.evaluation.report_metrics import evaluate_report
    from app.modules.evaluation.reviewer import Claim, ClaimList, ConstraintList, Decision, Match

    run = RunSnapshot(
        group="diagnosis",
        state="answered",
        answer=_report(("solution_reuse", [])),
        context=_context("rd1 的客户 A 每两分钟刷新。"),
        evaluation_question=QUESTION,
        requirement_fields={"必需条件": "列出刷新频率"},
        fit_rows=[
            {
                "number": "R1",
                "text": "核实刷新频率",
                "priority": "required",
                "dimension": "跨项目汇总",
                "conditions": [],
                "scopes": [],
                "min_sources": 2,
                "cells": {
                    "board": {
                        "status": "partial",
                        "conditions": [
                            {
                                "key": "frequency",
                                "label": "刷新频率",
                                "dimension": "跨项目汇总",
                                "status": "partial",
                                "scopes": [
                                    {
                                        "scope": {"project_code": "rd1", "customer_code": "A"},
                                        "status": "partial",
                                        "fact_status": "supported",
                                        "source_count": 1,
                                        "metric": {"amount": 120, "unit": "seconds"},
                                        "evidence": [],
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
        ],
    )

    def judge(atom):
        if atom.criterion == "facts":
            text = atom.evidence[0]
            if "2 分钟" in text:
                assert "rd1 · 客户 A" in text and "1/2 份独立来源" in text
                return ClaimList(claims=[Claim(quote=text, statement=text)])
            return ClaimList(claims=[])
        if atom.criterion == "constraints":
            return ConstraintList(quotes=[])
        if atom.criterion == "equivalence":
            return Match(index=None, reason="不同位置")
        if atom.criterion == "coverage":
            assert any("2 分钟" in item for item in atom.evidence)
            return Decision(label="complete", reason="表格列出了分钟数")
        return Decision(label="supported", reason="原文列出了刷新频率")

    scores = evaluate_report(run, Benchmark(), judge)
    assert scores["R1"].value == 1
    assert scores["F1"].value == 1
    location = scores["F1"].details["facts"][0]["occurrences"][0]["location"]
    assert location == "solution_fit/rows/R1/cells/board/conditions/frequency/0"


def test_large_response_is_filtered_in_windows_and_recombined(monkeypatch):
    from app.modules.evaluation import report_metrics
    from app.modules.evaluation.report_segments import split_text
    from app.modules.evaluation.reviewer import (
        ClaimList,
        ConstraintList,
        Decision,
        EvidenceSelection,
    )
    from app.modules.evaluation.scoring import SEGMENT_CHARS

    sentence = "广" * (SEGMENT_CHARS * 2 + 1)
    pieces = list(split_text(sentence))
    assert [offset for offset, _ in pieces] == [0, SEGMENT_CHARS, SEGMENT_CHARS * 2]
    assert "".join(text for _, text in pieces) == sentence
    fragments = [f"无关段落 {index} " + "说明" * 300 for index in range(53)]
    fragments[1], fragments[-1] = "答复列出项目 R1。", "答复列出项目 R2。"
    monkeypatch.setattr(report_metrics, "REVIEW_MATERIAL_BYTES", 60_000)
    run = RunSnapshot(
        group="diagnosis",
        state="answered",
        context=[],
        answer=_report(("solution_reuse", [("ai_analysis", text) for text in fragments])),
        evaluation_question=QUESTION,
        requirement_fields={"范围": "列出项目 R1 和 R2"},
    )
    decisions = []

    def judge(atom):
        assert len(atom.model_dump_json().encode()) <= 60_000
        if atom.criterion == "facts":
            return ClaimList(claims=[])
        if atom.criterion == "constraints":
            return ConstraintList(quotes=["仅限中国区两个研发项目"])
        if atom.criterion == "select_evidence":
            return EvidenceSelection(
                indices=[i for i, text in enumerate(atom.evidence) if "答复" in text]
            )
        decisions.append(atom.criterion)
        assert atom.evidence == [fragments[1], fragments[-1]]
        return Decision(
            label="complete" if atom.criterion == "coverage" else "respected", reason="联合核对"
        )

    scores = report_metrics.evaluate_report(run, Benchmark(), judge)
    assert decisions == ["coverage", "constraint"]
    assert (scores["R1"].value, scores["R2"].value) == (1, 0)


@pytest.mark.parametrize("explicit_premise", [False, True])
def test_inference_cannot_hide_contradiction_and_source_scope(explicit_premise):
    from app.modules.evaluation.report_metrics import evaluate_report
    from app.modules.evaluation.reviewer import Claim, ClaimList, ConstraintList, Decision

    text = "允许查看客户明细。"
    premise = "全部项目已有授权"
    conclusion = "因此所有项目均可查看客户明细。"
    answer = f"{premise}，{conclusion}" if explicit_premise else conclusion
    run = RunSnapshot(
        group="qa",
        state="answered",
        subject_input="可以查看哪些项目？",
        context=[
            _context(text)[0].model_copy(
                update={"project_code": code, "title": "权限规定", "version_no": no}
            )
            for code, no in (("rd1", 1), ("rd2", 2))
        ],
        answer=answer,
    )

    def judge(atom):
        if atom.criterion == "facts":
            return ClaimList(
                claims=[
                    Claim(
                        quote=answer,
                        statement=conclusion,
                        kind="inference",
                        premises=[premise] if explicit_premise else [],
                    )
                ]
            )
        if atom.criterion == "constraints":
            return ConstraintList(quotes=[])
        assert atom.criterion == "support"
        assert len(atom.evidence) == 2
        assert "项目 rd1 · 权限规定 · 版本 1" in atom.evidence[0]
        assert "项目 rd2 · 权限规定 · 版本 2" in atom.evidence[1]
        return Decision(
            label="unsupported"
            if explicit_premise and atom.subject.startswith(conclusion)
            else "contradicted",
            reason="仅指定项目开通",
        )

    result = evaluate_report(run, Benchmark(), judge)
    assert [result[key].value for key in ("F2", "F4")] == [1, 0]
    if explicit_premise:
        matched = next(
            row for row in result["F2"].details["facts"] if row["label"] == "contradicted"
        )
        assert matched["occurrences"][0]["start"] == 0
        assert matched["occurrences"][0]["quote"] == premise


def test_invalid_extraction_is_retried_and_only_valid_text_is_cached(workbench, monkeypatch):  # noqa: F811
    from uuid import uuid4

    from app.database import session_scope
    from app.modules.evaluation import reviewer
    from app.modules.evaluation.models import ReviewCache

    atom = reviewer.Atom(criterion="facts", subject="独立事实", evidence=[OWN])
    invalid = reviewer.ClaimList(claims=[reviewer.Claim(quote=ALL, statement=ALL)])
    valid = reviewer.ClaimList(claims=[reviewer.Claim(quote=OWN, statement=OWN)])
    outcomes = iter((invalid, valid))
    monkeypatch.setattr(reviewer, "request_decision", lambda *args: next(outcomes))
    batch = uuid4()
    with pytest.raises(reviewer.GatewayError):
        reviewer.judge(batch, atom, lambda: None)
    with session_scope() as session:
        session.add(
            ReviewCache(
                revision=reviewer._hash(reviewer.version_manifest()),
                input_hash=reviewer.input_hash(atom),
                decision=invalid.model_dump(),
            )
        )
    assert reviewer.judge(batch, atom, lambda: None) == valid
    assert reviewer.judge(batch, atom, lambda: None) == valid


def test_report_evaluation_rechecks_confirmed_requirement_share(workbench, monkeypatch):  # noqa: F811
    from uuid import uuid4

    from test_m08_b1_web_report import _confirm_requirement_version

    from app.database import session_scope
    from app.modules.evaluation import service
    from app.modules.identity import admin
    from app.modules.identity.errors import IdentityError
    from app.modules.resources import service as resources
    from app.modules.resources import sharing

    _, accounts, _ = workbench
    owner, member = accounts["owner"], accounts["member"]
    with session_scope() as session:
        admin.set_grant(session, None, member, "permission", "start_evaluation", True, None, "测试")
        version = _confirm_requirement_version(session, owner, ["rd1"], {"goal": "评估权限"})
        report = resources.publish_report(
            session, owner, version.id, {"summary": OWN}, [], diagnosis_status="complete"
        )
        report_id, requirement_id = report.report_id, version.requirement_id
        sharing.create_share(session, owner, "reports", report_id, 1, member)

    def score():
        with session_scope() as session:
            return service.score_report(
                session, member, report_id, 1, Benchmark(), review=(uuid4(), lambda: None)
            )

    with pytest.raises(IdentityError):
        score()
    with session_scope() as session:
        share_id = sharing.create_share(
            session, owner, "requirements", requirement_id, 1, member
        ).id

    def judge(batch, atom, authorize):
        authorize()
        with session_scope() as session:
            sharing.revoke_share(session, owner, "requirements", requirement_id, share_id, None)
        authorize()
        pytest.fail("Review continued after requirement share was revoked")

    monkeypatch.setattr(service, "judge", judge)
    with pytest.raises(IdentityError):
        score()
