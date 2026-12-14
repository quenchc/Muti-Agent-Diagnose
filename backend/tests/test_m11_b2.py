import pytest
from test_m10_b4_scheduler import setup_queue  # noqa: F401
from test_resources import workbench  # noqa: F401


def test_acceptance_rejects_unknown_group_even_with_sixty_questions(setup_queue):  # noqa: F811
    from decimal import Decimal

    from test_m10_b6_results import prepare_set

    from app.database import session_scope
    from app.modules.evaluation.models import Plan
    from app.modules.evaluation.scheduler import prepare
    from app.modules.identity.errors import IdentityError

    _, users, _ = setup_queue
    actor = users["owner"]
    plan = prepare_set(actor, "acceptance", 90)
    with session_scope() as session:
        saved = session.get(Plan, plan)
        items = [*saved.items[:-1], {**saved.items[-1], "group": "other"}]
        with pytest.raises(IdentityError) as error:
            prepare(session, actor, saved.release_id, "v1", items, spending_limit=Decimal("1"))
        assert error.value.status == 422


def test_review_export_requires_all_cases_and_exact_proposals(tmp_path):
    from tools.m10_b2_contracts import merge
    from tools.m10_b2_seed import generate
    from tools.m11_b2 import import_reviews

    pack = generate()
    case = next(c for c in pack.cases if c.control == "missing")
    proposal = merge(case, [])
    row = {
        "proposal_hash": proposal.fingerprint,
        "reviewer": "test",
        "note": "control",
        "decisions": {k: v.value for k, v in proposal.fields.items() if v.review},
    }
    target = tmp_path / "reviews"
    for records in ({}, {case.id: {**row, "proposal_hash": "old"}}, {case.id: row, "extra": row}):
        with pytest.raises(ValueError):
            import_reviews(pack, {case.id: proposal}, records, target)
        assert not target.exists()
    import_reviews(pack, {case.id: proposal}, {case.id: row}, target)
    assert (target / f"{case.id}.json").exists()
    with pytest.raises(FileExistsError):
        import_reviews(pack, {case.id: proposal}, {case.id: row}, target)


def test_review_page_cannot_execute_source_markup():
    from tools.m11_b2 import render

    assert "</script><img" not in render([{"prompt": "</script><img src=x>"}])


def test_full_queue_does_not_recount_capacity_per_waiting_task(workbench):  # noqa: F811
    from sqlalchemy import event
    from test_diagnosis_lifecycle import _submit

    from app.database import get_engine, session_scope
    from app.modules.diagnosis import queue

    ids = [_submit(workbench[0]["owner"], title=f"字段{i}") for i in range(7)]
    counts = []

    def count_queries(conn, cursor, statement, *args):
        if "count(" in statement.lower() and "diagnosis_task" in statement:
            counts.append(statement)

    with session_scope() as a, session_scope() as b, session_scope() as c:
        assert [queue._claim(lease).task_id for lease in (a, b, c)] == ids[:3]
        engine = get_engine()
        event.listen(engine, "before_cursor_execute", count_queries)
        try:
            with session_scope() as other:
                assert queue._claim(other) is None
        finally:
            event.remove(engine, "before_cursor_execute", count_queries)
        assert len(counts) <= 1


def test_controls_keep_failure_and_reject_partial_or_skipped_evidence():
    from xml.etree import ElementTree as ET

    from tools.m10_b8 import evidence
    from tools.m11_controls import CHECKS, control_xml

    suite = ET.Element("testsuite")
    for node in CHECKS:
        path, name = node.split("::")
        case = ET.SubElement(suite, "testcase", name=name, classname=path[:-3].replace("/", "."))
        if CHECKS[node] == "approval":
            ET.SubElement(case, "failure")
    record = evidence(control_xml(suite, "v1", "c" * 40))
    assert record["checks"] == {"permissions": True, "revocation": True, "approval": False}
    with pytest.raises(ValueError):
        control_xml(suite, "v1", "dirty")
    ET.SubElement(case, "skipped")
    with pytest.raises(ValueError):
        control_xml(suite, "v1", "c" * 40)
    suite.remove(case)
    with pytest.raises(ValueError):
        control_xml(suite, "v1", "c" * 40)
