import json
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

from deepheart.bots.registry import BotCard, BotRegistry
from deepheart.capabilities.assistant.assistant_runtime import AssistantJournal, assistant_checkpoint_root, assistant_operation_key
from deepheart.capabilities.coding.runner import coder_session_root, review_session_root
from deepheart.entrypoints.channels import LocalChannels
from deepheart.runtime.errors import RelayError
from deepheart.runtime.models.model_router import BudgetStore, ModelSpec, TokenUsage
from deepheart.runtime.risk_policy import publication_approval
from deepheart.runtime.state import assistant_graph_thread, relay_thread, task_lock
from deepheart.runtime.storage.store import ArtifactStore, EffectStore, IndeterminateEffect
from deepheart.scheduling.scheduler import TaskConflict, TaskQueue, queue_for
from deepheart.workflows import runtime_gc
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.runtime_gc import collect_runtime
from deepheart.workflows.runtime_stores import SQLiteCheckpointProvider, SQLiteRuntimeStores
from deepheart.workflows.worker import CodingWorker, submit_publication_approval
from test_assistance import _Scripted, call
from test_publication import remote
from test_relay import FixtureRunner, _TEST
from test_workspace import git, repo


@pytest.mark.parametrize("legacy_store", [False, True])
def test_cancelled_readonly_handoff_reclaims_temporary_runtime_after_queue_retention(tmp_path, monkeypatch, legacy_store):
    monkeypatch.delenv("DEEPHEART_MODEL_ROUTER_CONFIG", raising=False)
    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    if legacy_store:
        queue = stores.queue()
        legacy_queue = SimpleNamespace(get=queue.get, events=queue.events, list_tasks=queue.list_tasks)
        monkeypatch.setattr(stores, "queue", lambda: legacy_queue)
    channels = LocalChannels(state)
    source = tmp_path / "notes.txt"
    source.write_bytes(b"Approved fixture evidence")
    task = channels.submit_readonly("Analyze the authorized notes", [source])
    thread = relay_thread(task.task_id)
    evidence, = task.payload["snapshot_ids"]
    specialist = "aux-writer"
    responses = [
        call("spawn_bot", "spawn", bot_id=specialist, duty="Summarize notes", instructions="Read the notes"),
        call("handoff_bot", "handoff", to_bot_id=specialist, goal="Summarize notes",
             summary="Authorized source available", artifact_ids=[evidence]),
    ]
    worker = CodingWorker(state, "worker", lambda: pytest.fail("Unexpected coding runner"),
                          lambda: _Scripted(responses=responses), pool="light")
    registry = stores.registry()
    advance = worker._advance

    def cancel_between_hops(engine, queued_task, task_thread):
        report = advance(engine, queued_task, task_thread)
        assert report["status"] == "paused" and report["next_role"] == specialist
        assert channels.cancel(task.task_id).status == "running"
        assert not collect_runtime(state, retention_seconds=0, now=time.time() + 60,
                                   stores=stores).ephemeral_bots_withdrawn
        assert registry.get(specialist, task_id=thread).status == "active"
        return report

    monkeypatch.setattr(worker, "_advance", cancel_between_hops)
    cancelled = worker.run_once()
    assert cancelled.status == "cancelled" and cancelled.cancel_requested
    assert worker.run_once() is None
    events = channels.events(task_id=task.task_id)
    terminal = events[-1]
    assert terminal.kind == "status_changed" and terminal.body["status"] == "cancelled"
    cancelled_at = datetime.fromisoformat(terminal.recorded_at).timestamp()
    engine = RelayEngine(state, stores=stores)
    role = registry.get(specialist, task_id=thread)
    report = engine.status(thread)
    refs = engine.runtime_task(thread)
    assert refs.resumable and refs.checkpoint_at < cancelled_at and role.lifecycle == "ephemeral" and role.status == "active"
    relay_config = {"configurable": {"thread_id": thread}}
    agent_config = {"configurable": {"thread_id": assistant_graph_thread(thread, 1, 0)}}
    with stores.checkpoints.relay() as saver:
        history = tuple(saver.list(relay_config))
        assert len(history) > 1
    with stores.checkpoints.agents() as saver:
        assert saver.get_tuple(agent_config) is not None

    direct_thread = "direct-handoff"
    direct = RelayEngine(state, assistant_model_factory=lambda: _Scripted(responses=responses))
    assert direct.start_assistance("Analyze the same notes separately", [source], task_id=direct_thread,
                                   hops=1)["status"] == "paused"
    operation = json.dumps([thread, 1, "assistance"])
    effects = stores.effects()
    decision = effects.completed_result(operation)
    checkpoint_root = assistant_checkpoint_root(state, thread)
    cache = (checkpoint_root.parent if legacy_store else checkpoint_root) / assistant_operation_key(operation)
    cache.mkdir(parents=True)
    (cache / "graph.sqlite").write_bytes(b"isolated runtime cache")
    journal = AssistantJournal(effects, state, thread, operation)
    model_receipt = journal.prefix + "model/fixture"
    response = {"status": 200, "body": "historical model response"}
    effects.execute(model_receipt, {}, lambda _: response)
    budget = BudgetStore(state / "models.sqlite")
    model = ModelSpec("fixture", "fixture", "local", "internal", "workhorse", frozenset(), 100, 20, "1", "1")
    request_id = json.dumps([operation, "fixture"])
    budget.reserve(request_id, model, TokenUsage(10, 5))

    retention = 60
    early = collect_runtime(state, retention_seconds=retention,
                            now=(refs.checkpoint_at + cancelled_at) / 2 + retention, stores=stores)
    assert early.ephemeral_bots_withdrawn == early.agent_checkpoint_threads_removed == 0
    assert registry.get(specialist, task_id=thread) == role
    with stores.checkpoints.agents() as saver:
        assert saver.get_tuple(agent_config) is not None

    def collect_expired():
        return collect_runtime(state, retention_seconds=retention, now=cancelled_at + retention + 1, stores=stores)

    with task_lock(state, thread):
        assert collect_expired().ephemeral_bots_withdrawn == 0
    unpaid = collect_expired()
    assert unpaid.ephemeral_bots_withdrawn == 1
    assert unpaid.assistant_checkpoints_removed == unpaid.agent_checkpoint_threads_removed == 0
    assert cache.is_dir() and effects.completed_result(model_receipt) == response
    assert stores.model_accounting([operation]).unresolved_bills == 1
    assert registry.get_version(specialist, role.version, task_id=thread) == replace(role, status="archived")
    assert registry.usage(specialist, task_id=thread).cooling == "purged"

    pending_receipt = journal.prefix + "tool/fixture"

    def unknown(_):
        raise IndeterminateEffect("External tool reply was lost")

    with pytest.raises(IndeterminateEffect):
        effects.execute(pending_receipt, {}, unknown)
    budget.settle(request_id, TokenUsage(8, 2))
    unresolved = collect_expired()
    assert unresolved.assistant_checkpoints_removed == unresolved.agent_checkpoint_threads_removed == 0
    assert cache.is_dir() and effects.operation_status(pending_receipt) == "pending"

    effects.execute(pending_receipt, {}, unknown, reconcile=lambda _: {"confirmed": True})
    expired = collect_expired()
    assert expired.assistant_checkpoints_removed == expired.agent_checkpoint_threads_removed == 1
    assert expired.assistant_model_bodies_compacted == expired.relay_histories_pruned == expired.artifacts_removed == 0
    assert not cache.exists()
    with stores.checkpoints.agents() as saver:
        assert saver.get_tuple(agent_config) is None
        assert saver.get_tuple({"configurable": {"thread_id": assistant_graph_thread(direct_thread, 1, 0)}}) is not None
    with stores.checkpoints.relay() as saver:
        assert tuple(saver.list(relay_config)) == history
    assert registry.get(specialist, task_id=direct_thread).status == "active"
    assert effects.completed_result(operation) == decision and effects.completed_result(model_receipt) == response
    assert stores.model_accounting([operation]).settled_cost == 10
    with pytest.raises(TaskConflict, match="no resumable pause"):
        channels.resume(task.task_id)
    assert channels.status(task.task_id) == cancelled
    assert channels.events(task_id=task.task_id) == events
    assert engine.status(thread) == report
    assert stores.artifacts().read(thread, evidence).content == source.read_bytes()
    repeated = collect_expired()
    assert repeated.ephemeral_bots_withdrawn == repeated.assistant_checkpoints_removed == repeated.agent_checkpoint_threads_removed == 0


