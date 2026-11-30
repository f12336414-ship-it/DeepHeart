from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from deepheart.runtime.storage.store import (
    ArtifactConflict, ArtifactLimit, ArtifactStore, EffectConflict, EffectNotStarted, EffectStore, IndeterminateEffect,
)


def test_materialize_checks_total_artifact_bytes_before_creating_target(tmp_path):
    store = ArtifactStore(tmp_path / "state.db")
    first = store.put("task", "first.txt", b"abc")
    second = store.put("task", "second.txt", b"def")
    target = tmp_path / "inputs"
    with pytest.raises(ArtifactLimit, match="exceed 5"):
        store.materialize("task", [first, second], target, max_bytes=5)
    assert not target.exists()
    assert store.materialize("task", [first, first, second], target, max_bytes=6) == target


def test_immutable_snapshots_reopen_and_materialize_within_task(tmp_path):
    db = tmp_path / "state.db"
    store = ArtifactStore(db)
    aid = store.put("task-a", "说明.txt", "hello", artifact_id="report")
    assert store.put("task-a", "说明.txt", "hello", artifact_id=aid) == aid
    with pytest.raises(ArtifactConflict):
        store.put("task-a", "说明.txt", "replacement", artifact_id=aid)
    with pytest.raises(KeyError):
        store.read("task-b", aid)
    store.put("task-b", "info.txt", b"other scoped content", artifact_id=aid)
    binary = store.put("task-a", "data.bin", b"\xff\0")
    assert store.put("task-a", "data.bin", b"\xff\0") == binary

    restarted = ArtifactStore(db)
    assert restarted.read_only_view("task-a", [aid]) == {"/inputs/report/说明.txt": "hello"}
    assert restarted.read("task-b", aid).content == b"other scoped content"
    target = restarted.materialize("task-a", [binary, aid, aid], tmp_path / "inputs")
    assert (target / binary / "data.bin").read_bytes() == b"\xff\0"
    assert (target / aid / "说明.txt").read_text(encoding="utf-8") == "hello"
    with pytest.raises(FileExistsError):
        restarted.materialize("task-a", [aid], target)


def test_rollback_preserves_the_digest_of_an_accepted_artifact_after_rehydration(tmp_path):
    store = ArtifactStore(tmp_path / "state.db")
    with store.stage_intake({"task": "lock"}) as writer:
        accepted = writer.put("task", "file.txt", "original", artifact_id="release")
    store.resolve_intake("task", "lock", keep=True)
    assert store.collect_unreferenced("task", (), older_than=float("inf")) == (accepted,)

    with store.stage_intake({"task": "lock"}) as writer:
        writer.put("task", "file.txt", "original", artifact_id=accepted)
    assert store.resolve_intake("task", "lock", keep=False) == 1
    with pytest.raises(ArtifactConflict):
        store.put("task", "file.txt", "replacement", artifact_id=accepted)


def test_legacy_intake_does_not_erase_digest_without_creation_provenance(tmp_path):
    db = tmp_path / "state.db"
    store = ArtifactStore(db)
    aid = store.put("old-task", "file.txt", "legacy", artifact_id="release")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DROP TABLE artifact_intake")
        conn.execute("""CREATE TABLE artifact_intake (
            task_id TEXT NOT NULL, artifact_id TEXT NOT NULL, lock_id TEXT NOT NULL, staged_at REAL NOT NULL,
            PRIMARY KEY (task_id, artifact_id)
        )""")
        conn.execute("INSERT INTO artifact_intake VALUES (?, ?, ?, ?)", ("old-task", aid, "lock", 0))

    reopened = ArtifactStore(db)
    assert reopened.resolve_intake("old-task", "lock", keep=False) == 1
    assert reopened.staged_intakes(older_than=float("inf")) == ()
    with pytest.raises(ArtifactConflict):
        reopened.put("old-task", "file.txt", "replacement", artifact_id=aid)
    with reopened.stage_intake({"new-task": "new-lock"}) as writer:
        writer.put("new-task", "file.txt", "abandoned", artifact_id=aid)
    reopened.resolve_intake("new-task", "new-lock", keep=False)
    assert reopened.put("new-task", "file.txt", "new submission", artifact_id=aid) == aid


@pytest.mark.parametrize("component", ["..", "../x", "a/b", "a\\b", "c:stream", "name.", "NUL.txt"])
def test_snapshot_rejects_unsafe_path_components(component, tmp_path):
    store = ArtifactStore(tmp_path / "state.db")
    with pytest.raises(ValueError):
        store.put("task", component, "content")
    with pytest.raises(ValueError):
        store.put("task", "file", "content", artifact_id=component)


