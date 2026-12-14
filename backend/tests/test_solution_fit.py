from uuid import UUID, uuid4

import pytest
from test_diagnosis_intake import create, edit
from test_knowledge import knowledge_workbench, resource_workbench  # noqa: F401
from test_knowledge_retrieval import _published, _stub_models
from test_resources import API

from app.database import session_scope
from app.modules.diagnosis.execution import execution_for
from app.modules.diagnosis.fit_sources import _interpreted
from app.modules.diagnosis.fit_types import (
    CandidateSources,
    FitEvidence,
    FitFact,
    FitMetric,
    FitScope,
)
from app.modules.diagnosis.schemas import Card, Item
from app.modules.diagnosis.solution_fit import assess, fact_key, requirements, validate_snapshot
from app.modules.identity import admin
from app.modules.identity.errors import IdentityError
from app.modules.identity.models import Account
from app.modules.knowledge.index import run_pending
from app.modules.knowledge.queue import process_next
from app.modules.resources.service import publish_report


def scope(customer=None):
    return FitScope(project_code="rd1", customer_code=customer)


def proof(system, excerpt="支持", *, key=None):
    return FitEvidence(
        project_code="rd1",
        system_code=system,
        document_id=uuid4(),
        version_id=uuid4(),
        version_no=1,
        filename=f"{system}.md",
        region_id="r1",
        start=0,
        end=len(excerpt),
        excerpt=excerpt,
        statement_id=uuid4() if key else None,
        fact_key=key,
    )


def candidate(system, *facts):
    return CandidateSources(
        code=system,
        citations=[proof(system, "看板能力说明")],
        facts=[
            FitFact(
                key=key,
                scope=applies,
                status=status,
                citations=[proof(system, status, key=fact_key(key, applies))],
            )
            for key, applies, status in facts
        ],
    )


def card(*items, **values):
    return Card(
        project_codes=["rd1"],
        items=[Item(text=text, priority=priority) for text, priority in items],
        **values,
    )


def find_row(fit, number):
    return next(row for row in fit.rows if row.number == number)


def test_parallel_reuse_suggestions_require_evidence_for_every_must_have():
    confirmed = card(
        ("跨项目进度汇总并按查看人过滤授权项目，实行客户隔离", "required"),
        ("更新频率", "negotiable"),
        ("历史趋势", "negotiable"),
    )
    required = [
        (key, scope(), "supported")
        for key in ("cross_project_summary", "summary_project_filter", "summary_customer_isolation")
    ]
    a = candidate("alpha", *required, ("update_frequency", scope(), "supported"))
    b = candidate("beta", *required, ("trend_history", scope(), "supported"))
    result = assess(confirmed, uuid4(), [a, b])
    assert [entry.candidate for entry in result.recommendations] == ["alpha", "beta"]
    assert [entry.advantages[0].number for entry in result.recommendations] == ["R-02", "R-03"]
    assert all(entry.advantages[0].evidence for entry in result.recommendations)

    b.facts = [fact for fact in b.facts if fact.key != "summary_customer_isolation"]
    result = assess(confirmed, uuid4(), [a, b])
    assert [entry.candidate for entry in result.recommendations] == ["alpha"]
    beta = find_row(result, "R-01").cells["beta"]
    assert beta.status == "partial"
    assert {part.key: part.status for part in beta.conditions}[
        "summary_customer_isolation"
    ] == "unknown"