def test_terminal_history_and_sessions_expire_without_losing_delivery_or_recovery(tmp_path, repo, remote, monkeypatch):
    monkeypatch.delenv("DEEPHEART_RISK_POLICY", raising=False)
    monkeypatch.delenv("DEEPHEART_MODEL_ROUTER_CONFIG", raising=False)
    state = tmp_path / "state"
    coding = RelayEngine(state, FixtureRunner)
    published = coding.start(repo, "Set the answer", _TEST, task_id="done")
    paused = coding.start(repo, "Set the answer independently", _TEST, task_id="unfinished", hops=1)
    assert published["status"] == "succeeded" and paused["status"] == "paused"
    patch = coding.approved_patch("done")

    assistant = RelayEngine(state, assistant_model_factory=lambda: _Scripted(responses=[
        call("finish_task", "answer", summary="Verified local observation", artifact_ids=[]),
    ]))
    analyzed = assistant.start_assistance("Examine the local fixture", task_id="analysis")
    assert analyzed["status"] == "succeeded"

    def history(db, thread):
        with sqlite3.connect(state / db) as conn:
            return tuple(conn.execute(
                "SELECT checkpoint_id, parent_checkpoint_id FROM checkpoints WHERE thread_id = ? ORDER BY checkpoint_id",
                (thread,),
            )), conn.execute("SELECT count(*) FROM writes WHERE thread_id = ?", (thread,)).fetchone()[0]

    def session_paths(thread):
        worktree = coding.runtime_task(thread).workspace / "coder"
        runner = state / "runner"
        return [coder_session_root(runner, worktree, protocol) for protocol in ("codex", "claude", "agy")] + [
            review_session_root(runner, thread),
        ]

    discarded_sessions = session_paths("done")
    retained_sessions = session_paths("unfinished") + [state / "runner" / "review-old-unowned"]
    for directory in discarded_sessions + retained_sessions:
        directory.mkdir(parents=True)
        (directory / "session.jsonl").write_text("synthetic session contents", encoding="utf-8")
    original = {task: history("checkpoints.sqlite", task) for task in ("done", "unfinished", "analysis")}
    private_assistant = assistant_graph_thread("analysis", 1, 0)
    assert all(len(rows) > 1 and writes > 0 for rows, writes in original.values())
    assert len(history("agent-checkpoints.sqlite", private_assistant)[0]) > 1
    terminal_at = max(coding.runtime_task(task).checkpoint_at for task in original)
    retention = 60
    before_expiry = collect_runtime(state, retention_seconds=retention, now=terminal_at + retention - 30)
    assert before_expiry.relay_histories_pruned == before_expiry.coding_session_roots_removed == 0
    assert {task: history("checkpoints.sqlite", task) for task in original} == original

    decision = publication_approval("done", "done", {
        "remote": str(remote), "branch": "main", "tree": published["approved_tree"],
        "base_commit": published["base_commit"], "steer_version": published["steer_version"],
    }, force=True)
    pending = submit_publication_approval(state, decision)
    publisher = CodingWorker(state, "approval", FixtureRunner)
    assert publisher.run_once().status == "paused"
    expires = terminal_at + retention + 1
    protected = collect_runtime(state, retention_seconds=retention, now=expires)
    assert protected.relay_histories_pruned == protected.agent_checkpoint_threads_removed == 1
    assert protected.coding_session_roots_removed == 0
    assert history("checkpoints.sqlite", "done") == original["done"]
    assert history("agent-checkpoints.sqlite", private_assistant) == ((), 0)
    assert assistant.status("analysis") == analyzed

    channels = LocalChannels(state)
    approval = channels.pending_approval(pending.task_id)
    channels.approve(pending.task_id, pause_version=approval.pause_version, action_sha256=approval.action_sha256)
    receipt = publisher.run_once()
    assert receipt.status == "completed"
    with task_lock(state, "done"):
        assert collect_runtime(state, retention_seconds=retention, now=expires).relay_histories_pruned == 0

    collected = collect_runtime(state, retention_seconds=retention, now=expires)
    assert collected.relay_histories_pruned == 1 and collected.coding_session_roots_removed == 4
    assert all(not directory.exists() for directory in discarded_sessions)
    assert all(directory.is_dir() for directory in retained_sessions)
    ((latest_id, parent),), kept_writes = history("checkpoints.sqlite", "done")
    assert latest_id == original["done"][0][-1][0] and parent is None and kept_writes < original["done"][1]
    assert history("checkpoints.sqlite", "unfinished") == original["unfinished"]
    assert coding.approved_patch("done") == patch
    restarted = RelayEngine(state)
    assert restarted.status("done") == restarted.resume("done") == published
    assert restarted.publish("done", str(remote), "main")["commit"] == receipt.result["publication"]["commit"]
    assert git(remote, "rev-parse", "main^{tree}") == published["approved_tree"]
    assert coding.resume("unfinished")["status"] == "succeeded"

    reflection = CodingWorker(state, "reflection", FixtureRunner, pool="light").run_once()
    assert reflection.status == "completed" and reflection.result["samples"]


