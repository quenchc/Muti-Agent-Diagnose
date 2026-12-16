"""Optional pytest plugin to freeze the existing synthetic redelivery scenario."""

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import text


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    if item.name != "test_worker_redelivery_resumes_checkpoint_and_publishes_once":
        return (yield)

    from app.database import session_scope
    from app.modules.diagnosis import queue
    from app.modules.diagnosis.models import DiagnosisTask

    run_next = queue.run_next
    captures = []

    def record(*args, **kwargs):
        result = run_next(*args, **kwargs)
        if result:
            with session_scope() as session:
                task = session.query(DiagnosisTask).one()
                captures.append(
                    {
                        "state": task.state,
                        "task": str(task.id),
                        "requirement_version": str(task.requirement_version_id),
                        "generation": task.execution_generation,
                        "progress": task.progress,
                        "published": task.execution_report_version_id is not None,
                        "checkpoints": session.scalar(
                            text("select count(*) from diagnosis_checkpoint")
                        ),
                        "writes": session.scalar(
                            text("select count(*) from diagnosis_checkpoint_write")
                        ),
                    }
                )
        return result

    queue.run_next = record
    try:
        result = yield
    finally:
        queue.run_next = run_next
    assert [c["state"] for c in captures] == ["running", "completed"]
    assert captures[0]["checkpoints"] and not captures[0]["published"]
    assert captures[1]["published"]
    path = Path(os.environ["CXO_B0_RESULTS"]) / "redelivery.json"
    path.write_text(
        json.dumps(
            {"fixture": item.nodeid, "states": captures}, ensure_ascii=False, indent=2, default=str
        ),
        encoding="utf-8",
    )
    return result
