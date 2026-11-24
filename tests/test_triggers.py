import json
import sqlite3
from contextlib import closing

import pytest

from deepheart.entrypoints.cli import main
from deepheart.entrypoints.triggers import IntervalEvent
from deepheart.scheduling.scheduler import TaskConflict, TaskQueue, TaskSubmission, queue_for
from deepheart.workflows.worker import CodingWorker

from test_relay import _TEST, FixtureRunner
from test_workspace import git, repo


def _fire(queue, event, policy, task_id):
    return queue.submit_trigger(
        "schedule", event, TaskSubmission(task_id, {}, "code"), overlap=policy,
    )


def test_interval_source_and_cli_replay_one_event(tmp_path, repo, capsys):
    assert IntervalEvent(60, lambda: 125).dedup_key() == IntervalEvent(60, lambda: 179).dedup_key()
    assert IntervalEvent(60, lambda: 180).dedup_key() != IntervalEvent(60, lambda: 179).dedup_key()
    args = [
        "--state-dir", str(tmp_path / "state"), "trigger", "--source-id", "example",
        "--dedup-key", "incoming-123", "--repo", str(repo), "--request", "Run a queued check", "--test", *_TEST,
    ]
    assert main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["outcome"] == "queued"
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == receipt


def test_idle_reminder_is_one_per_streak_and_uses_actual_useful_result(tmp_path, capsys):
    state = tmp_path / "state"
    common = ["--state-dir", str(state)]
    for event in ("one", "one", "two", "three"):
        assert main([*common, "trigger", "--source-id", "poll", "--dedup-key", event, "--idle", "--alert-after", "2"]) == 0
    capsys.readouterr()
    queue = queue_for(state)
    (idle,) = queue.events(task_id="schedule:poll")
    assert idle.kind == "schedule_idle" and idle.body["consecutive_idle"] == 2
    assert idle.body["observation_id"] == "event:two"
    queue.submit_trigger("poll", "next", TaskSubmission("actual", {}, "code"), overlap="skip")
    queue.submit_trigger("poll", "overlap", TaskSubmission("skipped", {}, "code"), overlap="skip")
    assert queue.events(task_id="schedule:poll") == (idle,)
    claimed = queue.claim("worker", pool="code")
    queue.finish(claimed, {}, useful_output=True)
    resumed = queue_for(state).events(idle.cursor, task_id="schedule:poll")
    assert [item.kind for item in resumed] == ["schedule_recovered"]
    assert resumed[0].body["task_id"] == "actual"
    restarted = queue_for(state)
    for event in ("four", "five"):
        restarted.record_trigger_idle("poll", event)
    assert [event.kind for event in restarted.events(task_id="schedule:poll")] == ["schedule_idle", "schedule_recovered", "schedule_idle"]


def test_idle_and_work_are_mutually_exclusive_even_with_a_legacy_trigger_receipt(tmp_path):
    path = tmp_path / "queue.sqlite"
    queue = TaskQueue(path)
    event = "same-period"
    idle = queue.record_trigger_idle("idle-first", event, alert_after=1)
    with pytest.raises(TaskConflict, match="already recorded without work"):
        queue.submit_trigger("idle-first", event, TaskSubmission("never-queued", {}, "light"), overlap="skip")
    assert queue.record_trigger_idle("idle-first", event) == idle
    assert [item.kind for item in queue.events(task_id="schedule:idle-first")] == ["schedule_idle"]

    work = TaskSubmission("synthetic-work", {}, "light")
    request = {"fixture": "existing work"}
    accepted = queue.submit_trigger("work-first", event, work, overlap="skip", original_request=request)
    with pytest.raises(TaskConflict, match="already submitted as a task trigger"):
        queue.record_trigger_idle("work-first", event, alert_after=1)

    # Legacy trigger receipts can exist without a corresponding schedule observation.
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM schedule_observations WHERE source_id = ?", ("work-first",))
    restarted = TaskQueue(path)
    with pytest.raises(TaskConflict, match="already submitted as a task trigger"):
        restarted.record_trigger_idle("work-first", event, alert_after=1)
    assert restarted.trigger_receipt("work-first", event, request) == accepted
    assert restarted.submit_trigger("work-first", event, work, overlap="skip", original_request=request) == accepted
    assert [task.task_id for task in restarted.list_tasks()] == [work.task_id]
    assert not restarted.events(task_id="schedule:work-first")


def test_worker_detects_empty_approved_patch_for_scheduled_relay(tmp_path, repo):
    from deepheart.capabilities.coding.runner import CodeResult, ReviewResult, TestResult
    from deepheart.entrypoints.triggers import ExternalEvent, submit_triggered_coding

    class NoChange:
        def preflight(self):
            pass

        def set_cancel_event(self, event):
            pass

        def code(self, *args, **kwargs):
            return CodeResult(summary="Already correct", session_id="scratch")

        def review(self, *args, **kwargs):
            return ReviewResult(decision="approve", summary="No change needed", session_id=None)

        def test(self, *args, **kwargs):
            return TestResult(returncode=0, summary="fixture passes")

    state = tmp_path / "state"
    submit_triggered_coding(state, "daily", ExternalEvent("day1"), "skip", repo=repo, request="Verify current tree",
                            test_command=_TEST, alert_after=1)
    assert CodingWorker(state, "worker", NoChange).run_once().status == "completed"
    (event,) = queue_for(state).events(task_id="schedule:daily")
    assert event.kind == "schedule_idle" and event.body["outcome"] == "no_output"


