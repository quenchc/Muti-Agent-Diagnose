from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from test_data_batches import data_workspace, register  # noqa: F401
from test_diagnosis_intake import create, edit
from test_knowledge import ADMIN, knowledge_workbench, resource_workbench, upload  # noqa: F401
from test_knowledge_retrieval import _published, _stub_models
from test_resources import API, workbench  # noqa: F401

from app.database import session_scope
from app.modules.assets.batch_store import read_manifest, set_current_batch
from app.modules.assets.preview import PreviewConfig, save_preview_config
from app.modules.diagnosis import execution, execution_tools
from app.modules.diagnosis.execution import DiagnosisRun
from app.modules.diagnosis.execution_types import DiagnosisInput, PreviewCall, ToolResult, ToolScope
from app.modules.diagnosis.fit_types import FitScope
from app.modules.diagnosis.lookup import PolicyFinding, SourceProof
from app.modules.diagnosis.models import DiagnosisEvent
from app.modules.diagnosis.progress import ClauseRef
from app.modules.diagnosis.schemas import Card, Item
from app.modules.diagnosis.solution_fit import fact_key, requirements
from app.modules.identity import admin
from app.modules.identity.models import Account
from app.modules.knowledge.index import run_pending
from app.modules.knowledge.queue import process_next
from app.modules.resources.service import publish_report


def request(*items):
    return DiagnosisInput(
        task_id=uuid4(),
        requirement_version_id=uuid4(),
        card=Card(project_codes=["rd1"], items=list(items)),
    )


def item(text, priority="required", **kw):
    return Item(text=text, priority=priority, **kw)


def policy_proof(origin=None, document_id=None):
    return SourceProof(
        document_id=document_id or uuid4(),
        origin=origin,
        ref=ClauseRef(version_id=uuid4(), region_id="r1"),
    )


def result(*, policies=(), passages=()):
    return ToolResult(
        status="ok",
        scope=ToolScope(project_codes=["rd1"]),
        data={
            "policies": [policy.model_dump(mode="json") for policy in policies],
            "passages": list(passages),
        },
    )


def policy(req, row, *proofs, status="verified", value="仅项目经理可查看客户明细"):
    condition = requirements(req.card)[row].conditions[0]
    return PolicyFinding(
        key=condition.key,
        scope=FitScope(project_code="rd1"),
        status=status,
        value=value,
        proofs=list(proofs),
    )


def test_last_lookup_prioritizes_permission_and_duplicate_summary_does_not_advance():
    req = request(
        item("展示字段甲", "negotiable"),
        item("展示字段乙", "negotiable"),
        item("查看客户明细的权限依据", fit_dimension="权限隔离"),
    )
    calls = []

    def run_tool(expert, call):
        calls.append((expert, call))
        return result(passages=[{"text": "系统支持汇总", "version_id": str(uuid4())}])

    output = DiagnosisRun(req, run_tool).run(lookup_budget=1)
    assert {role for role, _ in calls[:3]} == {"solutions", "compliance", "assets"}
    assert len(calls) == 4 and calls[-1][0] == "compliance"
    assert "查看客户明细" in calls[-1][1].query
    assert output.stop_reason == "no_progress"
    (trial,) = output.history
    assert trial.target.priority == "permission" and trial.change is None
    assert {gap.label for gap in output.unresolved} >= {
        "展示字段甲",
        "展示字段乙",
        "查看客户明细的权限依据",
    }
    assert "查看客户明细" in output.clarification


def test_new_policy_records_changed_conclusion_and_preserves_unresolved_fields():
    req = request(item("展示字段甲", "negotiable"), item("查看客户明细的权限依据"))
    proof = policy_proof()

    def run_tool(expert, call):
        if expert == "compliance" and "查看客户明细" in call.query:
            return result(policies=[policy(req, 1, proof)])
        return result()

    output = DiagnosisRun(req, run_tool).run(lookup_budget=1)
    (trial,) = output.history
    assert trial.change == "fact_verified"
    assert trial.before.status == "unknown" and trial.after.status == "verified"
    assert trial.after.value == "仅项目经理可查看客户明细"
    assert trial.after.evidence == [proof.ref]
    assert {gap.label for gap in output.unresolved} == {"展示字段甲"}
    assert output.stop_reason == "budget" and output.clarification