def test_both_candidates_can_support_both_preferences_with_proven_opposite_advantages():
    confirmed = card(
        ("进度汇总", "required"), ("更新频率", "negotiable"), ("历史趋势", "negotiable")
    )
    sources = []
    for code, seconds, months in [("alpha", 300, 12), ("beta", 900, 36)]:
        item = candidate(code, ("cross_project_summary", scope(), "supported"))
        item.facts.extend(
            [
                FitFact(
                    key=key,
                    scope=scope(),
                    status="supported",
                    citations=[proof(code, excerpt)],
                    metric=FitMetric(amount=amount, unit=unit),
                )
                for key, amount, unit, excerpt in [
                    ("update_frequency", seconds, "seconds", f"{seconds}秒"),
                    ("trend_history", months, "months", f"{months}个月"),
                ]
            ]
        )
        sources.append(item)
    result = assess(confirmed, uuid4(), sources)
    alpha, beta = result.recommendations
    assert "更新间隔较短" in alpha.reason and "更新间隔较短" not in beta.reason
    assert "可查询趋势期间较长" in beta.reason and "可查询趋势期间较长" not in alpha.reason
    assert all(len(entry.advantages) == 2 for entry in (alpha, beta))
    assert all(
        strength.evidence and strength.measures
        for entry in (alpha, beta)
        for strength in entry.advantages
    )


def test_one_primary_row_preserves_summary_and_project_filter_evidence():
    confirmed = card(("只汇总查看人获授权项目的延期数量", "required"))
    a = candidate(
        "alpha",
        ("cross_project_summary", scope(), "supported"),
        ("summary_project_filter", scope(), "supported"),
    )
    b = candidate("beta", ("cross_project_summary", scope(), "supported"))
    result = assess(confirmed, uuid4(), [a, b])
    principal = find_row(result, "R-01")
    assert (principal.dimension, principal.cells["alpha"].status) == ("跨项目汇总", "supported")
    assert [entry.key for entry in principal.cells["beta"].conditions] == [
        "cross_project_summary",
        "summary_project_filter",
    ]
    assert principal.cells["beta"].conditions[1].status == "unknown"
    assert result.dimensions["权限隔离"].references[0].number == principal.number
    assert result.dimensions["权限隔离"].references[0].dimension == principal.dimension
    assert result.dimensions["权限隔离"].requirements == []
    assert result.candidates["beta"].strengths[0].number == principal.number
    assert result.gaps[0].numbers == [principal.number]


@pytest.mark.parametrize("variation", ["same", "condition", "customer", "status"])
def test_shared_gaps_group_only_the_same_condition_scope_and_status(variation):
    confirmed = card(
        ("按查看人过滤授权项目", "required"),
        ("客户隔离", "required"),
        ("更新频率", "required"),
        customer_codes=["c1", "c2"],
    )
    a = candidate(
        "alpha",
        *(
            (key, scope(customer), "supported")
            for key in ("project_filter", "customer_isolation", "update_frequency")
            for customer in ("c1", "c2")
        ),
    )

    def other(system, missing, status="unknown"):
        return CandidateSources(
            code=system,
            citations=[proof(system)],
            facts=[
                (
                    fact.model_copy(update={"status": status})
                    if (fact.key, fact.scope.customer_code) == missing
                    else fact
                ).model_copy(update={"citations": [proof(system)]})
                for fact in a.facts
                if (fact.key, fact.scope.customer_code) != missing or status != "unknown"
            ],
        )

    beta = other("beta", ("project_filter", "c1"))
    gamma = other(
        "gamma",
        {
            "same": ("project_filter", "c1"),
            "condition": ("customer_isolation", "c1"),
            "customer": ("project_filter", "c2"),
            "status": ("project_filter", "c1"),
        }[variation],
        "unsupported" if variation == "status" else "unknown",
    )
    delta = other("delta", ("update_frequency", "c1"))
    result = assess(confirmed, uuid4(), [a, beta, gamma, delta])
    affected = [gap for gap in result.gaps if "beta" in gap.candidates]
    assert affected[0].candidates == (["beta", "gamma"] if variation == "same" else ["beta"])
    assert {code for gap in result.gaps for code in gap.candidates} == {"beta", "gamma", "delta"}
    if variation == "status":
        assert next(gap for gap in result.gaps if "gamma" in gap.candidates).status == "unsupported"


