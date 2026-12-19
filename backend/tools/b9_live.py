"""Explicit paid integration probe. Not collected by normal pytest runs."""

import json
import os
from pathlib import Path
from time import perf_counter

import psycopg
import pytest
from psycopg.rows import dict_row
from test_agent_presentation import run_revision_scenario
from test_data_batches import data_workspace  # noqa: F401
from test_diagnosis_lifecycle import _submit
from test_resources import API, resource_workspace

from app.database import session_scope
from app.modules.diagnosis import execution, queue
from app.modules.diagnosis.agent_contracts import STATE_KEY
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.diagnosis.models import DiagnosisTask
from app.modules.models.ledger import MODEL_ID, PostgresLedger
from tools.b9_metrics import OFF_PEAK, PEAK, SOURCE, summarize


def save(folder, name, value):
    with (folder / name).open("x", encoding="utf8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, default=str)


@pytest.fixture
def workbench(monkeypatch):
    if os.getenv("CXO_B9_LIVE") != "deepseek-flash-1-CNY":
        pytest.skip("explicit B9 live opt-in required")
    if not os.getenv("DEEPSEEK_API_KEY") or MODEL_ID != "deepseek-flash":
        pytest.fail("B9 needs the configured flash model")
    root = Path(os.environ["CXO_RUN_DIR"]).resolve()
    folder = Path(os.environ["B9_OUT"]).resolve()
    if not folder.is_relative_to(root / "results" / "agent-upgrade" / "B9"):
        pytest.fail("use a new B9 output directory")
    url = os.environ["CXO_TEST_DATABASE_URL"]
    if url != "postgresql://postgres@127.0.0.1:55939/b9_test":
        pytest.fail("isolated local B9 database required")
    with psycopg.connect(url) as conn:
        if conn.execute("show data_directory").fetchone()[0] != "W:/pg" or not (
            folder / "pg"
        ).samefile("W:/pg"):
            pytest.fail("unexpected cluster")
    data = folder / "live-data"
    data.mkdir()
    with resource_workspace(monkeypatch, data, retain=True) as workspace:
        with PostgresLedger().connect() as conn:
            schema = conn.execute("select current_schema()").fetchone()[0]
            conn.execute(
                """INSERT INTO model_price
                (model,source_url,effective_from,effective_until,peak_cached,peak_uncached,
                 peak_output,off_peak_cached,off_peak_uncached,off_peak_output)
                VALUES (%s,%s,now(),now()+interval '1 hour',%s,%s,%s,%s,%s,%s)""",
                (MODEL_ID, SOURCE, *PEAK, *OFF_PEAK),
            )
            conn.execute("""INSERT INTO model_budget_month(month,amount)
                VALUES(date_trunc('month',now() at time zone 'Asia/Shanghai')::date,1)""")
        save(
            folder,
            "preflight.json",
            dict(
                schema=schema,
                model=MODEL_ID,
                source=SOURCE,
                peak=PEAK,
                off_peak=OFF_PEAK,
                budget_cny=1,
                output_limit=128,
            ),
        )
        yield workspace


def receipts():
    with PostgresLedger().connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""SELECT call_id,task_or_batch_id,attempt,dispatch_intended_at,
            outcome,status,provider_response_id AS response_id,usage,reserved,actual,
            structured_result->>'strategy' AS strategy FROM model_call_ledger
            ORDER BY dispatch_intended_at,attempt""").fetchall()


def snapshot(task_id):
    with session_scope() as session:
        task = session.get(DiagnosisTask, task_id)
        board = task.progress.get(STATE_KEY, {})
        solution = board.get("solution") or {}
        return dict(
            state=task.state,
            reason=task.progress.get("reason"),
            strategies=solution.get("strategies"),
            stop=solution.get("stop"),
            candidates=len(board.get("plans", [])),
            report=bool(task.execution_report_version_id),
            requests=[t["request"]["subject"] for t in board.get("tickets", {}).values()],
            roles=(board.get("domain") or {}).get("review_roles", []),
        )


def test_live_queue(data_workspace, monkeypatch):  # noqa: F811
    folder = Path(os.environ["B9_OUT"])
    owner = data_workspace[0]["owner"]
    key = os.environ["DEEPSEEK_API_KEY"]
    tasks = {}
    start = perf_counter()
    try:
        with monkeypatch.context() as patch:
            patch.setenv("CXO_DIAGNOSIS_MODE", "collaborative")
            patch.setenv("CXO_SOLUTION_AGENT", "1")
            for flag in (
                "DOMAIN_AGENTS",
                "AGENT_COLLABORATION",
                "AGENT_REVISIONS",
                "AGENT_REPORTS",
            ):
                patch.delenv("CXO_" + flag, raising=False)
            patch.delenv("DEEPSEEK_API_KEY")
            task_id = _submit(owner, title="接口集成")
            tasks["no_result"] = task_id
            patch.setenv("DEEPSEEK_API_KEY", key)

            def empty(*args, **kwargs):
                return ToolResult(status="no_result", scope=ToolScope())

            patch.setattr(execution, "execute_tool", empty)
            assert queue.run_next()
            first = receipts()
            assert summarize(first)["decisions"] == 2
            assert snapshot(task_id)["stop"] == "no_progress"
            assert owner.post(f"{API}/diagnoses/{task_id}/resume", json={}).is_success
            assert queue.run_next()
            assert receipts() == first
            assert snapshot(task_id)["stop"] == "no_progress"

        def activate(task_id):
            tasks["revision"] = task_id
            monkeypatch.setenv("DEEPSEEK_API_KEY", key)

        run_revision_scenario(data_workspace, monkeypatch, before_worker=activate)
        rows = receipts()
        for task in tasks.values():
            attempts = [r for r in rows if r["task_or_batch_id"] == str(task)]
            assert summarize(attempts)["decisions"] == 2
            assert [r["strategy"] for r in attempts if r["outcome"] == "success"] == snapshot(task)[
                "strategies"
            ]
        revised = snapshot(tasks["revision"])
        assert revised["report"] and revised["candidates"] == 2
        assert {"revise", "aggregate"} <= set(revised["requests"])
        summary = summarize(rows)
        assert summary["reserved_cny"] <= 1
        save(folder, "summary.json", summary)
        print(summary)
    finally:
        save(folder, "receipts.json", receipts())
        save(
            folder,
            "tasks.json",
            dict(
                elapsed_seconds=round(perf_counter() - start, 3),
                tasks={name: snapshot(task) for name, task in tasks.items()},
            ),
        )
