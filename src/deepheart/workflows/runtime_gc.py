from __future__ import annotations

import json
import math
import re
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from filelock import Timeout

from deepheart.capabilities.assistant.assistant_runtime import assistant_checkpoint_root, assistant_operation_key, assistant_task_prefix
from deepheart.capabilities.browser.attended_runtime import collect_attended_runtime
from deepheart.capabilities.browser.browser import collect_browser_runtime
from deepheart.capabilities.browser.desktop_view import collect_desktop_runtime
from deepheart.capabilities.documents.document_view import collect_document_views
from deepheart.bots.registry import BotUsage
from deepheart.capabilities.coding.runner import coder_session_root, review_session_root
from deepheart.runtime.state import assistant_graph_thread, fork_graph_thread, private_state_directory, task_lock, relay_thread
from deepheart.runtime.storage.checkpoints import CheckpointProvider, RuntimeStoreProvider, RuntimeTaskReferences
from deepheart.runtime.storage.store import EffectStore
from deepheart.scheduling.scheduler import TaskEvent, TaskQueue, TaskStatus
from .engine import RelayEngine
from .runtime_stores import RuntimeStoreExtensions, SQLiteRuntimeStores


_FINAL = {"completed", "failed", "cancelled"}
_CHECKPOINT_PAGE_SIZE = 128


@dataclass(frozen=True, slots=True)
class CollectionResult:
    workspaces_removed: tuple[str, ...]
    checkouts_removed: tuple[str, ...]
    bot_states_changed: tuple[BotUsage, ...]
    ephemeral_bots_withdrawn: int
    expired_memory_grants: int
    artifacts_removed: int
    browser_profiles_removed: tuple[str, ...] = ()
    browser_artifacts_removed: int = 0
    assistant_checkpoints_removed: int = 0
    assistant_model_bodies_compacted: int = 0
    relay_histories_pruned: int = 0
    agent_checkpoint_threads_removed: int = 0
    coding_session_roots_removed: int = 0
    document_views_removed: int = 0
    desktop_runtime_dirs_removed: int = 0
    attended_browser_dirs_removed: int = 0
    expired_memory_candidates: int = 0


def _owned_dir(parent: Path, target: Path) -> bool:
    return (
        not parent.is_symlink() and not parent.is_junction() and parent.resolve() == parent
        and not target.is_symlink() and not target.is_junction() and target.resolve() == target and target.parent == parent
    )


def _assistant_operations(effects: EffectStore, thread: str) -> list[tuple[str, int, int]]:
    prefix = json.dumps([thread], ensure_ascii=False)[:-1] + ", "
    result = []
    for operation_id in effects.operation_ids(prefix):
        try:
            operation = json.loads(operation_id)
        except ValueError:
            continue
        if (isinstance(operation, list) and len(operation) in {3, 4} and operation[0] == thread
                and type(operation[1]) is int and operation[1] > 0 and operation[2] == "assistance"):
            lane = operation[3] if len(operation) == 4 else 0
            if type(lane) is int and 0 <= lane <= 4:
                result.append((operation_id, operation[1], lane))
    return result


def _collect_assistant_checkpoints(
    state_dir: Path, thread: str, effects: EffectStore, operations: list[tuple[str, int, int]],
    *, retain_receipts: bool = False,
) -> tuple[int, int]:
    checkpoints = assistant_checkpoint_root(state_dir, thread)
    base = checkpoints.parent
    if not base.is_dir() or not _owned_dir(state_dir, base):
        return 0, 0
    candidates: dict[str, list[tuple[Path, str]]] = {}
    if checkpoints.is_dir() and _owned_dir(base, checkpoints):
        for checkpoint in checkpoints.iterdir():
            prefix = f"{assistant_task_prefix(thread)}{checkpoint.name}/model/"
            candidates.setdefault(checkpoint.name, []).append((checkpoint, prefix))
    # Older snapshots used one flat directory per operation. Its key remains
    # recoverable from the task's trusted outer effect IDs.
    known_keys = set()
    for operation_id, _, _ in operations:
        key = assistant_operation_key(operation_id)
        known_keys.add(key)
        checkpoint = base / key
        if checkpoint.exists() or checkpoint.is_symlink():
            candidates.setdefault(key, []).append((checkpoint, f"fastbot-assistant/{key}/model/"))
    removed = 0
    compacted = 0
    for key, entries in candidates.items():
        if retain_receipts and key not in known_keys:
            continue
        if len(entries) != 1 or len(key) != 64 or any(char not in "0123456789abcdef" for char in key):
            continue
        checkpoint, prefix = entries[0]
        if checkpoint.is_dir() and _owned_dir(checkpoint.parent, checkpoint):
            if not retain_receipts:
                compacted += effects.compact_http_responses(prefix)
            shutil.rmtree(checkpoint)
            removed += 1
    if checkpoints.is_dir() and _owned_dir(base, checkpoints) and not any(checkpoints.iterdir()):
        checkpoints.rmdir()
    return removed, compacted


