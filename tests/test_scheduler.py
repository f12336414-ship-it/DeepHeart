from concurrent.futures import ThreadPoolExecutor

import pytest

from deepheart.scheduling.scheduler import LeaseLost, TaskConflict, TaskQueue, TaskSteered


def test_idempotent_submission_binds_task_and_external_event(tmp_path):
    db = tmp_path / "state.db"
    first = TaskQueue(db).submit({"request": "read"}, task_id="stable", dedup_key="event-1")
    restored = TaskQueue(db)
    assert restored.submit({"request": "read"}, dedup_key="event-1") == first
    with pytest.raises(TaskConflict):
        restored.submit({"request": "write"}, task_id="stable")
    with pytest.raises(TaskConflict):
        restored.submit({"request": "read"}, dedup_key="event-1", task_id="different")


def test_priority_pool_capacity_and_cross_pool_resource_exclusion(tmp_path):
    db = tmp_path / "state.db"
    queue = TaskQueue(db, pool_limits={"light": 1, "code": 2})
    code_work = queue.submit({}, priority=0, pool="code", resource_key="repo")
    next_code = queue.submit({}, priority=1, pool="code")
    shared = queue.submit({}, priority=1, resource_key="repo")
    ordinary = queue.submit({}, priority=2)
    peer = TaskQueue(db)
    assert peer.claim("first").task == queue.get(code_work.task_id)
    running_code = queue.claim("second")
    assert running_code.task.task_id == next_code.task_id
    assert peer.claim("third").task.task_id == ordinary.task_id
    assert queue.claim("fourth") is None
    queue.finish(running_code, "ok")
    assert queue.get(shared.task_id).status == "queued"
    with pytest.raises(TaskConflict):
        TaskQueue(db, pool_limits={"light": 4, "code": 4})


def test_concurrent_workers_get_one_lease_for_a_resource(tmp_path):
    db = tmp_path / "state.db"
    queue = TaskQueue(db)
    queue.submit({}, resource_key="repo")
    queue.submit({}, resource_key="repo")
    queues = [TaskQueue(db) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as workers:
        claims = list(workers.map(lambda pair: pair[1].claim(str(pair[0])), enumerate(queues)))
    assert sum(claim is not None for claim in claims) == 1


def test_expiration_reclaims_same_task_with_fencing_and_cancellation(tmp_path):
    now = 100.0
    db = tmp_path / "state.db"
    first = TaskQueue(db, clock=lambda: now)
    task = first.submit({}, resource_key="repo")
    lease = first.claim("worker", lease_seconds=3)
    now += 2
    first.heartbeat(lease, lease_seconds=4)
    restarted = TaskQueue(db, clock=lambda: now)
    now += 2
    assert restarted.claim("worker") is None
    now += 2
    successor = restarted.claim("worker")
    assert successor.task.task_id == task.task_id
    assert successor.token != lease.token
    with pytest.raises(LeaseLost):
        first.finish(lease, "stale result")
    with pytest.raises(LeaseLost):
        first.heartbeat(lease)
    steering = restarted.steer(task.task_id, {"instruction": "simplify"})
    assert first.control(successor) == steering
    other = restarted.submit({}, resource_key="repo")
    assert restarted.cancel(task.task_id).status == "running"
    assert first.control(successor).cancel_requested
    assert restarted.claim("other") is None
    assert restarted.finish(successor, "ignored").status == "cancelled"
    assert restarted.claim("other").task.task_id == other.task_id


def test_pause_releases_slot_and_resume_rejects_stale_approval(tmp_path):
    queue = TaskQueue(tmp_path / "state.db", pool_limits={"light": 1})
    target = queue.submit({}, priority=3)
    first = queue.claim("worker")
    paused = queue.pause(first, {"interrupt": "confirm"})
    assert paused.pause_version == 1
    ordinary = queue.submit({}, priority=1)
    unrelated = queue.claim("worker")
    assert unrelated.task.task_id == ordinary.task_id
    queue.finish(unrelated, None)
    queue.submit({}, priority=1)
    assert queue.resume(target.task_id, {"approved": True}, pause_version=1).status == "queued"
    resumed = queue.claim("worker")
    assert resumed.task.task_id == target.task_id
    assert resumed.task.approval == {"approved": True}
    assert queue.resume(target.task_id, {"approved": True}, pause_version=1).status == "running"
    paused_again = queue.pause(resumed, {"interrupt": "different"})
    assert paused_again.pause_version == 2
    with pytest.raises(TaskConflict):
        queue.resume(target.task_id, {"approved": True}, pause_version=1)
    assert queue.cancel(target.task_id).status == "cancelled"


def test_completion_is_fenced_against_steering_and_cancellation(tmp_path):
    queue = TaskQueue(tmp_path / "state.db")
    task = queue.submit({})
    lease = queue.claim("worker")
    version = queue.control(lease).steer_version
    queue.steer(task.task_id, {"instruction": "amend result"})
    with pytest.raises(TaskSteered):
        queue.finish(lease, "stale result", steer_version=version)
    assert queue.get(task.task_id).status == "running"
    queue.cancel(task.task_id)
    assert queue.finish(lease, "stale result", steer_version=version).status == "cancelled"


def test_partial_upstream_blocks_dependents_and_queue_one_refreshes_base_commit(tmp_path):
    from deepheart.scheduling.scheduler import TaskSubmission

    queue = TaskQueue(tmp_path / "dag.sqlite")
    queue.submit_batch("b1", [
        TaskSubmission("step-1", {"req": "a"}, pool="code"),
        TaskSubmission("step-2", {"req": "b"}, pool="light", depends_on=("step-1",)),
    ])
    lease = queue.claim("w1", pool="code")
    assert lease is not None and lease.task.task_id == "step-1"
    finished = queue.finish(lease, {"status": "partial", "summary": "ran out of hops"})
    assert finished.status == "completed"
    assert queue.claim("w2", pool="light") is None
    assert queue.get("step-2").status == "failed"

    payload_1 = {"repo": "/repo/a", "base_commit": "1" * 40, "request": "r", "test_command": ["pytest"], "max_hops": 4}
    payload_2 = {"repo": "/repo/a", "base_commit": "2" * 40, "request": "r", "test_command": ["pytest"], "max_hops": 4}
    r1 = queue.submit_trigger(
        "src-1", "evt-1", TaskSubmission("trig-1", payload_1, pool="code", resource_key="/repo/a"),
        overlap="queue_one",
    )
    assert r1.outcome == "queued"
    r2 = queue.submit_trigger(
        "src-1", "evt-2", TaskSubmission("trig-2", payload_2, pool="code", resource_key="/repo/a"),
        overlap="queue_one",
    )
    assert r2.outcome == "coalesced" and r2.task_id == "trig-1"
    assert queue.get("trig-1").payload["base_commit"] == "2" * 40