def test_dimension_scope_is_separate_from_capability_and_supports_custom_dimensions():
    confirmed = card(("供应方交接", "required"), data_categories=["research", "production"])
    confirmed.items[0].fit_dimension = "供应方交接"
    result = assess(confirmed, uuid4(), [candidate("alpha")])
    assert list(result.dimensions) == [
        "跨项目汇总",
        "研发任务",
        "生产批次",
        "质量记录",
        "权限隔离",
        "系统集成",
        "供应方交接",
    ]
    assert result.dimensions["质量记录"].scope == "unknown"
    assert result.dimensions["质量记录"].question
    excluded = confirmed.model_copy(update={"fit_exclusions": ["质量记录"]})
    assert assess(excluded, uuid4(), []).dimensions["质量记录"].scope == "excluded"
    included = confirmed.model_copy(update={"data_categories": ["quality"]})
    dated = assess(included, uuid4(), [candidate("alpha")])
    assert dated.dimensions["质量记录"].scope == "included"
    assert any(
        row.cells["alpha"].status == "unknown" for row in dated.rows if row.dimension == "质量记录"
    )


def test_capability_changes_are_versioned_and_concepts_require_confirmed_limitations():
    confirmed = card(("进度汇总", "required"), ("按查看人过滤授权项目", "required"))
    first = candidate("beta", ("cross_project_summary", scope(), "supported"))
    old = assess(confirmed, uuid4(), [first])
    assert old.gaps[0].status == "unknown" and old.concepts == []
    assert assess(confirmed, uuid4(), [], ["检索服务失败"]).concepts == []
    first.facts.append(
        FitFact(
            key="project_filter",
            scope=scope(),
            status="unsupported",
            citations=[proof("beta", "不支持按查看人过滤授权项目")],
        )
    )
    current = assess(confirmed, uuid4(), [first])
    assert old.gaps[0].status == "unknown" and current.gaps[0].status == "unsupported"
    assert {entry.kind for entry in current.concepts} == {"combine", "adapt", "build"}
    assert all(
        entry.assumptions and entry.verifications and entry.reviews for entry in current.concepts
    )
    assert current.gaps[0].evidence and all(
        entry.label == "建设建议，待验证" for entry in current.concepts
    )


def test_specific_numeric_condition_is_not_proven_by_generic_frequency():
    confirmed = card(("看板更新频率必须达到每5分钟一次", "required"))
    result = assess(
        confirmed, uuid4(), [candidate("alpha", ("update_frequency", scope(), "supported"))]
    )
    assert result.recommendations == []
    assert requirements(confirmed)[0].conditions[0].key.startswith("requirement-")


def test_unknown_clause_in_a_compound_requirement_blocks_direct_reuse():
    confirmed = card(("汇总延期并发送邮件通知", "required"))
    result = assess(
        confirmed, uuid4(), [candidate("alpha", ("cross_project_summary", scope(), "supported"))]
    )
    assert result.recommendations == []
    assert result.rows[0].cells["alpha"].status == "partial"
    assert result.gaps[0].label == "发送邮件通知"


def test_assigning_a_custom_row_to_a_preset_does_not_replace_confirmed_category():
    confirmed = card(("风险分布热力图", "required"), data_categories=["research"])
    confirmed.items[0].fit_dimension = "研发任务"
    assert [part.key for row in requirements(confirmed) for part in row.conditions][
        -1
    ] == "research_tasks"


def test_filtering_a_detail_view_does_not_establish_filtered_summary():
    confirmed = card(("只汇总查看人获授权项目的延期数量", "required"))
    result = assess(
        confirmed,
        uuid4(),
        [
            candidate(
                "alpha",
                ("cross_project_summary", scope(), "supported"),
                ("project_filter", scope(), "supported"),
            )
        ],
    )
    assert result.recommendations == []
    assert result.gaps[0].key == "summary_project_filter"