def test_effects_block_replay_after_process_hard_exit_until_reconciled(tmp_path):
    db = tmp_path / "state.db"
    proof = tmp_path / "provider-result.txt"
    script = """
import os
import sys
from pathlib import Path
from deepheart.runtime.storage.store import EffectStore

def action(operation_id):
    with Path(sys.argv[2]).open('x', encoding='utf-8') as output:
        output.write(operation_id)
    os._exit(17)

EffectStore(sys.argv[1]).execute('operation', {'task': 1}, action)
"""
    assert subprocess.run([sys.executable, "-c", script, str(db), str(proof)], check=False).returncode == 17
    recovered = EffectStore(db)

    def duplicate(_):
        pytest.fail("Durable reservation allowed duplicate dispatch")

    with pytest.raises(IndeterminateEffect):
        recovered.execute("operation", {"task": 1}, duplicate, reconcile=lambda _: None)
    evidence = {"provider_id": proof.read_text(encoding="utf-8")}
    assert recovered.execute("operation", {"task": 1}, duplicate, reconcile=lambda _: evidence) == evidence
    assert EffectStore(db).execute("operation", {"task": 1}, duplicate) == evidence
    with pytest.raises(EffectConflict):
        recovered.execute("operation", {"task": 2}, duplicate)


def test_effects_retry_a_proven_pre_dispatch_failure_without_rebinding_request(tmp_path):
    store = EffectStore(tmp_path / "state.db")

    def blocked(_):
        raise EffectNotStarted("tool is unavailable")

    with pytest.raises(EffectNotStarted, match="tool is unavailable"):
        store.execute("operation", {"value": 1}, blocked)
    with pytest.raises(EffectConflict):
        store.execute("operation", {"value": 2}, blocked)
    assert store.execute("operation", {"value": 1}, lambda _: None) is None
    assert store.execute("operation", {"value": 1}, blocked) is None


@pytest.mark.parametrize("phase", ["preflight", "dispatched"])
def test_deferred_effect_recovers_only_before_transport_dispatch(tmp_path, phase):
    db = tmp_path / "state.db"
    script = """
import os
import sys
from deepheart.runtime.storage.store import EffectStore

def interrupt(begin):
    if sys.argv[2] == 'dispatched':
        begin()
    os._exit(17)

EffectStore(sys.argv[1]).execute_on_dispatch('operation', {'task': 1}, interrupt)
"""
    assert subprocess.run([sys.executable, "-c", script, str(db), phase], check=False).returncode == 17
    recovered = EffectStore(db)
    with pytest.raises(EffectConflict):
        recovered.execute_on_dispatch("operation", {"task": 2}, lambda _: pytest.fail("different approval"))
    if phase == "dispatched":
        with pytest.raises(IndeterminateEffect):
            recovered.execute_on_dispatch("operation", {"task": 1}, lambda _: pytest.fail("duplicate write"))
        return

    def submit(begin):
        begin()
        return "receipt"

    assert recovered.execute_on_dispatch("operation", {"task": 1}, submit) == "receipt"
    assert EffectStore(db).execute_on_dispatch("operation", {"task": 1}, lambda _: pytest.fail("duplicate")) == "receipt"


def test_overlapping_preflights_cannot_dispatch_the_same_write_twice(tmp_path):
    store = EffectStore(tmp_path / "state.db")
    entered, release = Event(), Event()
    calls = []

    def first(begin):
        entered.set()
        assert release.wait(timeout=5)
        begin()
        calls.append("first")

    def second(begin):
        begin()
        calls.append("second")
        return "receipt"

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(store.execute_on_dispatch, "write", {}, first)
        try:
            assert entered.wait(timeout=5)
            assert store.execute_on_dispatch("write", {}, second) == "receipt"
        finally:
            release.set()
        assert future.result(timeout=5) == "receipt"
    assert calls == ["second"] and store.completed_result("write") == "receipt"


def test_concurrent_effect_reservation_dispatches_once(tmp_path):
    db = tmp_path / "state.db"
    first, second = EffectStore(db), EffectStore(db)
    running, release = Event(), Event()

    def action(_):
        running.set()
        assert release.wait(timeout=5)
        return "result"

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(first.execute, "op", {}, action)
        try:
            assert running.wait(timeout=5)
            with pytest.raises(IndeterminateEffect):
                second.execute("op", {}, lambda _: pytest.fail("Duplicate action"))
        finally:
            release.set()
        assert future.result(timeout=5) == "result"
