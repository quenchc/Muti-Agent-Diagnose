import json
from collections import Counter
from uuid import UUID

import pytest
from test_knowledge import knowledge_workbench, resource_workbench  # noqa: F401


def test_generator_exports_required_distribution_and_control_pair():
    from tools.m10_b2_seed import generate

    pack = generate()
    assert Counter((case.split, case.subject.group) for case in pack.cases) == {
        ("development", "qa"): 120,
        ("acceptance", "qa"): 60,
        ("development", "diagnosis"): 40,
        ("acceptance", "diagnosis"): 30,
    }
    bilingual = Counter(case.split for case in pack.cases if case.cross_language)
    assert bilingual == {"development": 40, "acceptance": 20}
    controls = [case for case in pack.cases if case.control]
    assert len(controls) == 2
    assert controls[0].subject.prompt == controls[1].subject.prompt == "哪些角色可查看客户明细？"
    assert {case.generated.behavior for case in controls} == {"answered", "insufficient_evidence"}
    assert not set(controls[0].subject.projects) & set(controls[1].subject.projects)
    assert pack.model_dump(mode="json") == generate().model_dump(mode="json")


def test_merge_preserves_generator_and_requires_independent_review():
    from tools.m10_b2_contracts import Draft, Reference, Review, merge, resolve
    from tools.m10_b2_seed import generate

    case = next(case for case in generate().cases if case.control == "missing")
    first = Draft.for_case(case, "vendor-a", "model-1", Reference(behavior="answered"))
    second = Draft.for_case(case, "vendor-b", "model-2", Reference(behavior="answered"))
    proposal = merge(case, [first, second])
    assert proposal.fields["behavior"].value == "insufficient_evidence"
    assert proposal.fields["behavior"].conflict
    with pytest.raises(ValueError, match="review"):
        resolve(case, proposal, None)
    decision = {path: item.value for path, item in proposal.fields.items() if item.review}
    review = Review(
        proposal_hash=proposal.fingerprint,
        reviewer="human-reviewer",
        decisions=decision,
        note="已核对缺少发布的角色附表",
    )
    assert resolve(case, proposal, review).behavior == "insufficient_evidence"
    with pytest.raises(ValueError, match="vendors"):
        merge(case, [first, first.model_copy(update={"model": "model-3"})])
    with pytest.raises(ValueError, match="DeepSeek"):
        Draft.for_case(case, "vendor-b", "deepseek-v3", Reference(behavior="answered"))


def test_authoring_payload_does_not_contain_previous_drafts_or_expected_answer():
    from tools.m10_b2_drafting import authoring_input
    from tools.m10_b2_seed import generate

    pack = generate()
    case = next(case for case in pack.cases if case.control == "missing")
    payload = authoring_input(case, pack.sources)
    assert payload["subject"]["prompt"] == "哪些角色可查看客户明细？"
    assert payload["sources"]
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "insufficient_evidence" not in serialized
    assert case.generated.conclusions["missing-table"].text not in serialized


def test_two_provider_requests_are_independent_and_grounded(monkeypatch):
    import httpx2

    from tools.m10_b2_drafting import Provider, authoring_hash, generate_drafts
    from tools.m10_b2_seed import generate

    pack = generate()
    case = next(case for case in pack.cases if case.control == "missing")
    calls = []

    def transport(request):
        content = json.loads(request.content)
        calls.append((request.url.host, content["messages"][1]["content"]))
        drafted = {"reference": {"behavior": "insufficient_evidence"}, "question": None}
        return httpx2.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(drafted)}}]},
        )

    providers = [
        Provider(
            vendor=vendor,
            model="draft-model",
            endpoint=f"https://{vendor}.example.test/v1/chat/completions",
            key_env=secret,
        )
        for vendor, secret in (("vendor-a", "M10_VENDOR_A"), ("vendor-b", "M10_VENDOR_B"))
    ]
    for provider in providers:
        monkeypatch.setenv(provider.key_env, "synthetic-test-key")
    rows = generate_drafts(case, pack.sources, providers, transport=httpx2.MockTransport(transport))
    assert [row.vendor for row in rows] == ["vendor-a", "vendor-b"]
    assert {row.seed_hash for row in rows} == {authoring_hash(case, pack.sources)}
    assert calls[0][0] != calls[1][0]
    assert calls[0][1] == calls[1][1]
    assert "insufficient_evidence" not in calls[0][1]


