"""Collect independent lane outcomes with LangGraph's native Send and reducer."""

from __future__ import annotations

import operator
from collections.abc import Callable, Sequence
from typing import Annotated, Literal, NotRequired, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from deepheart.capabilities.assistant.assistance import AgentLane


class ForkExecution(TypedDict):
    role: str
    bot_version: int | None
    operation_id: str | None
    status: Literal["forked", "succeeded", "failed"]


class LaneResult(TypedDict):
    index: int
    role: str
    status: Literal["succeeded", "failed"]
    summary: str
    artifact_ids: list[str]
    execution: NotRequired[ForkExecution]


class _ForkState(TypedDict):
    lanes: list[dict]
    results: Annotated[list[LaneResult], operator.add]


def run_fork(
    instructions: Sequence[AgentLane],
    run_lane: Callable[[int, AgentLane], LaneResult],
    checkpointer: BaseCheckpointSaver,
    thread_id: str,
) -> list[LaneResult]:
    def dispatch(state: _ForkState):
        return [Send("lane", {"index": index, "lane": lane}) for index, lane in enumerate(state["lanes"], 1)]

    def lane(payload: dict):
        result = run_lane(payload["index"], AgentLane.model_validate(payload["lane"]))
        return {"results": [result]}

    builder = StateGraph(_ForkState)
    builder.add_node("lane", lane)
    builder.add_conditional_edges(START, dispatch, ["lane"])
    builder.add_edge("lane", END)
    graph = builder.compile(checkpointer=checkpointer)
    config = {"configurable": {"thread_id": thread_id}, "max_concurrency": 4}
    checkpoint = graph.get_state(config)
    if not checkpoint.values or checkpoint.next:
        initial = None if checkpoint.values else {
            "lanes": [branch.model_dump() for branch in instructions], "results": [],
        }
        results = graph.invoke(initial, config, durability="sync")["results"]
    else:
        results = checkpoint.values["results"]
    return sorted(results, key=lambda result: result["index"])