def test_two_sources_require_distinct_reviewed_origins_and_document_lineages():
    req = request(item("查看客户明细的权限依据", min_sources=2))
    first = policy_proof("policy-team")
    copies = [
        policy_proof("policy-team"),
        policy_proof("other-team", first.document_id),
        policy_proof(),
    ]

    def run(second):
        def run_tool(expert, call):
            if expert != "compliance":
                return result()
            proofs = [first, second] if "查看客户明细" in call.query else [first]
            return result(policies=[policy(req, 0, *proofs)])

        return DiagnosisRun(req, run_tool).run()

    for copy in copies:
        output = run(copy)
        assert output.stop_reason == "no_progress"
        assert output.history[0].after.source_count == 1

    output = run(policy_proof("security-team"))
    assert output.stop_reason == "sufficient" and output.unresolved == []
    (trial,) = output.history
    assert trial.change == "independent_source"
    assert (trial.before.source_count, trial.after.source_count) == (1, 2)


def test_sufficient_initial_evidence_stops_before_any_lookups():
    req = request(item("查看客户明细的权限依据"))

    def run_tool(expert, call):
        return (
            result(policies=[policy(req, 0, policy_proof())])
            if expert == "compliance"
            else result()
        )

    output = DiagnosisRun(req, run_tool).run()
    assert output.stop_reason == "sufficient" and not output.history


def test_mandatory_review_goes_to_compliance_before_an_ordinary_requirement():
    req = request(item("每周更新"), item("必须经信息安全部门审批后上线"))
    output = DiagnosisRun(req, lambda *_: result()).run(lookup_budget=1)
    (trial,) = output.history
    assert (trial.target.expert, trial.target.priority) == ("compliance", "review")
    assert "信息安全部门" in trial.target.label


def test_round_cap_keeps_the_fifth_unresolved_question():
    req = request(*(item(f"客户明细访问权限条件{n}") for n in range(5)))

    def run_tool(expert, call):
        if expert == "compliance":
            for index, row in enumerate(requirements(req.card)):
                if row.text in call.query:
                    return result(policies=[policy(req, index, policy_proof())])
        return result()

    output = DiagnosisRun(req, run_tool).run()
    assert [row.round for row in output.history] == [1, 2, 3, 4]
    assert [gap.label for gap in output.unresolved] == ["客户明细访问权限条件4"]
    assert output.stop_reason == "round_limit" and output.clarification