def _collect_inner_agent_threads(
    provider: RuntimeStoreProvider, task: RuntimeTaskReferences, operations: list[tuple[str, int, int]],
    *, include_forks: bool = True,
) -> int:
    legacy = not task.structured_agent_thread_ids
    threads = {assistant_graph_thread(task.thread_id, hop, lane, legacy=legacy) for _, hop, lane in operations}
    if include_forks:
        threads.update(fork_graph_thread(task.thread_id, hop, legacy=legacy) for hop in task.fork_hops)
    # These legacy IDs were delimiter-based. Never delete an ID that could
    # name another task's fork or an assistant lane of a task named "fork:…".
    threads = {thread for thread in threads if not re.fullmatch(r"fork:(?:.*:)?[1-9][0-9]*:[1-4]", thread)}
    checkpoints = provider.checkpoints
    has_agents = getattr(checkpoints, "has_agents", None)
    if not threads or (has_agents is not None and not has_agents()):
        return 0
    removed = 0
    with checkpoints.agents() as saver:
        for thread in sorted(threads):
            if saver.get_tuple({"configurable": {"thread_id": thread}}) is None:
                continue
            try:
                saver.delete_thread(thread)
            except NotImplementedError:
                break
            removed += 1
    return removed


def _settled_assistant_operations(
    effects: EffectStore, thread: str, extensions: RuntimeStoreExtensions,
) -> list[tuple[str, int, int]]:
    operations = []
    for operation in _assistant_operations(effects, thread):
        operation_id = operation[0]
        if effects.operation_status(operation_id) != "completed":
            continue
        key = assistant_operation_key(operation_id)
        current = f"{assistant_task_prefix(thread)}{key}/"
        legacy = f"fastbot-assistant/{key}/"
        if effects.operations_count(current, status="pending") or effects.operations_count(legacy, status="pending"):
            continue
        operations.append(operation)
    if not operations:
        return []
    accounting = extensions.model_accounting(operation[0] for operation in operations)
    if not accounting.unresolved_bills:
        return operations
    if accounting.bills_by_operation is None:
        return []
    return [operation for operation in operations if operation[0] in accounting.bills_by_operation and not any(
        bill.unresolved_reserved_cost is not None for bill in accounting.bills_by_operation[operation[0]]
    )]


def _collect_coding_sessions(state_dir: Path, thread: str, workspace: Path) -> int:
    runner = state_dir / "runner"
    if not runner.is_dir() or not _owned_dir(state_dir, runner):
        return 0
    coder = workspace / "coder"
    scopes = [review_session_root(runner, thread)]
    if _owned_dir(workspace, coder):
        scopes.extend(coder_session_root(runner, coder, protocol) for protocol in ("codex", "claude", "agy"))
    removed = 0
    for scope in scopes:
        if scope.is_dir() and _owned_dir(runner, scope):
            shutil.rmtree(scope)
            removed += 1
    return removed


def _has_pending_publication(queue: TaskQueue | None, thread: str) -> bool:
    if queue is None:
        return False
    lookup = getattr(queue, "has_pending_publication", None)
    if lookup is not None:
        return lookup(thread)
    return any(task.status not in _FINAL and isinstance(task.payload, dict)
               and task.payload.get("kind") == "git_publication" and task.payload.get("source_thread") == thread
               for task in queue.list_tasks())


def _queue_status(queue: TaskQueue | None, task_id: str) -> TaskStatus | None:
    if queue is None:
        return None
    lookup = getattr(queue, "task_status", None)
    try:
        if callable(lookup):
            return lookup(task_id)
        task = queue.get(task_id)
        return task.status if task.task_id == task_id else None
    except KeyError:
        return None


def _readonly_cancellation(queue: TaskQueue, task_id: str) -> TaskEvent | None:
    lookup = getattr(queue, "readonly_cancellation", None)
    events = getattr(queue, "events", None)
    try:
        if callable(lookup):
            return lookup(task_id)
        if not callable(events):
            return None
        owner = queue.get(task_id)
    except KeyError:
        return None
    if (owner.task_id != task_id or owner.status != "cancelled" or not isinstance(owner.payload, dict)
            or owner.payload.get("kind") != "assistance" or "browser_capture" in owner.payload):
        return None
    cursor = 0
    while page := events(cursor, task_id=task_id):
        for event in page:
            if (event.task_id == task_id and event.kind == "status_changed" and isinstance(event.body, dict)
                    and event.body.get("status") == "cancelled"):
                return event
        if page[-1].cursor <= cursor:
            return None
        cursor = page[-1].cursor
    return None