def test_scheduled_gc_uses_actual_cleanups_and_replays_the_same_slot(tmp_path, monkeypatch, capsys):
    import time

    from deepheart.memory.memory import MemoryPrincipal, MemoryStore

    state = tmp_path / "state"
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    cli = ["--state-dir", str(state), "bot", "gc", "--every", "60", "--scheduled-once", "--alert-after", "1"]
    assert main(cli) == 0
    assert json.loads(capsys.readouterr().out)["expired_memory_grants"] == 0
    memory = MemoryStore(state / "memory.sqlite")
    memory.issue_grant(MemoryPrincipal("task", "coder", "scope"), lifetime_seconds=10)
    now += 61
    assert main(cli) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["expired_memory_grants"] == 1
    assert main(cli) == 0
    assert json.loads(capsys.readouterr().out) == first
    events = queue_for(state).events(task_id="schedule:maintenance.gc")
    assert [(event.kind, event.body["outcome"]) for event in events] == [("schedule_idle", "no_output"), ("schedule_recovered", "produced")]


def test_skip_stays_deduplicated_after_prior_task_finishes(tmp_path):
    queue = TaskQueue(tmp_path / "state.sqlite")
    _fire(queue, "one", "skip", "first")
    dropped = _fire(queue, "two", "skip", "second")
    assert dropped.outcome == "skipped" and dropped.task_id is None
    lease = queue.claim("worker", pool="code")
    queue.finish(lease, {})
    assert _fire(queue, "two", "skip", "second") == dropped
    assert queue.claim("worker", pool="code") is None


def test_replace_requests_cancellation_before_replacement_can_start(tmp_path):
    queue = TaskQueue(tmp_path / "state.sqlite", pool_limits={"code": 2})
    _fire(queue, "one", "replace", "first")
    first = queue.claim("first-worker", pool="code")
    queued = _fire(queue, "two", "replace", "second")
    assert queued.outcome == "queued"
    assert queue.control(first).cancel_requested
    assert queue.claim("second-worker", pool="code") is None
    assert queue.fail(first, "tool stopped").status == "cancelled"
    assert queue.claim("second-worker", pool="code").task.task_id == "second"


def test_queue_one_coalesces_repeated_events_while_a_run_is_active(tmp_path):
    queue = TaskQueue(tmp_path / "state.sqlite", pool_limits={"code": 2})
    _fire(queue, "one", "queue_one", "first")
    first = queue.claim("first-worker", pool="code")
    assert _fire(queue, "two", "queue_one", "second").outcome == "queued"
    coalesced = _fire(queue, "three", "queue_one", "third")
    assert coalesced.outcome == "coalesced" and coalesced.task_id == "second"
    assert queue.claim("second-worker", pool="code") is None
    queue.finish(first, {})
    assert queue.claim("second-worker", pool="code").task.task_id == "second"


def test_trigger_replays_receipt_after_worker_run_and_source_head_change(tmp_path, repo, capsys):
    state = tmp_path / "state"
    common = ["--state-dir", str(state)]
    trigger = [
        *common, "trigger", "--source-id", "example", "--dedup-key", "once",
        "--repo", str(repo), "--request", "Set the answer", "--test", *_TEST,
    ]
    assert main(trigger) == 0
    first = json.loads(capsys.readouterr().out)
    assert main([*common, "worker", "--once"], runner_factory=lambda _: FixtureRunner()) == 0
    finished = json.loads(capsys.readouterr().out)
    assert finished["status"] == "completed"
    original = finished["payload"]["base_commit"]
    (repo / "later.txt").write_bytes(b"new source state\n")
    git(repo, "add", "later.txt")
    git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "later")
    assert git(repo, "rev-parse", "HEAD") != original
    assert main(trigger) == 0
    assert json.loads(capsys.readouterr().out) == first
    changed = ["Different request" if arg == "Set the answer" else arg for arg in trigger]
    assert main(changed) == 1
    assert "belongs to different input" in capsys.readouterr().err


def test_trigger_upgrades_legacy_receipts_without_using_current_head(tmp_path, repo, capsys):
    state = tmp_path / "state"
    queue = TaskQueue(state / "queue.sqlite")
    base = git(repo, "rev-parse", "HEAD")
    payload = {
        "repo": str(repo), "base_commit": base, "request": "Set the answer",
        "test_command": _TEST, "max_hops": 6,
    }
    receipt = queue.submit_trigger(
        "legacy", "same", TaskSubmission("old-trigger", payload, "code", 3, str(repo)), overlap="skip",
    )
    (repo / "later.txt").write_bytes(b"new head\n")
    git(repo, "add", "later.txt")
    git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "new head")
    args = [
        "--state-dir", str(state), "trigger", "--source-id", "legacy", "--dedup-key", "same",
        "--repo", str(repo), "--request", "Set the answer", "--test", *_TEST,
    ]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["task_id"] == receipt.task_id
    assert queue.get(receipt.task_id).payload["base_commit"] == base
    changed = ["Altered command" if arg == "Set the answer" else arg for arg in args]
    assert main(changed) == 1
    assert "belongs to different input" in capsys.readouterr().err