def test_gc_only_removes_owned_workspace_after_queue_and_checkpoint_close(tmp_path):
    state = tmp_path / "runtime"
    queue = queue_for(state)
    engine = RelayEngine(state)
    paths = {name: state / "workspaces" / f"relay-{name}" for name in ("done", "unfinished", "leased", "approved")}
    paths["outside"] = tmp_path / "relay-outside"
    for path in paths.values():
        path.mkdir(parents=True)
    (paths["approved"] / "coder").mkdir()
    (paths["approved"] / "repo.git").mkdir()
    with engine._graph() as graph:
        for name in paths:
            task = queue.submit({}, task_id=name)
            lease = queue.claim("worker")
            assert lease.task.task_id == name
            if name != "leased":
                queue.finish(lease, "terminal")
            config = {"configurable": {"thread_id": relay_thread(task.task_id)}}
            unfinished = name == "unfinished"
            outcome = "running" if unfinished else "succeeded" if name == "approved" else "failed"
            graph.update_state(config, {"workspace_root": str(paths[name]), "outcome": outcome},
                               as_node="__start__" if unfinished else "run_bot")
            assert bool(graph.get_state(config).next) == unfinished
    # Base both sides of the retention boundary on the filesystem clock.
    workspace_times = [path.stat().st_mtime for path in paths.values()]
    early = collect_runtime(state, retention_seconds=0, now=min(workspace_times) - 1)
    assert not early.workspaces_removed and not early.checkouts_removed
    receipt = collect_runtime(state, retention_seconds=0, now=max(workspace_times) + 1)
    assert receipt.workspaces_removed == ("done",)
    assert receipt.checkouts_removed == ("approved",)
    assert not paths["done"].exists()
    assert all(paths[name].is_dir() for name in ("unfinished", "leased", "outside"))
    assert (paths["approved"] / "repo.git").is_dir() and not (paths["approved"] / "coder").exists()
    assert collect_runtime(state, retention_seconds=0).workspaces_removed == ()