def _expired_readonly_cancellation(
    queue: TaskQueue, task_id: str, refs: RuntimeTaskReferences, cutoff: float,
) -> bool:
    if refs.checkpoint_at is None or refs.checkpoint_at > cutoff or refs.workspace is not None:
        return False
    event = _readonly_cancellation(queue, task_id)
    if (event is None or event.task_id != task_id or event.kind != "status_changed"
            or not isinstance(event.body, dict) or event.body.get("status") != "cancelled"):
        return False
    try:
        recorded_at = datetime.fromisoformat(event.recorded_at)
        return recorded_at.tzinfo is not None and recorded_at.timestamp() <= cutoff
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def _has_active_tasks(queue: TaskQueue | None) -> bool:
    if queue is None:
        return False
    lookup = getattr(queue, "has_active_tasks", None)
    if callable(lookup):
        return lookup()
    return any(task.status not in _FINAL for task in queue.list_tasks())


def _checkpoint_threads(engine: RelayEngine, checkpoints: CheckpointProvider) -> Iterator[str]:
    last_thread = getattr(checkpoints, "last_task_thread", None)
    if not callable(last_thread):
        yield from engine.runtime_checkpoint_threads()
        return
    horizon = last_thread()
    if horizon is None:
        return
    after = ""
    while page := engine.runtime_checkpoint_threads(after=after, limit=_CHECKPOINT_PAGE_SIZE):
        for thread in page:
            if thread > horizon:
                return
            yield thread
            if thread == horizon:
                return
        if len(page) < _CHECKPOINT_PAGE_SIZE:
            return
        after = page[-1]


