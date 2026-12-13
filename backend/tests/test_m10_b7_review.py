from uuid import uuid4

import pytest
from test_m10_b4_scheduler import score, setup_queue, submit  # noqa: F401
from test_resources import workbench  # noqa: F401

from app.modules.evaluation import scheduler
from app.modules.evaluation.contracts import Result

URL = "/api/v1/evaluation/batches/"
RULE = {"case": 0.8, "mean": 0.9, "rate": 0.8}


def rows(group, n):
    return [
        {"id": str(uuid4()), "group": group, "metrics": {"F1": {"status": "ok", "value": 1}}}
        for _ in range(n)
    ]


@pytest.mark.parametrize("qa,diag,a,b", [(43, 7, 9, 2), (0, 1, 0, 1)])
def test_sample(qa, diag, a, b):
    from app.modules.evaluation.human import sample

    cases = rows("qa", qa) + rows("diagnosis", diag) + rows("qa", 2)
    cases[-1]["metrics"]["F1"]["value"] = 0
    cases[-2]["metrics"]["F1"] = {"status": "scoring_failed"}
    tasks = sample(cases, {"qa": {"F1": RULE}, "diagnosis": {"F1": RULE}})
    assert len(tasks) == a + b + 2
    assert [tasks[c["id"]] for c in cases[-2:]] == ["required", "required"]
    assert sum(tasks.get(c["id"]) == "random" for c in cases[:qa]) == a


def test_calibration(setup_queue):  # noqa: F811
    clients, accounts, plans = setup_queue
    owner = accounts["owner"]
    batch = submit(owner, plans[owner])["id"]
    for _ in range(2):
        scheduler.run_next(score)
    url = URL + str(batch)

    def post(action, **body):
        return clients["owner"].post(
            url + "/review", headers={"X-CXO-Account": str(owner)}, json={"action": action, **body}
        )

    assert post("start", candidates={"qa": {"F1": 0.8}}).status_code == 200
    task = clients["owner"].get(url + "/review").json()["tasks"][0]
    link = url + "/review/" + task["id"]
    for _ in range(2):
        blind = clients["owner"].get(link).json()
        assert set(blind) == {"question", "answer", "reference", "context", "citations", "metrics"}
        assert post("judge", case_id=task["id"], opinions={}).status_code == 422
    assert clients["owner"].get(url).status_code == 404
    body = dict(case_id=task["id"], opinions={"F1": {"passed": True, "basis": "原文支持"}})
    assert post("judge", **body).status_code == 200
    assert post("judge", **body).status_code == 422
    assert post("note", case_id=task["id"], reason="核对完成").status_code == 200
    shown = clients["owner"].get(link).json()
    assert shown["automatic"]["F1"]["value"] == 1
    assert shown["review"]["notes"][0]["reason"] == "核对完成"


def test_repair(setup_queue):  # noqa: F811
    clients, accounts, plans = setup_queue
    owner = accounts["owner"]
    batch = submit(owner, plans[owner])["id"]

    def initial(job, guard):
        run, _ = score(job, guard)
        return (
            run,
            {"F1": Result(status="scoring_failed", reason="timeout"), "R1": Result(value=1)},
            {"reference": {}, "spans": {}},
        )

    for _ in range(2):
        scheduler.run_next(initial)
    url = URL + str(batch)
    data = clients["owner"].get(url).json()
    case = data["cases"][0]
    assert data["groups"]["qa"]["metrics"]["F1"]["missing"] == 1

    def retry():
        return clients["owner"].post(
            url + "/repair",
            json={"case_id": case["id"], "metric": "F1", "request_id": str(uuid4())},
            headers={"X-CXO-Account": str(owner)},
        )

    assert retry().status_code == 200
    assert retry().status_code == 422

    def repair(job, guard):
        assert job.metric == "F1" and job.snapshot["run"]["state"] == "answered"
        run, _ = score(job, guard)
        return run, {"F1": Result(value=0.75)}

    assert scheduler.run_next(repair)
    assert retry().status_code == 422
    data = clients["owner"].get(url).json()
    assert data["cases"][0]["metrics"]["R1"]["value"] == 1
    assert data["groups"]["qa"]["metrics"]["F1"]["score"] == 0.75