def test_cooling_uses_direct_and_queued_role_references_without_freezing_others(tmp_path):
    state = tmp_path / "runtime"
    queue = queue_for(state)
    leased = queue.submit({}, task_id="leased")
    queue.claim("worker")
    registry = BotRegistry(state / "relay.sqlite")
    for bot_id in ("direct-role", "queued-role", "unrelated"):
        registry.register(BotCard(bot_id, bot_id, "example", "instructions"))
    engine = RelayEngine(state)
    with engine._graph() as graph:
        for thread, role in (("direct-observer", "direct-role"), (relay_thread(leased.task_id), "queued-role")):
            config = {"configurable": {"thread_id": thread}}
            graph.update_state(config, {"current_role": role, "outcome": "running"}, as_node="__start__")
    later = registry.usage("unrelated").last_used + 31 * 86400
    collected = collect_runtime(state, now=later)
    assert [(bot.bot_id, bot.cooling) for bot in collected.bot_states_changed] == [("unrelated", "archived")]
    assert registry.get("direct-role").status == "active"
    assert registry.get("queued-role").status == "active"


def test_gc_without_relay_checkpoints_does_not_decode_historical_queue_rows(tmp_path, monkeypatch):
    state = tmp_path / "runtime"
    queue = queue_for(state)
    for index in range(24):
        prior = queue.submit({"request": "A historical fixture"}, task_id=f"finished-{index}")
        lease = queue.claim("fixture")
        assert lease.task.task_id == prior.task_id
        queue.finish(lease, {"report": "ordinary fixture " * 128})
    queue.submit({"kind": "reflection"}, task_id="maintenance")
    registry = BotRegistry(state / "relay.sqlite")
    for role in ("coder", "reviewer", "unrelated"):
        registry.register(BotCard(role, role, "fixture", "prompt"))
    before = (queue.events(), queue.get("finished-23"))
    assert not (state / "checkpoints.sqlite").exists()

    def reject_decode(*_args, **_kwargs):
        pytest.fail("GC attempted to decode queue payloads without a relay checkpoint")

    with monkeypatch.context() as patch:
        patch.setattr(TaskQueue, "list_tasks", reject_decode)
        patch.setattr(TaskQueue, "get", reject_decode)
        collected = collect_runtime(state, now=registry.usage("unrelated").last_used + 31 * 86400)
    assert [(bot.bot_id, bot.cooling) for bot in collected.bot_states_changed] == [("unrelated", "archived")]
    assert all(registry.get(role).status == "active" for role in ("coder", "reviewer"))
    assert (queue.events(), queue.get("finished-23")) == before