def test_display_capability_cannot_establish_confirmed_write_back_and_authority():
    confirmed = Card(
        project_codes=["rd1"],
        data_categories=["quality"],
        quality={"operations": ["write_back"], "authoritative_system": "QMS-A"},
    )
    result = assess(
        confirmed, uuid4(), [candidate("alpha", ("quality_records", scope(), "supported"))]
    )
    assert result.recommendations == []
    assert [gap.label for gap in result.gaps] == ["写回质量原记录", "质量记录权威系统为QMS-A"]


@pytest.mark.parametrize("excerpt", ["已审核文档说明不支持该能力", "该系统拟支持该能力"])
def test_positive_substring_of_qualified_quote_is_not_proof(excerpt):
    status, _ = _interpreted(
        "project_filter",
        {
            "value": "支持",
            "reviewed": True,
            "source_kind": "capability",
            "citation": {"excerpt": excerpt},
        },
    )
    assert status == "unknown"


def test_snapshot_rejects_wrong_candidate_and_missing_condition_evidence():
    confirmed = card(("进度汇总", "required"))
    a = candidate("alpha", ("cross_project_summary", scope(), "supported"))
    b = candidate("beta", ("cross_project_summary", scope(), "supported"))
    result = assess(confirmed, uuid4(), [a, b])
    validate_snapshot(result)
    scoped = result.rows[0].cells["alpha"].conditions[0].scopes[0]
    scoped.evidence = result.rows[0].cells["beta"].conditions[0].scopes[0].evidence
    with pytest.raises(ValueError):
        validate_snapshot(result)
    wrong = proof("alpha", key="project_filter.customer.c2")
    result.evidence[wrong.key] = wrong
    scoped.evidence = [wrong.key]
    with pytest.raises(ValueError):
        validate_snapshot(result)
    scoped.evidence = []
    with pytest.raises(ValueError):
        validate_snapshot(result)