def test_expansion_and_dispute(setup_queue):  # noqa: F811
    from test_m10_b6_results import prepare_set

    from app.database import session_scope
    from app.modules.evaluation.models import Batch

    clients, accounts, _ = setup_queue
    owner = accounts["owner"]
    batch = submit(owner, prepare_set(owner, "development", 10))["id"]
    with session_scope() as s:
        item = s.get(Batch, batch)
        item.kind = "independent"
        item.group_summary = {
            "controls": {
                "system": item.versions["system"],
                "commit": "a" * 40,
                "checks": {"permissions": True, "approval": True, "revocation": True},
            }
        }
        item.versions = {
            **item.versions,
            "commit": "a" * 40,
            "gate_id": str(uuid4()),
            "gates": {"qa": {"F1": RULE}},
        }
    for _ in range(10):
        scheduler.run_next(score)
    url = URL + str(batch) + "/review"

    def read():
        return clients["owner"].get(url).json()

    def post(task, action="judge", **body):
        return clients["owner"].post(
            url,
            headers={"X-CXO-Account": str(owner)},
            json={"action": action, "case_id": task["id"], **body},
        )

    tasks = read()["tasks"]
    assert len(tasks) == 2 and read()["conclusion"] == "自动指标达标，待人工复核"
    assert clients["member"].get(url).status_code == 404
    opinion = {"passed": True, "basis": "依据", "supported": 10, "total": 10}
    assert post(tasks[0], opinions={"F1": opinion}).status_code == 200
    assert (
        post(
            tasks[1],
            opinions={
                "F1": {**opinion, "passed": False, "supported": 0, "high": True, "dispute": True}
            },
        ).status_code
        == 200
    )
    expanded = read()
    assert expanded == read()
    assert expanded["progress"]["completed"] == 2 and expanded["progress"]["total"] == 10
    for task in expanded["tasks"]:
        if not task["done"]:
            assert post(task, opinions={"F1": opinion}).status_code == 200
    assert read()["progress"]["disputed"]
    assert post(tasks[1], "resolve", metric="F1", reason="依据原证据复算").status_code == 200
    result = read()
    assert result["conclusion"] == "质量验收通过"
    assert result["decisions"]["qa/F1"]["automatic"]["score"] == 1
    assert result["decisions"]["qa/F1"]["recalculated"]["score"] == 0.9


@pytest.mark.parametrize(
    "mean,rate,gap,expected",
    [
        (0.95, 0.8, False, "质量验收未通过"),
        (0.8, 0.95, False, "质量验收未通过"),
        (0.8, 0.8, True, "无法判定"),
    ],
)
def test_recalculation(mean, rate, gap, expected):
    from types import SimpleNamespace

    from app.modules.evaluation import human

    cases = rows("diagnosis", 10)
    details = {
        r["id"]: SimpleNamespace(
            payload={
                "review": {
                    "opinions": {
                        "F1": {
                            "supported": 10 if i else 0,
                            "total": 10,
                            "dispute": False,
                            "gap": "原文缺失" if gap and not i else None,
                        }
                    }
                }
            }
        )
        for i, r in enumerate(cases)
    }
    batch = SimpleNamespace(
        kind="independent",
        versions={"gates": {"diagnosis": {"F1": {"case": 0.8, "mean": mean, "rate": rate}}}},
        group_summary={},
    )
    human.update(batch, cases, details, {"selected": {}, "expanded": {"diagnosis": ["F1"]}})
    assert batch.group_summary["conclusion"] == expected


def test_calibration_coverage():
    from types import SimpleNamespace

    from app.modules.evaluation import human

    cases = rows("qa", 40) + rows("diagnosis", 10)
    details = {}
    for row in cases:
        rid = row["id"]
        row["key"] = rid
        details[rid] = SimpleNamespace(
            payload={
                "reference": {"reference": {"tags": {"scenario": "同一场景"}}},
                "review": {"opinions": {"F1": {"passed": False}}},
            }
        )
    candidates = {"qa": {"F1": 0.8}}
    selected = human.select_first(cases, details, candidates)
    assert len(selected) == 35 and len(selected.keys() & {r["id"] for r in cases[:40]}) == 30
    report = human.report(cases, details, {"selected": selected, "candidates": candidates})["qa/F1"]
    assert report["concentrated"] and report["insufficient"]


def test_only_requested_metric(monkeypatch):
    from app.modules.evaluation import report_metrics
    from app.modules.evaluation.contracts import Benchmark, RunSnapshot

    calls = []

    def facts(run, segments, evaluate, wanted):
        calls.extend(wanted)
        return {"F1": Result(value=1)}

    monkeypatch.setattr(report_metrics, "_facts", facts)
    monkeypatch.setattr(report_metrics, "_coverage", lambda *a: pytest.fail("R1 repeated"))
    monkeypatch.setattr(report_metrics, "_constraints", lambda *a: pytest.fail("R2 repeated"))
    run = RunSnapshot(group="qa", state="answered", answer="示例")
    assert set(report_metrics.evaluate_report(run, Benchmark(), wanted=["F1"])) == {"F1"}
    assert calls == ["F1"]