@pytest.mark.parametrize("insert_late", [False, True])
def test_gc_processes_bounded_checkpoint_pages_and_keeps_orphan_threads(tmp_path, monkeypatch, insert_late):
    state = tmp_path / "runtime"
    pages = []

    class PagingCheckpoints(SQLiteCheckpointProvider):
        def task_threads(self, *, after="", limit=None):
            assert limit == 2
            if after == "bravo":
                with self.relay() as saver:
                    assert saver.get_tuple({"configurable": {"thread_id": "alpha"}}).parent_config is None
                if insert_late:
                    with engine._graph() as graph:
                        config = {"configurable": {"thread_id": "zz-late"}}
                        for _ in range(2):
                            graph.update_state(config, {"outcome": "failed"}, as_node="run_bot")
            result = super().task_threads(after=after, limit=limit)
            pages.append((after, result))
            return result

    monkeypatch.setattr(runtime_gc, "_CHECKPOINT_PAGE_SIZE", 2, raising=False)
    stores = SQLiteRuntimeStores(state, checkpoints=PagingCheckpoints(state))
    queue = stores.queue()
    completed = queue.submit({"request": "Preserve the queue receipt"}, task_id="finished")
    queue.finish(queue.claim("fixture"), {"result": "ordinary fixture"})
    before = (queue.events(), queue.get(completed.task_id))
    engine = RelayEngine(state, stores=stores)
    threads = ("alpha", "bravo", relay_thread(completed.task_id), "queue:orphan", "zulu")
    with engine._graph() as graph:
        for thread in threads:
            config = {"configurable": {"thread_id": thread}}
            graph.update_state(config, {"outcome": "failed"}, as_node="run_bot")
            graph.update_state(config, {"outcome": "failed"}, as_node="run_bot")
    cutoff = max(engine.runtime_task(thread).checkpoint_at for thread in threads) + 3600
    receipt = collect_runtime(state, retention_seconds=0, now=cutoff, stores=stores)
    tail = ("zulu", "zz-late") if insert_late else ("zulu",)
    assert pages == [("", threads[:2]), ("bravo", threads[2:4]), ("queue:orphan", tail)]
    assert receipt.relay_histories_pruned == 4
    with stores.checkpoints.relay() as saver:
        assert saver.get_tuple({"configurable": {"thread_id": "queue:orphan"}}).parent_config is not None
        if insert_late:
            assert saver.get_tuple({"configurable": {"thread_id": "zz-late"}}).parent_config is not None
    assert (queue.events(), queue.get(completed.task_id)) == before


