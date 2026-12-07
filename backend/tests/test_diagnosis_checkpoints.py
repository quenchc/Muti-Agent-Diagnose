from typing import TypedDict
from uuid import UUID

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.serde.types import RESUME
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from test_diagnosis_progress import submitted  # noqa: F401
from test_resources import workbench  # noqa: F401

from app.modules.diagnosis.checkpoints import PostgresCheckpointSaver
from app.modules.diagnosis.execution import DiagnosisRun
from app.modules.diagnosis.execution_types import (
    DiagnosisInput,
    ExpertResult,
    ToolResult,
    ToolScope,
)
from app.modules.diagnosis.schemas import Card


class GraphState(TypedDict, total=False):
    objective: str
    evidence: ExpertResult
    approved: bool
    conclusion: str


def test_reopened_graph_resumes_with_completed_sibling_write(submitted):  # noqa: F811
    _, _, task = submitted
    config = {"configurable": {"thread_id": f"{task['id']}:1:1"}}
    calls = []

    def gather(state: GraphState):
        calls.append(state["objective"])
        return {"evidence": ExpertResult(status="ok", gaps=["范围已复核"])}

    def approve(_: GraphState):
        return {"approved": interrupt("继续诊断？")}

    def summarize(state: GraphState):
        if state["approved"] and state["evidence"].status == "ok":
            return {"conclusion": state["evidence"].gaps[0]}
        return {"conclusion": "仍需复核"}

    def compile_graph():
        graph = StateGraph(GraphState)
        graph.add_node("gather", gather)
        graph.add_node("approve", approve)
        graph.add_node("summarize", summarize)
        graph.add_edge(START, "gather")
        graph.add_edge(START, "approve")
        graph.add_edge(["gather", "approve"], "summarize")
        graph.add_edge("summarize", END)
        return graph.compile(checkpointer=PostgresCheckpointSaver())

    first = compile_graph().invoke({"objective": "查找已有依据"}, config, durability="sync")
    assert first["__interrupt__"][0].value == "继续诊断？"

    reopened = compile_graph()
    resumed = reopened.invoke(Command(resume=True), config, durability="sync")
    assert resumed["conclusion"] == "范围已复核"
    assert calls == ["查找已有依据"]


def test_checkpoints_scope_history_and_write_replays(submitted):  # noqa: F811
    _, _, task = submitted
    thread_id = f"{task['id']}:1:1"
    root = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    child = {"configurable": {"thread_id": thread_id, "checkpoint_ns": "asset"}}
    next_generation = {"configurable": {"thread_id": f"{task['id']}:1:2"}}
    saver = PostgresCheckpointSaver()

    first = empty_checkpoint()
    first["channel_values"] = {"phase": "assign"}
    saved = saver.put(root, first, {"step": 0, "source": "input"}, {})
    saver.put(child, first, {"step": 0, "source": "input"}, {})
    saver.put(next_generation, first, {"step": 0, "source": "input"}, {})

    second = empty_checkpoint()
    second["channel_values"] = {"phase": "gather"}
    second_config = {
        "configurable": {**root["configurable"], "checkpoint_id": second["id"]},
    }
    saver.put_writes(second_config, [("value", "original"), (RESUME, ["old"])], "node-z", "b")
    saver.put_writes(second_config, [("value", "retry"), (RESUME, ["new"])], "node-z", "b")
    saver.put_writes(second_config, [("value", "first path")], "node-y", "a")
    assert saver.put(saved, second, {"step": 1, "source": "loop"}, {}) == second_config

    reopened = PostgresCheckpointSaver()
    latest = reopened.get_tuple(root)
    assert latest.config == second_config
    assert latest.checkpoint["channel_values"] == {"phase": "gather"}
    assert latest.parent_config == saved
    assert latest.pending_writes == [
        ("node-y", "value", "first path"),
        ("node-z", RESUME, ["new"]),
        ("node-z", "value", "original"),
    ]
    history = list(reopened.list(root, filter={"source": "input"}, before=second_config, limit=1))
    assert [item.config for item in history] == [saved]
    assert reopened.get(child)["channel_values"] == {"phase": "assign"}
    assert reopened.get_tuple(child).pending_writes == []
    assert reopened.get(next_generation)["channel_values"] == {"phase": "assign"}

    reopened.delete_thread(thread_id)
    assert list(reopened.list(root)) == []
    assert reopened.get(child) is None
    assert reopened.get(next_generation) is not None


def test_reopened_diagnosis_round_reads_typed_expert_results(submitted):  # noqa: F811
    _, _, task = submitted
    request = DiagnosisInput(
        task_id=UUID(task["id"]),
        requirement_version_id=UUID(task["requirement_version_id"]),
        card=Card(goal="诊断研发计划", project_codes=["rd1"]),
    )

    def gather(_expert, _tool):
        return ToolResult(status="ok", scope=ToolScope(project_codes=["rd1"]))

    first = DiagnosisRun(request, gather, checkpoint_generation=1).run_round()
    assert first.status == "ready"
    assert set(first.experts) == {"solutions", "assets", "compliance"}

    def unexpected(_expert, _tool):
        pytest.fail("A completed diagnosis round ran an expert tool again")

    reopened = DiagnosisRun(request, unexpected, checkpoint_generation=1).run_round()
    assert reopened == first
    assert reopened.experts["assets"].tools[0].result.scope.project_codes == ["rd1"]