def test_confirmed_task_resolves_authorized_evidence_and_freezes_report(
    knowledge_workbench,  # noqa: F811
    monkeypatch,
):
    _stub_models(monkeypatch)
    actors, ids, _ = knowledge_workbench
    editor, owner = actors["operator"], actors["owner"]
    with session_scope() as session:
        field = admin.create_field(
            session,
            session.get(Account, ids["operator"]),
            "rd1",
            "cap_detail",
            "能力材料",
            "restricted",
            "test",
        )
        field_ref = str(field.id)
        for actor in ("operator", "owner"):
            admin.set_grant(session, None, ids[actor], "field", field_ref, True, None, "test")

    def register(system, key, text, value, *, reviewed=True, quote=None, **options):
        version, regions, _ = _published(
            editor, f"{system}-{key}.md", text, process_next, system_code=system, **options
        )
        response = editor.post(
            f"{API}/admin/knowledge/versions/{version['id']}/source-statements",
            json={
                "topic": "capability",
                "fact_key": key,
                "source_kind": "capability",
                "reviewed": reviewed,
                "region_id": regions[0]["id"],
                "value": value,
                "quote": quote or text,
                "valid_from": "2026-01-01",
            },
        )
        assert response.status_code == 201, response.text
        return version

    for system in ("alpha", "beta"):
        register(system, "cross_project_summary", f"{system}看板支持跨项目进度与延期汇总。", "支持")
    register("alpha", "update_frequency", "alpha看板的更新间隔为5分钟。", "5分钟")
    register(
        "alpha",
        "summary_project_filter",
        "alpha支持按查看人过滤授权项目。",
        "支持",
        required_fields="cap_detail",
    )
    old_beta = register(
        "beta", "summary_project_filter", "beta不支持按查看人过滤授权项目。", "支持", quote="支持"
    )
    run_pending()

    url, intake = create(owner, text="诊断 rd1 里程碑进度能否复用")
    intake = edit(
        owner,
        url,
        intake,
        audience_context="项目经理复盘",
        expected_outputs=["reuse"],
        fit_exclusions=["质量记录"],
        items=[
            {"text": "只汇总查看人获授权项目的延期数量", "priority": "required"},
            {"text": "更新频率", "priority": "negotiable"},
        ],
    )
    response = owner.post(url + "/confirm", json={"revision": intake["revision"]})
    assert response.status_code == 201, response.text
    task = response.json()["task"]
    first = execution_for(task["id"]).run_round().solution_fit
    assert [row.candidate for row in first.recommendations] == ["alpha"]
    assert first.recommendations[0].advantages[0].measures[0].metric == FitMetric(
        amount=300, unit="seconds"
    )
    assert first.gaps[0].candidates == ["beta"] and first.gaps[0].status == "unknown"
    assert first.dimensions["质量记录"].scope == "excluded"

    with session_scope() as session:
        version_id = UUID(task["requirement_version_id"])
        omitted = assess(Card(project_codes=["rd1"]), version_id, [])
        with pytest.raises(IdentityError, match="需求卡"):
            publish_report(
                session,
                ids["owner"],
                version_id,
                {"solution_fit": omitted.model_dump(mode="json")},
                [],
                diagnosis_status="complete",
            )
        report = publish_report(
            session,
            ids["owner"],
            version_id,
            {"solution_fit": first.model_dump(mode="json")},
            [],
            diagnosis_status="complete",
        )
        path = f"{API}/reports/{report.report_id}/versions/{report.version_no}"

    register(
        "beta",
        "summary_project_filter",
        "beta不支持按查看人过滤授权项目。",
        "不支持",
        document_id=old_beta["document_id"],
    )
    run_pending()
    current = execution_for(task["id"]).run_round().solution_fit
    assert current.gaps[0].status == "unsupported"
    assert owner.get(path + "/audiences").json()["solution_fit"]["gaps"][0]["status"] == "unknown"
    assert owner.get(path).json()["sections"]["solution_fit"]["gaps"][0]["status"] == "unknown"

    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "field", field_ref, False, None, "test")
    assert owner.get(path).status_code == 404
    assert owner.get(path + "/audiences").status_code == 404
    after = execution_for(task["id"]).run_round().solution_fit
    assert after.recommendations == []
    assert all(ref.filename != "alpha-summary_project_filter.md" for ref in after.evidence.values())


@pytest.mark.parametrize("status", ["no_result", "ok"])
def test_catalog_evidence_limits_direct_reuse_without_erasing_supported_cells(status):
    from app.modules.diagnosis.execution import DiagnosisRun
    from app.modules.diagnosis.execution_types import DiagnosisInput, ToolResult, ToolScope
    from app.modules.governance.extractor import _extract_solution_change

    confirmed = card(
        ("进度汇总", "required"), data_categories=["milestone"], expected_outputs=["reuse"]
    )
    source = candidate("alpha", ("cross_project_summary", scope(), "supported"))
    request = DiagnosisInput(task_id=uuid4(), requirement_version_id=uuid4(), card=confirmed)

    def execute(expert, call):
        return ToolResult(
            status=status if expert == "assets" else "ok",
            scope=ToolScope(project_codes=["rd1"]),
            data={"candidate_sources": [source.model_dump(mode="json")]}
            if expert == "solutions"
            else {},
        )

    result = DiagnosisRun(request, execute).run()
    fit = result.solution_fit
    validate_snapshot(fit)
    assert fit.rows[0].cells["alpha"].status == "supported"
    assert bool(fit.recommendations) == (status == "ok")
    assert fit.candidates["alpha"].direct_reuse == (status == "ok")
    assert _extract_solution_change(result).delivery_mode == (
        "direct_reuse" if status == "ok" else "unknown"
    )
    if status != "ok":
        assert any("目录" in message for message in fit.limitations)
        assert result.clarification and "目录" in result.clarification