def test_gc_rechecks_legacy_queue_owner_before_pruning(tmp_path):
    state = tmp_path / "runtime"
    queue = queue_for(state)
    task = queue.submit({}, task_id="changed")
    queue.finish(queue.claim("fixture"), {"result": "ordinary fixture"})
    registry = BotRegistry(state / "relay.sqlite")
    registry.register(BotCard("changed-role", "Fixture role", "fixture", "prompt"))
    lookups = []

    class LegacyQueue:
        def list_tasks(self):
            return queue.list_tasks()

        def get(self, task_id):
            lookups.append(task_id)
            task = queue.get(task_id)
            return task if len(lookups) == 1 else replace(task, status="paused")

    class ExternalStores(SQLiteRuntimeStores):
        def queue(self):
            return LegacyQueue()

    checkpoint_store = SQLiteCheckpointProvider(state)

    def legacy_threads(*, after="", limit=None):
        assert after == "" and limit is None
        return checkpoint_store.task_threads()

    checkpoints = SimpleNamespace(
        relay=checkpoint_store.relay, agents=checkpoint_store.agents,
        has_relay=checkpoint_store.has_relay, task_threads=legacy_threads,
    )
    stores = ExternalStores(state, checkpoints=checkpoints)
    engine = RelayEngine(state, stores=stores)
    config = {"configurable": {"thread_id": relay_thread(task.task_id)}}
    with engine._graph() as graph:
        for _ in range(2):
            graph.update_state(config, {"outcome": "failed", "current_role": "changed-role"}, as_node="run_bot")
    receipt = collect_runtime(state, retention_seconds=0, now=registry.usage("changed-role").last_used + 31 * 86400,
                              stores=stores)
    assert lookups == [task.task_id, task.task_id]
    assert receipt.relay_histories_pruned == 0
    assert registry.get("changed-role").status == "active"


def test_invalid_attachment_does_not_leave_a_partial_intake(tmp_path):
    state = tmp_path / "runtime"
    retained = tmp_path / "normal.txt"
    retained.write_text("Only a synthetic attachment.", encoding="utf-8")
    inputs = [retained, tmp_path / "missing.txt"]
    channels = LocalChannels(state)
    with pytest.raises(RelayError, match="regular file"):
        channels.submit_readonly("Read two attachments", inputs, task_id="bad-inputs")
    assert not channels.queue.list_tasks()

    with pytest.raises(RelayError, match="regular file"):
        RelayEngine(state).start_assistance("Read two attachments", inputs, task_id="bad-direct")
    with sqlite3.connect(state / "relay.sqlite") as conn:
        assert conn.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM artifact_intake").fetchone()[0] == 0


def test_gc_recovers_unacknowledged_intakes_without_removing_accepted_or_active_files(tmp_path):
    state = tmp_path / "runtime"
    queue = queue_for(state)
    store = ArtifactStore(state / "relay.sqlite")
    ordinary = store.put(relay_thread("abandoned"), "existing.txt", "Existing artifact")
    crash = subprocess.run([sys.executable, "-c", """
import os
import sys
from pathlib import Path
from deepheart.runtime.state import relay_thread, task_lock
from deepheart.runtime.storage.store import ArtifactStore

state = Path(sys.argv[1])
thread = relay_thread('abandoned')
with task_lock(state, 'abandoned'):
    with ArtifactStore(state / 'relay.sqlite').stage_intake({thread: 'abandoned'}) as writer:
        writer.put(thread, 'intake.txt', 'Abandoned staged bytes', artifact_id='staged')
    os._exit(23)
""", str(state)], timeout=20, check=False)
    assert crash.returncode == 23
    accepted = relay_thread("accepted")
    active = relay_thread("active")
    with task_lock(state, "accepted"), store.stage_intake({accepted: "accepted"}) as writer:
        accepted_id = writer.put(accepted, "kept.txt", "Referenced by receipt")
    queue.submit({"snapshot_ids": [accepted_id]}, task_id="accepted")
    with task_lock(state, "active"):
        with store.stage_intake({active: "active"}) as writer:
            active_id = writer.put(active, "input.txt", "Still being accepted")
        assert collect_runtime(state, retention_seconds=0).artifacts_removed == 1
        assert store.read(active, active_id).content == b"Still being accepted"

    assert store.read(accepted, accepted_id).content == b"Referenced by receipt"
    assert store.read(relay_thread("abandoned"), ordinary).content == b"Existing artifact"
    with pytest.raises(KeyError):
        store.read(relay_thread("abandoned"), "staged")
    assert collect_runtime(state, retention_seconds=0).artifacts_removed == 1
    assert store.staged_intakes(older_than=time.time()) == ()