@pytest.mark.parametrize("scenario", ["duplicate", "policy", "independent"])
def test_worker_lookup_report_and_current_permissions(knowledge_workbench, monkeypatch, scenario):  # noqa: F811
    _stub_models(monkeypatch)
    actors, ids, _ = knowledge_workbench
    editor, owner = actors["operator"], actors["owner"]
    with session_scope() as session:
        field = admin.create_field(
            session,
            session.get(Account, ids["operator"]),
            "rd1",
            "lookup_policy",
            "明细权限依据",
            "restricted",
            "test",
        )
        field_ref = str(field.id)
        for actor in ("operator", "owner"):
            admin.set_grant(session, None, ids[actor], "field", field_ref, True, None, "test")

    label = "查看客户明细的权限依据"
    url, intake = create(owner, text="诊断 rd1 看板是否可以复用")
    intake = edit(
        owner,
        url,
        intake,
        audience_context="项目经理复盘",
        expected_outputs=["reuse"],
        data_categories=["milestone"],
        across_projects=False,
        items=[
            {"text": "展示字段甲", "priority": "negotiable"},
            {"text": "展示字段乙", "priority": "negotiable"},
            {
                "text": label,
                "priority": "required",
                "min_sources": 2 if scenario == "independent" else 1,
            },
        ],
    )
    response = owner.post(url + "/confirm", json={"revision": intake["revision"]})
    assert response.status_code == 201, response.text
    task = response.json()["task"]
    worker = execution.execution_for(task["id"])
    requirement = next(row for row in requirements(worker.request.card) if row.text == label)
    key = fact_key(requirement.conditions[0].key, requirement.scopes[0])
    audience_rule = "仅项目经理可查看客户明细。"

    def register_policy(origin, value=audience_rule):
        reply = upload(editor, f"{origin}.md", value.encode(), required_fields="lookup_policy")
        assert reply.status_code == 201, reply.text
        version = reply.json()[0]
        assert process_next()
        path = f"{ADMIN}/versions/{version['id']}"
        detail = editor.get(path).json()
        region = detail["regions"][0]["id"]
        checked = editor.patch(
            f"{path}/regions/{region}",
            json={"revision": detail["revision"], "source_origin": origin},
        )
        assert checked.status_code == 200, checked.text
        publication = editor.post(
            path + "/publish", json={"revision": checked.json()["revision"], "region_ids": [region]}
        )
        assert publication.status_code == 200, publication.text
        statement = editor.post(
            path + "/source-statements",
            json={
                "topic": "access",
                "fact_key": key,
                "source_kind": "policy",
                "region_id": region,
                "value": value,
                "quote": value,
                "valid_from": "2026-01-01",
            },
        )
        assert statement.status_code == 201, statement.text
        run_pending()
        return version["id"]

    _published(editor, "summary-original.md", "看板支持汇总。", process_next)
    register_policy("summary-copy", "看板支持汇总。")
    display_spec = register_policy("display-spec", "系统可以展示客户明细。")
    hidden = display_spec if scenario == "duplicate" else register_policy("security-office")
    if scenario == "independent":
        register_policy("policy-office")

    calls = []
    execute = execution.execute_tool
    retrieve = execution_tools.knowledge

    def observe(
        session, actor, request, manifest, expert, call, *, target=None, retrieved_only=False
    ):
        if target is not None:
            calls.append((expert, target))
        return execute(
            session,
            actor,
            request,
            manifest,
            expert,
            call,
            target=target,
            retrieved_only=retrieved_only,
        )

    def first_pass_misses_clause(*args, target=None):
        found = retrieve(*args, target=target)
        if target is None:
            found.evidence_refs = [
                ref for ref in found.evidence_refs if str(ref.version_id) != hidden
            ]
            found.data["passages"] = [
                row
                for row in found.data.get("passages", [])
                if row["citation"]["version_id"] != hidden
            ]
        return found

    monkeypatch.setattr(execution_tools, "knowledge", first_pass_misses_clause)
    monkeypatch.setattr(execution, "execute_tool", observe)
    output = worker.run(lookup_budget=1)
    (trial,) = output.history
    assert calls == [("compliance", trial.target)] and trial.target.label == label
    expected = {"duplicate": None, "policy": "fact_verified", "independent": "independent_source"}
    assert trial.change == expected[scenario]
    fields = {"展示字段甲", "展示字段乙"}
    assert {gap.label for gap in output.unresolved} == (
        fields | {label} if scenario == "duplicate" else fields
    )
    with session_scope() as session:
        entries = session.scalars(
            select(DiagnosisEvent.payload)
            .where(
                DiagnosisEvent.task_id == UUID(task["id"]),
            )
            .order_by(DiagnosisEvent.sequence)
        ).all()
        assert [event["status"] for event in entries if event["kind"] == "lookup"] == [
            "running",
            "no_progress" if scenario == "duplicate" else "completed",
        ]
        report = publish_report(
            session,
            ids["owner"],
            worker.request.requirement_version_id,
            output.report_sections(),
            [],
            diagnosis_status="complete",
        )
        path = f"{API}/reports/{report.report_id}/versions/{report.version_no}"
    checked = owner.get(path + "/audiences")
    assert checked.status_code == 200, checked.text
    lookup = checked.json()["targeted_lookup"]
    assert lookup == output.report_sections()["targeted_lookup"]
    assert checked.json()["lookup_sources"]
    assert all(
        owner.get(link["url"]).status_code == 200
        for link in checked.json()["lookup_sources"].values()
    )
    if scenario == "duplicate":
        assert lookup["stop_reason"] == "no_progress"
        assert trial.after.evidence == []
        assert hidden in {str(ref.version_id) for ref in trial.inspected}
        assert label in owner.get(f"{API}/diagnoses/{task['id']}").json()["clarification"]["text"]
    else:
        assert trial.after.value == audience_rule
        assert hidden in {str(ref.version_id) for ref in trial.after.evidence}
        assert trial.after.source_count == requirement.min_sources
        with session_scope() as session:
            admin.set_grant(session, None, ids["owner"], "field", field_ref, False, None, "test")
        assert owner.get(path).status_code == 404
        assert owner.get(path + "/audiences").status_code == 404


