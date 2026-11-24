import json
from threading import Event

import pytest

from deepheart.channels import LocalChannels
from deepheart.entrypoints.cli import main
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows.worker import CodingWorker

from test_assistance import _Scripted, call


def test_channel_runs_a_light_task_and_resumes_the_event_stream(tmp_path, capsys):
    state = tmp_path / "state"
    original = LocalChannels(state)
    task = original.submit_readonly("Answer a question", task_id="analysis")
    initial = original.events()
    assert [(event.task_id, event.kind) for event in initial] == [(task.task_id, "submitted")]
    assert original.submit_readonly("Answer a question", task_id="analysis") == task
    assert original.events() == initial

    model = _Scripted(responses=[call("finish_task", "done", summary="Verified fixture result", artifact_ids=[])])
    worker = CodingWorker(
        state, "light-worker", lambda: pytest.fail("No coding tool on this path"),
        lambda: model, pool="light",
    )
    assert worker.run_once().status == "completed"
    restarted = LocalChannels(state)
    cursor = initial[-1].cursor
    subsequent = restarted.events(cursor, task_id=task.task_id)
    assert [event.body["status"] for event in subsequent] == ["running", "completed"]
    assert restarted.events(subsequent[-1].cursor, task_id=task.task_id) == ()
    stop = Event()
    stream = restarted.watch(cursor, task_id=task.task_id, stop=stop)
    assert next(stream) == subsequent[0]
    stop.set()
    assert list(stream) == []
    assert main(["--state-dir", str(state), "events", "--after", str(cursor), "--task-id", task.task_id]) == 0
    paged = json.loads(capsys.readouterr().out)
    assert paged["next_cursor"] == subsequent[-1].cursor
    assert [item["body"]["status"] for item in paged["events"]] == ["running", "completed"]


def test_approval_channel_reuses_the_versioned_gate_without_duplicate_events(tmp_path):
    channel = LocalChannels(tmp_path / "state")
    task = channel.submit_readonly("A local approval fixture")
    lease = channel.queue.claim("worker", pool="light")
    action = {"kind": "fixture", "body": "Exact action"}
    digest = "a" * 64
    channel.queue.pause(lease, {"kind": "approval_required", "action": action, "action_sha256": digest})
    pending = channel.pending_approval(task.task_id)
    assert pending.action == action
    with pytest.raises(TaskConflict):
        channel.approve(task.task_id, pause_version=pending.pause_version + 1, action_sha256=digest)
    with pytest.raises(TaskConflict):
        channel.approve(task.task_id, pause_version=pending.pause_version, action_sha256="b" * 64)
    accepted = channel.approve(task.task_id, pause_version=pending.pause_version, action_sha256=digest)
    assert accepted.status == "queued"
    events = channel.events()
    assert channel.approve(task.task_id, pause_version=pending.pause_version, action_sha256=digest) == accepted
    assert channel.events() == events


def test_readonly_replay_survives_a_removed_source_and_preserves_the_first_snapshot(tmp_path):
    channel = LocalChannels(tmp_path / "state")
    selected = tmp_path / "notes.txt"
    selected.write_bytes(b"first")
    task = channel.submit_readonly("Summarize", [selected], task_id="readonly")
    selected.unlink()
    assert channel.submit_readonly("Summarize", [selected], task_id="readonly") == task
    assert len(channel.events()) == 1
    with pytest.raises(TaskConflict):
        channel.submit_readonly("Summarize", [tmp_path / "different.txt"], task_id="readonly")