def test_gc_adopts_legacy_layout_only_for_the_bound_terminal_operation(tmp_path):
    state = tmp_path / "runtime"
    engine = RelayEngine(state)
    effects = EffectStore(state / "relay.sqlite")
    legacy_dirs = {}
    for task in ("done", "pending"):
        op = json.dumps([task, 1, "assistance"], ensure_ascii=False)
        key = assistant_operation_key(op)
        journal = AssistantJournal(effects, state, task, op)
        target = assistant_checkpoint_root(state, task).parent / key
        target.mkdir(parents=True)
        (target / "graph.sqlite").write_bytes(b"The collector must never decode child files")
        legacy_prefix = f"fastbot-assistant/{key}/"
        effects.execute(op, {}, lambda _: {})
        effects.execute(legacy_prefix + "model/a", {}, lambda _: {"status": 200, "body": "ordinary fixture"})
        assert journal.legacy and journal.checkpoint == target and journal.prefix == legacy_prefix
        legacy_dirs[task] = target
        with engine._graph() as graph:
            config = {"configurable": {"thread_id": task}}
            graph.update_state(config, {"outcome": "succeeded" if task == "done" else "running"},
                               as_node="run_bot" if task == "done" else "__start__")

    op = json.dumps(["pending", 1, "assistance"])
    conflict = assistant_checkpoint_root(state, "pending") / assistant_operation_key(op)
    conflict.mkdir(parents=True)
    with pytest.raises(IndeterminateEffect, match="both legacy and current|Both legacy and current"):
        AssistantJournal(effects, state, "pending", op).verify_known()

    gc = collect_runtime(state, retention_seconds=0)
    assert (gc.assistant_checkpoints_removed, gc.assistant_model_bodies_compacted) == (1, 1)
    assert not legacy_dirs["done"].exists() and legacy_dirs["pending"].is_dir() and conflict.is_dir()


def test_gc_drops_digest_created_before_readonly_submission_was_accepted(tmp_path):
    state = tmp_path / "runtime"
    source = tmp_path / "normal.txt"
    source.write_text("Only a synthetic attachment.", encoding="utf-8")
    crash = subprocess.run([sys.executable, "-c", """
import os
import sys
from deepheart.entrypoints.cli import main
from deepheart.scheduling.scheduler import TaskQueue

def exit_before_accepting(*args, **kwargs):
    os._exit(23)

TaskQueue.submit = exit_before_accepting
main(['--state-dir', sys.argv[1], 'submit-assist', '--task-id', 'abandoned',
      '--request', 'Read the attachment', '--input', sys.argv[2]])
""", str(state), str(source)], timeout=20, check=False)
    assert crash.returncode == 23
    assert not queue_for(state).list_tasks()
    with sqlite3.connect(state / "relay.sqlite") as conn:
        staged_at, = conn.execute("SELECT staged_at FROM artifact_intake").fetchone()
    assert collect_runtime(state, retention_seconds=0, now=staged_at).artifacts_removed == 1
    with sqlite3.connect(state / "relay.sqlite") as conn:
        assert conn.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM artifact_intake").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM artifact_retention").fetchone()[0] == 0