def collect_runtime(
    state_dir: Path, *, retention_seconds: float = 30 * 86400, now: float | None = None,
    stores: RuntimeStoreProvider | None = None,
) -> CollectionResult:
    """Clean expired task-owned runtime state under each confirmed terminal task's lock."""
    if not math.isfinite(retention_seconds) or retention_seconds < 0:
        raise ValueError("Retention must be a finite nonnegative duration")
    now = time.time() if now is None else now
    cutoff = now - retention_seconds
    state_dir = state_dir.resolve()
    private_state_directory(state_dir)
    provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
    if provider.has_queue():
        from .pause_hygiene import sweep_paused_tasks

        sweep_paused_tasks(state_dir, stores=provider, now=now)
    registry = provider.registry() if provider.has_registry() else None
    artifacts = provider.artifacts() if provider.has_artifacts() else None
    if provider.has_memory():
        memory_store = provider.memory()
        expired = memory_store.collect_expired_grants(now=now)
        expired_candidates = memory_store.collect_expired_candidates(older_than=cutoff)
    else:
        expired = 0
        expired_candidates = 0
    queue = provider.queue() if provider.has_queue() else None

    def current_queue() -> TaskQueue | None:
        nonlocal queue
        if queue is None and provider.has_queue():
            queue = provider.queue()
        return queue

    removed = []
    checkouts = []
    withdrawn = 0
    collected = 0
    assistant_checkpoints = 0
    assistant_model_bodies = 0
    effects = None
    relay_histories = 0
    inner_agent_threads = 0
    coding_sessions = 0
    engine = RelayEngine(state_dir, stores=provider)
    if artifacts is not None:
        for thread, lock_id in artifacts.staged_intakes(older_than=cutoff):
            try:
                with task_lock(state_dir, lock_id):
                    committed = engine.runtime_task(thread) is not None
                    if not committed and thread == relay_thread(lock_id) and provider.has_queue():
                        try:
                            task = provider.queue().get(lock_id)
                        except KeyError:
                            pass
                        else:
                            # Attended handoff stages its receipt after the queue row exists.
                            committed = (
                                not task.payload.get("attended") or "browser_capture" in task.payload
                                or (isinstance(task.approval, dict) and task.approval.get("kind") in {
                                    "browser_attended_selection", "browser_attended_chat_reply",
                                })
                            )
                    collected += artifacts.resolve_intake(thread, lock_id, keep=committed, older_than=cutoff)
            except Timeout:
                continue
    reserved = set()
    extensions = RuntimeStoreExtensions(state_dir, provider)
    skills = extensions.skills() if extensions.has_skills() else None
    release_bindings = getattr(skills, "release_task_bindings", None)
    if extensions.has_optimization():
        reserved.update(extensions.optimization().protected_roles())
    if registry is not None and _has_active_tasks(current_queue()):
        reserved.update(("coder", "reviewer"))
    for thread in _checkpoint_threads(engine, provider.checkpoints):
        task_id = thread.removeprefix("queue:") if thread.startswith("queue:") else None
        status = _queue_status(current_queue(), task_id) if task_id is not None else None
        refs = engine.runtime_task(thread)
        if refs is None:
            continue
        cancelled_readonly = status == "cancelled" and refs.task_kind == "assistance"
        if (refs.resumable and not cancelled_readonly) or (status is not None and status not in _FINAL):
            reserved.update(refs.roles)
            continue
        if task_id is not None and status is None:
            continue
        try:
            with task_lock(state_dir, thread):
                live_queue = current_queue()
                status = _queue_status(live_queue, task_id) if task_id is not None else None
                if task_id is not None and status not in _FINAL:
                    reserved.update(refs.roles)
                    continue
                if _has_pending_publication(live_queue, thread):
                    reserved.update(refs.roles)
                    continue
                latest = engine.runtime_task(thread)
                if latest is None:
                    reserved.update(refs.roles)
                    continue
                if latest.resumable:
                    if (status != "cancelled" or latest.task_kind != "assistance" or task_id is None
                            or live_queue is None or not _expired_readonly_cancellation(live_queue, task_id, latest, cutoff)):
                        reserved.update(latest.roles)
                        continue
                    # The queue closed the task between relay steps. Keep the outer checkpoint,
                    # pinned skill bindings and receipts for inspecting any unresolved operation.
                    if registry is not None:
                        withdrawn += registry.purge_scoped_bots(thread)
                    if effects is None:
                        effects = provider.effects()
                    operations = _settled_assistant_operations(effects, thread, extensions)
                    checkpoint_count, _ = _collect_assistant_checkpoints(
                        state_dir, thread, effects, operations, retain_receipts=True,
                    )
                    assistant_checkpoints += checkpoint_count
                    inner_agent_threads += _collect_inner_agent_threads(provider, latest, operations, include_forks=False)
                    continue
                target = latest.workspace
                if target is not None and (not target.name.startswith("relay-") or not _owned_dir(state_dir / "workspaces", target)):
                    continue
                report_id = task_id if task_id is not None else thread
                terminal_expired = latest.checkpoint_at is not None and latest.checkpoint_at <= cutoff
                if terminal_expired and target is not None:
                    coding_sessions += _collect_coding_sessions(state_dir, thread, target)
                if terminal_expired and target is not None and target.is_dir() and target.stat().st_mtime <= cutoff:
                    if latest.outcome == "succeeded":
                        # The candidate objects are still needed for a future explicit publication.
                        coder = target / "coder"
                        if coder.is_dir() and _owned_dir(target, coder):
                            shutil.rmtree(coder)
                            checkouts.append(report_id)
                        for scratch in target.iterdir():
                            if (scratch.name.startswith(("candidate-", "handoff-")) and scratch.is_dir()
                                    and _owned_dir(target, scratch)):
                                shutil.rmtree(scratch)
                    else:
                        shutil.rmtree(target)
                        removed.append(report_id)
                if registry is not None:
                    withdrawn += registry.purge_scoped_bots(thread)
                if callable(release_bindings):
                    release_bindings(thread)
                if artifacts is not None:
                    collected += len(artifacts.collect_unreferenced(thread, latest.artifact_ids, older_than=cutoff))
                if terminal_expired:
                    if effects is None:
                        effects = provider.effects()
                    operations = _assistant_operations(effects, thread)
                    checkpoint_count, body_count = _collect_assistant_checkpoints(state_dir, thread, effects, operations)
                    assistant_checkpoints += checkpoint_count
                    assistant_model_bodies += body_count
                    inner_agent_threads += _collect_inner_agent_threads(provider, latest, operations)
                    relay_histories += engine.prune_terminal_history(latest)
        except Timeout:
            reserved.update(refs.roles)
    cooled = []
    if registry is not None:
        if not {"coder", "reviewer"} <= reserved and _has_active_tasks(current_queue()):
            reserved.update(("coder", "reviewer"))
        active_queue = current_queue()
        if active_queue is not None:
            lookup = getattr(active_queue, "active_readonly_recipients", None)
            if callable(lookup):
                reserved.update(lookup())
            else:
                reserved.update(task.payload["bot_id"] for task in active_queue.list_tasks()
                                if task.status not in _FINAL and task.payload.get("kind") == "assistance"
                                and isinstance(task.payload.get("bot_id"), str))
        cooled = registry.cool_unreserved(now=now, reserved_bot_ids=reserved)

    def browser_owner_terminal(task_id: str) -> bool:
        return _queue_status(current_queue(), task_id) in _FINAL

    browser_profiles, browser_artifacts = collect_browser_runtime(
        state_dir, older_than=cutoff, queue_terminal=browser_owner_terminal,
    )
    return CollectionResult(
        tuple(removed), tuple(checkouts), tuple(cooled), withdrawn, expired, collected,
        browser_profiles, browser_artifacts, assistant_checkpoints, assistant_model_bodies,
        relay_histories, inner_agent_threads, coding_sessions, collect_document_views(state_dir, now=now),
        collect_desktop_runtime(now=now), collect_attended_runtime(state_dir, now=now), expired_candidates,
    )