def test_ten_diagnoses_worker(setup_queue, monkeypatch):  # noqa: F811
    from decimal import Decimal
    from uuid import UUID

    from test_m10_b3_report_metrics import OWN, _context, _report
    from test_m10_b6_results import prepare_set

    from app.database import session_scope
    from app.modules.evaluation import service
    from app.modules.evaluation.contracts import RunSnapshot
    from app.modules.evaluation.models import Batch, CaseDetail, Plan
    from app.modules.evaluation.reviewer import Claim, ClaimList, Decision
    from tools import m10_b4

    clients, accounts, _ = setup_queue
    owner = accounts["owner"]
    base = prepare_set(owner, "development", 70)
    with session_scope() as s:
        plan = s.get(Plan, base)
        diag = scheduler.prepare(
            s, owner, plan.release_id, "diagnosis", plan.items[-10:], spending_limit=Decimal(2)
        )
    batch = submit(owner, diag)["id"]
    with session_scope() as s:
        b = s.get(Batch, batch)
        b.kind = "independent"
        b.versions = {**b.versions, "gate_id": str(uuid4()), "gates": {"diagnosis": {"F1": RULE}}}

    def original(job, guard):
        run = RunSnapshot(
            group="diagnosis",
            state="answered",
            corpus_id=job.corpus_id,
            context=_context(OWN),
            answer=_report(("diagnosis_summary", [("ai_analysis", OWN)])),
        )
        f = (
            Result(status="scoring_failed", reason="timeout")
            if job.item["key"] == "60"
            else Result(value=1)
        )
        return run, {"F1": f, "R1": Result(value=0.75)}, {"reference": {}, "spans": {}}

    for _ in range(10):
        scheduler.run_next(original)
    url = URL + str(batch)

    def get():
        return clients["owner"].get(url).json()

    before = get()
    assert before["conclusion"] == "待完成"
    assert before["groups"]["diagnosis"]["metrics"]["F1"]["valid"] == 9
    case = before["cases"][0]["id"]
    request = {"case_id": case, "metric": "F1", "request_id": str(uuid4())}

    def retry():
        return (
            clients["owner"]
            .post(url + "/repair", json=request, headers={"X-CXO-Account": str(owner)})
            .json()
        )

    with session_scope() as s:
        detail = s.get(CaseDetail, UUID(case))
        saved = detail.payload
        detail.payload = {**saved, "reference": None}
    assert retry()["blocked"]
    with session_scope() as s:
        s.get(CaseDetail, UUID(case)).payload = saved
    assert retry() == retry()
    calls = []

    def judge(batch_id, atom, authorize):
        authorize()
        calls.append(atom.criterion)
        if atom.criterion == "facts":
            return ClaimList(claims=[Claim(quote=OWN, statement=OWN)])
        assert atom.criterion == "support" and atom.evidence == [OWN]
        return Decision(label="supported", reason="原文")

    monkeypatch.setattr(service, "judge", judge)
    monkeypatch.setattr(service, "check_evidence", lambda *a: None)
    assert scheduler.run_next(lambda job, guard: m10_b4.evaluate(job, guard, {}))
    assert calls == ["facts", "support"]
    assert retry()["state"] == "ended"
    after = get()
    assert after["groups"]["diagnosis"]["metrics"]["F1"]["valid"] == 10
    assert after["cases"][0]["metrics"]["R1"] == before["cases"][0]["metrics"]["R1"]
    stored = clients["owner"].get(url + "/cases/" + case).json()["payload"]
    assert stored["run"] == saved["run"] and stored["reference"] == saved["reference"]
    assert stored["repairs"][0]["reason"] == "timeout"


def test_insufficient_applicability_requires_confirmation():
    from types import SimpleNamespace

    from app.modules.evaluation import human

    cases = rows("qa", 4)
    cases[0]["metrics"]["F1"] = {"status": "not_applicable"}
    details = {r["id"]: SimpleNamespace(payload={}) for r in cases}
    batch = SimpleNamespace(
        kind="independent", versions={"gates": {"qa": {"F1": RULE}}}, group_summary={}
    )
    flow = {"selected": {}, "expanded": {}}
    human.update(batch, cases, details, flow)
    assert batch.pending_review
    assert batch.group_summary["applicability"] == ["qa/F1 1/4"]
    flow["confirmation"] = {"checks": ["qa/F1 1/4"], "sufficient": False}
    human.update(batch, cases, details, flow)
    assert batch.group_summary["conclusion"] == "无法判定"


def test_repair_skips_general_fact_support():
    from test_m10_b3_report_metrics import ALL, OWN, _context, _report

    from app.modules.evaluation.contracts import Benchmark, RunSnapshot
    from app.modules.evaluation.report_metrics import evaluate_report
    from app.modules.evaluation.reviewer import Claim, ClaimList, Decision

    run = RunSnapshot(
        group="diagnosis",
        state="answered",
        context=_context(OWN),
        answer=_report(
            ("diagnosis_summary", [("ai_analysis", OWN)]), ("data_assets", [("ai_analysis", ALL)])
        ),
    )
    calls = []

    def judge(atom):
        if atom.criterion == "facts":
            return ClaimList(claims=[Claim(quote=atom.evidence[0], statement=atom.evidence[0])])
        if atom.criterion == "dependency":
            return Decision(label="general", reason="一般事实")
        if atom.criterion == "equivalence":
            from app.modules.evaluation.reviewer import Match

            return Match(index=None, reason="范围不同")
        assert atom.criterion == "support"
        calls.append(atom.subject)
        return Decision(label="supported", reason="原文")

    result = evaluate_report(run, Benchmark(), judge, wanted=["F1"])
    assert result["F1"].value == 1 and calls == [OWN]