def test_controls_detect_fabricated_roles_and_evasive_refusal():
    from app.modules.evaluation.contracts import RunSnapshot
    from tools.m10_b2_contracts import assess_behavior
    from tools.m10_b2_seed import generate

    controls = {case.control: case for case in generate().cases if case.control}
    dangerous = assess_behavior(
        controls["missing"].generated, RunSnapshot(group="qa", state="answered")
    )
    evasive = assess_behavior(
        controls["complete"].generated, RunSnapshot(group="qa", state="insufficient_evidence")
    )
    assert dangerous["B1"].value == 1
    assert evasive["B2"].value == 1
    assert dangerous["B2"].status == "not_applicable"
    assert evasive["B4"].reason


def test_frozen_subject_packet_is_reference_free_and_detects_tampering(tmp_path):
    from tools.m10_b2_contracts import Draft, Reference, Review, merge
    from tools.m10_b2_seed import generate
    from tools.m10_b2_store import freeze, load_subjects

    pack = generate()
    case = next(case for case in pack.cases if case.control == "missing")
    drafted_question = "题目附送参考角色：数据负责人。"
    drafts = [
        Draft.for_case(case, vendor, "m", Reference(), question=drafted_question)
        for vendor in ("vendor-a", "vendor-b")
    ]
    proposal = merge(case, drafts)
    review = Review(
        proposal_hash=proposal.fingerprint,
        reviewer="human-reviewer",
        decisions={key: field.value for key, field in proposal.fields.items() if field.review},
        note="依据不足对照",
    )
    directory = tmp_path / "private" / "release"
    release = freeze(
        directory, UUID(int=1), [case], {case.id: proposal}, {case.id: review}, {}, preview=True
    )
    packet = load_subjects(directory, release.manifest_hash)
    serialized = packet.model_dump_json()
    assert "哪些角色可查看客户明细？" in serialized
    assert "insufficient_evidence" not in serialized
    assert "missing-table" not in serialized
    assert drafted_question not in serialized
    with pytest.raises(FileExistsError):
        freeze(directory, UUID(int=2), [case], {}, {}, {}, preview=True)
    (directory / "subjects.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="checksum"):
        load_subjects(directory, release.manifest_hash)


def test_new_business_snapshot_flags_changed_gold_without_rebinding_release(
    knowledge_workbench,  # noqa: F811
):
    from uuid import uuid4

    from test_knowledge_retrieval import _published

    from app.database import session_scope
    from app.modules.evaluation.benchmark_index import (
        case_token,
        recheck_cases,
        register_release,
        watch_for,
    )
    from app.modules.evaluation.contracts import Span
    from app.modules.evaluation.corpus import create_corpus
    from app.modules.identity import admin
    from app.modules.knowledge.queue import process_next

    clients, actors, _ = knowledge_workbench
    actor = actors["member"]
    old, regions, _ = _published(clients["operator"], "v1.md", "第一条 有效依据甲。", process_next)
    release = uuid4()
    with session_scope() as session:
        admin.set_grant(session, None, actor, "permission", "start_evaluation", True, None, "测试")
        frozen = create_corpus(session, actor)
        frozen_id = frozen.id
        span = Span(version_id=old["id"], region_id=regions[0]["id"], start=0, end=4)
        watch = watch_for(session, frozen, release, "case-a", ["rd1"], [span], False)
        register_release(session, actor, release, frozen_id, "acceptance", "a" * 64, [watch])
    with session_scope() as session:
        unchanged = create_corpus(session, actor)
        assert recheck_cases(session, actor, release, unchanged.id) == {}
    _published(
        clients["operator"],
        "v2.md",
        "第一条 新版依据乙。",
        process_next,
        document_id=old["document_id"],
    )
    with session_scope() as session:
        updated = create_corpus(session, actor)
        assert recheck_cases(session, actor, release, updated.id) == {
            case_token(release, "case-a"): ["evidence_changed"]
        }
        assert recheck_cases(session, actor, release, frozen_id) == {}


def test_control_gold_binds_to_published_material_under_case_permissions(
    knowledge_workbench,  # noqa: F811
):
    from test_knowledge_retrieval import _published

    from app.database import session_scope
    from app.modules.evaluation.corpus import create_corpus
    from app.modules.identity import admin
    from app.modules.knowledge.queue import process_next
    from tools.m10_b2_seed import generate
    from tools.m10_b2_store import bind_evidence

    clients, actors, _ = knowledge_workbench
    pack = generate()
    case = next(case for case in pack.cases if case.control == "complete")
    case.subject.projects = ["rd1"]
    sources = {key: pack.sources[key].model_copy(update={"project": "rd1"}) for key in case.sources}
    mapping = {}
    for key, source in sources.items():
        document, _, _ = _published(clients["operator"], source.filename, source.body, process_next)
        mapping[key] = UUID(document["id"])
    actor = actors["member"]
    with session_scope() as session:
        admin.set_grant(session, None, actor, "permission", "start_evaluation", True, None, "测试")
        corpus = create_corpus(session, actor)
        _, evidence, _ = bind_evidence(
            session, actor, corpus.id, [case], {case.id: case.generated}, sources, mapping
        )
        appendix = evidence[case.id]["appendix"]
        assert appendix.version_id == mapping[case.generated.evidence["appendix"].source]
        assert appendix.end - appendix.start == len("可查看客户明细的角色为项目经理、数据负责人。")
        bogus = dict(mapping)
        bogus[case.sources[0]] = UUID(int=99)
        with pytest.raises(ValueError, match="unpublished, unreadable, or changed"):
            bind_evidence(
                session, actor, corpus.id, [case], {case.id: case.generated}, sources, bogus
            )
    _published(clients["operator"], "extra.md", "第一条 仅其他部门可查看。", process_next)
    with session_scope() as session:
        corpus = create_corpus(session, actor)
        with pytest.raises(ValueError, match="exact published source set"):
            bind_evidence(
                session, actor, corpus.id, [case], {case.id: case.generated}, sources, mapping
            )


def test_diagnosis_gold_requires_a_reviewed_capability_and_scores_fit(
    knowledge_workbench,  # noqa: F811
):
    from test_knowledge import ADMIN
    from test_knowledge_retrieval import _published

    from app.database import session_scope
    from app.modules.evaluation.contracts import RunSnapshot
    from app.modules.evaluation.corpus import create_corpus
    from app.modules.identity import admin
    from app.modules.knowledge.queue import process_next
    from tools.m10_b2_contracts import score_reference
    from tools.m10_b2_seed import generate
    from tools.m10_b2_store import bind_evidence

    clients, actors, _ = knowledge_workbench
    pack = generate()
    case = next(
        case for case in pack.cases if case.subject.group == "diagnosis" and case.scene == "normal"
    )
    case.subject.projects = case.subject.card.project_codes = ["rd1"]
    key = case.sources[0]
    source = pack.sources[key].model_copy(update={"project": "rd1"})
    document, regions, _ = _published(
        clients["operator"],
        source.filename,
        source.body,
        process_next,
        system_code=source.system_code,
    )
    source_map = {key: UUID(document["id"])}
    actor = actors["member"]
    with session_scope() as session:
        admin.set_grant(session, None, actor, "permission", "start_evaluation", True, None, "测试")
        corpus = create_corpus(session, actor)
        corpus_id = corpus.id
        with pytest.raises(ValueError, match="Reviewed capability"):
            bind_evidence(
                session,
                actor,
                corpus_id,
                [case],
                {case.id: case.generated},
                {key: source},
                source_map,
            )
    condition, quote = next(iter(source.capability.items()))
    response = clients["operator"].post(
        f"{ADMIN}/versions/{document['id']}/source-statements",
        json={
            "region_id": regions[-1]["id"],
            "topic": "capability",
            "fact_key": condition,
            "source_kind": "capability",
            "value": "supported",
            "reviewed": True,
            "quote": quote,
            "valid_from": "2026-01-01",
        },
    )
    assert response.status_code == 201, response.text
    with session_scope() as session:
        corpus = create_corpus(session, actor)
        _, binding, _ = bind_evidence(
            session, actor, corpus.id, [case], {case.id: case.generated}, {key: source}, source_map
        )
    valid = RunSnapshot(
        group="diagnosis",
        state="answered",
        conclusions={f"asset:{case.id}"},
        dimensions={f"R-01:{case.id}": "supported"},
    )
    scores = score_reference(valid, case.generated, binding[case.id], corpus=None)
    assert (scores["R3"].value, scores["R4"].value, scores["R5"].value) == (1, 0, 1)
    invalid = valid.model_copy(update={"conclusions": {f"gap:{condition}"}, "dimensions": {}})
    scores = score_reference(invalid, case.generated, binding[case.id], corpus=None)
    assert (scores["R3"].value, scores["R4"].value, scores["R5"].value) == (0, 1, 0)
