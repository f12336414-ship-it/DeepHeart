import json

import pytest

from deepheart.entrypoints.cli import main
from deepheart.runtime.storage.store import ArtifactStore
from deepheart.scheduling.scheduler import TaskConflict, TaskQueue, TaskSubmission
from deepheart.workflows.planning import BatchPlan, RequestDecision, enqueue_batch
from deepheart.workflows.worker import CodingWorker

from test_assistance import _Scripted, call
from test_relay import _TEST, FixtureRunner
from test_workspace import git, repo


def test_task_dag_follows_authorized_dependencies_across_worker_pools(tmp_path, repo, capsys):
    state = tmp_path / "state"
    plan = BatchPlan.model_validate({"tasks": [
        {"key": "write", "role": "coder", "request": "Set the answer"},
        {"key": "explain", "role": "analyst", "request": "Explain the result", "depends_on": ["write"]},
    ]})
    batch_id, pending = enqueue_batch(state, plan, batch_id="demo", repo=repo, test_command=_TEST)
    assert batch_id == "demo"
    assert {task.pool for task in pending} == {"code", "light"}
    analyst = _Scripted(responses=[
        call("finish_task", "done", summary="The completed code was reviewed.", artifact_ids=[]),
    ])
    light = CodingWorker(
        state, "light", lambda: pytest.fail("The analysis worker must not launch coding tools"),
        lambda: analyst, pool="light",
    )
    assert light.run_once() is None
    implementation = CodingWorker(state, "code", FixtureRunner).run_once()
    assert implementation.status == "completed"
    explanation = light.run_once()
    assert explanation.status == "completed"
    assert "Looks correct" in analyst.seen_requests[0]
    assert "demo-write" in analyst.seen_requests[0]
    assert main(["--state-dir", str(state), "batch-status", "demo"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed"


def test_dag_is_atomic_and_failures_reach_dependent_tasks(tmp_path):
    queue = TaskQueue(tmp_path / "state.sqlite")
    with pytest.raises(ValueError):
        queue.submit_batch("cyclic", [
            TaskSubmission("a", {}, "code", depends_on=("b",)),
            TaskSubmission("b", {}, "light", depends_on=("a",)),
        ])
    assert not queue.list_tasks()
    queue.submit_batch("batch", [
        TaskSubmission("write", {}, "code"),
        TaskSubmission("analyze", {}, "light", depends_on=("write",)),
        TaskSubmission("summarize", {}, "light", depends_on=("analyze",)),
        TaskSubmission("independent", {}, "light"),
    ])
    queue.cancel("write")
    assert queue.get("analyze").status == "failed"
    assert queue.get("summarize").status == "failed"
    lease = queue.claim("worker", pool="light")
    assert lease.task.task_id == "independent"


def test_model_split_queues_only_authorized_jobs(tmp_path, capsys):
    state = tmp_path / "state"
    calls = []

    class Planner:
        def with_structured_output(self, schema):
            assert schema is RequestDecision
            return self

        def invoke(self, messages):
            calls.append(messages)
            plan = BatchPlan.model_validate({"tasks": [
                {"key": "first", "role": "analyst", "request": "First independent question"},
                {"key": "second", "role": "analyst", "request": "Second independent question"},
            ]})
            return RequestDecision(action="new", task_id=None, instruction=None, role=None, plan=plan)

    args = ["--state-dir", str(state), "request", "--request", "Two independent questions", "--enqueue", "--batch-id", "requested"]
    for _ in range(2):
        assert main(args, assistant_model_factory=lambda **kwargs: Planner()) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "pending"
        assert {task["pool"] for task in result["tasks"]} == {"light"}
    assert len(calls) == 1


def test_batch_rejects_coding_without_explicit_repository_and_test_authority(tmp_path):
    plan = BatchPlan.model_validate({"tasks": [{"key": "code", "role": "coder", "request": "Write something"}]})
    with pytest.raises(ValueError, match="outside the supplied permissions"):
        enqueue_batch(tmp_path / "state", plan)
    assert not (tmp_path / "state").exists()


def test_repeating_batch_reuses_initial_snapshot_contents_and_source_commit(tmp_path, repo):
    state = tmp_path / "state"
    input_file = tmp_path / "source.txt"
    input_file.write_bytes(b"first authorized document")
    plan = BatchPlan.model_validate({"tasks": [
        {"key": "code", "role": "coder", "request": "Set the answer"},
        {"key": "analysis", "role": "analyst", "request": "Read the source", "depends_on": ["code"]},
    ]})
    options = {"batch_id": "pinned", "repo": repo, "test_command": _TEST, "inputs": [input_file]}
    first = enqueue_batch(state, plan, **options)
    base = first[1][0].payload["base_commit"]
    (repo / "later.txt").write_bytes(b"new head\n")
    git(repo, "add", "later.txt")
    git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "later")
    input_file.write_bytes(b"modified since submission")
    assert git(repo, "rev-parse", "HEAD") != base
    assert enqueue_batch(state, plan, **options) == first
    snapshot = first[1][1].payload["snapshot_ids"][0]
    assert ArtifactStore(state / "relay.sqlite").read("queue:pinned-analysis", snapshot).content == b"first authorized document"
    with pytest.raises(TaskConflict):
        enqueue_batch(state, plan, **{**options, "test_command": ["different", "test"]})
    changed = BatchPlan.model_validate({"tasks": [
        {"key": "code", "role": "coder", "request": "Set the answer"},
        {"key": "analysis", "role": "analyst", "request": "Read the source"},
    ]})
    with pytest.raises(TaskConflict):
        enqueue_batch(state, changed, **options)