def test_preview_lookup_report_checks_fields_and_omits_sample_rows(data_workspace, monkeypatch):  # noqa: F811
    actors, ids = data_workspace
    owner = actors["owner"]
    register("confirmed")
    with session_scope() as session:
        set_current_batch(session, ["rd1"], "confirmed")
        save_preview_config(
            session, "milestone", PreviewConfig(columns=["milestone_no", "owner_ref"])
        )
        field = admin.create_field(
            session,
            session.get(Account, ids["operator"]),
            "rd1",
            "owner_ref",
            "责任人",
            "restricted",
            "test",
        )
        field_ref = str(field.id)
        admin.set_grant(session, None, ids["owner"], "field", field_ref, True, None, "test")
    url, intake = create(owner, text="诊断 rd1 里程碑能否复用")
    intake = edit(
        owner,
        url,
        intake,
        audience_context="研发复盘",
        expected_outputs=["preview"],
        items=[{"text": "核对里程碑", "priority": "required"}],
    )
    submitted = owner.post(url + "/confirm", json={"revision": intake["revision"]})
    assert submitted.status_code == 201, submitted.text
    worker = execution.execution_for(submitted.json()["task"]["id"])
    execute = execution.execute_tool

    def preview_second_pass(
        session, actor, request, manifest, expert, call, *, target=None, retrieved_only=False
    ):
        if retrieved_only and call.tool == "preview":
            return ToolResult(status="no_result", scope=ToolScope())
        return execute(
            session,
            actor,
            request,
            manifest,
            expert,
            call,
            target=target,
            retrieved_only=retrieved_only,
        )

    monkeypatch.setattr(execution, "execute_tool", preview_second_pass)
    output = worker.run(lookup_budget=1)
    (trial,) = output.history
    assert trial.target.expert == "assets" and trial.change == "fact_verified"
    (reference,) = trial.after.evidence
    assert reference.asset_version == "ms-v1" and reference.row_ref is None
    assert "owner_ref" in trial.after.asset_fields
    with session_scope() as session:
        report = publish_report(
            session,
            ids["owner"],
            worker.request.requirement_version_id,
            output.report_sections(),
            [],
            diagnosis_status="incomplete",
            data_batch_fields={},
        )
        path = f"{API}/reports/{report.report_id}/versions/{report.version_no}"
    assert owner.get(path).status_code == 200
    with session_scope() as session:
        admin.set_grant(session, None, ids["owner"], "field", field_ref, False, None, "test")
        save_preview_config(session, "milestone", PreviewConfig(columns=["owner_ref"]))
        manifest = read_manifest(session, ids["owner"], ["rd1"], "confirmed")
        restricted_preview = execution_tools.preview(
            session,
            ids["owner"],
            worker.request,
            manifest,
            PreviewCall(asset="milestone", project_code="rd1"),
        )
        assert (
            restricted_preview.status == "insufficient" and restricted_preview.evidence_refs == []
        )
    assert owner.get(path).status_code == 404
