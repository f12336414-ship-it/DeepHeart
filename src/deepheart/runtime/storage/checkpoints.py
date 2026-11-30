"""Low-level storage protocols, checkpoint readers, and model ledger resolvers."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite import SqliteSaver

from deepheart.runtime.models.model_router import BudgetStore, ModelAccounting, ModelRouter
from .store import ArtifactStore, EffectStore


class CheckpointProvider(Protocol):
    def relay(self) -> AbstractContextManager[BaseCheckpointSaver]: ...
    def agents(self) -> AbstractContextManager[BaseCheckpointSaver]: ...
    def has_relay(self) -> bool: ...
    def task_threads(self, *, after: str = "", limit: int | None = None) -> tuple[str, ...]: ...


class RuntimeStoreProvider(Protocol):
    checkpoints: CheckpointProvider

    def registry(self, *, tool_permissions: Mapping[str, Iterable[str]] | None = None) -> Any: ...
    def artifacts(self) -> ArtifactStore: ...
    def effects(self) -> EffectStore: ...
    def memory(self) -> Any: ...
    def queue(self) -> Any: ...
    def has_registry(self) -> bool: ...
    def has_artifacts(self) -> bool: ...
    def has_memory(self) -> bool: ...
    def has_queue(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class RuntimeTaskReferences:
    thread_id: str
    workspace: Path | None
    outcome: str | None
    resumable: bool
    roles: frozenset[str]
    artifact_ids: frozenset[str]
    checkpoint_at: float | None = None
    checkpoint_id: str | None = None
    fork_hops: tuple[int, ...] = ()
    structured_agent_thread_ids: bool = False
    task_kind: str | None = None


class SQLiteCheckpointProvider:
    """Use LangGraph's saver with SQLite support for terminal relay retention."""

    def __init__(self, directory: Path) -> None:
        self._relay = directory / "checkpoints.sqlite"
        self._agents = directory / "agent-checkpoints.sqlite"

    def relay(self) -> AbstractContextManager[BaseCheckpointSaver]:
        return SqliteSaver.from_conn_string(str(self._relay))

    def agents(self) -> AbstractContextManager[BaseCheckpointSaver]:
        return SqliteSaver.from_conn_string(str(self._agents))

    def has_relay(self) -> bool:
        return self._relay.is_file()

    def has_agents(self) -> bool:
        return self._agents.is_file()

    def task_threads(self, *, after: str = "", limit: int | None = None) -> tuple[str, ...]:
        return self._read_task_threads(
            "SELECT DISTINCT thread_id FROM checkpoints WHERE checkpoint_ns = '' AND thread_id > ? ORDER BY thread_id LIMIT ?",
            (after, -1 if limit is None else limit),
        )

    def last_task_thread(self) -> str | None:
        """Bound a sweep to the greatest existing top-level thread ID."""
        threads = self._read_task_threads(
            "SELECT thread_id FROM checkpoints WHERE checkpoint_ns = '' AND thread_id > '' ORDER BY thread_id DESC LIMIT 1",
            (),
        )
        return threads[0] if threads else None

    def existing_threads(self, threads: tuple[str, ...]) -> set[str]:
        found = set()
        for start in range(0, len(threads), 500):
            group = threads[start:start + 500]
            placeholders = ",".join("?" for _ in group)
            found.update(self._read_task_threads(f"""SELECT DISTINCT thread_id FROM checkpoints
                WHERE checkpoint_ns='' AND thread_id IN ({placeholders})""", group))
        return found

    def _read_task_threads(self, query: str, values: tuple[str | int, ...]) -> tuple[str, ...]:
        if not self.has_relay():
            return ()
        with closing(sqlite3.connect(self._relay.as_uri() + "?mode=ro", uri=True)) as database:
            table = database.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'checkpoints'").fetchone()
            if table is None:
                return ()
            return tuple(row[0] for row in database.execute(query, values))

    def retain_terminal_relay_checkpoint(self, thread_id: str, checkpoint_id: str) -> bool:
        """Keep an unchanged, task-locked relay head when SqliteSaver cannot prune natively."""
        with closing(sqlite3.connect(self._relay.as_uri() + "?mode=rw", uri=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            latest = conn.execute(
                "SELECT checkpoint_id FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = '' "
                "ORDER BY checkpoint_id DESC LIMIT 1", (thread_id,),
            ).fetchone()
            if latest != (checkpoint_id,):
                return False
            # The outer relay uses full-value channels. Its final row carries the complete trace.
            history = conn.execute(
                "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = '' AND checkpoint_id <> ?",
                (thread_id, checkpoint_id),
            ).rowcount
            writes = conn.execute(
                "DELETE FROM writes WHERE thread_id = ? AND checkpoint_ns = '' AND checkpoint_id <> ?",
                (thread_id, checkpoint_id),
            ).rowcount
            if history:
                conn.execute(
                    "UPDATE checkpoints SET parent_checkpoint_id = NULL "
                    "WHERE thread_id = ? AND checkpoint_ns = '' AND checkpoint_id = ?",
                    (thread_id, checkpoint_id),
                )
            return bool(history or writes)


def read_relay_checkpoint_values(checkpoints: CheckpointProvider, thread_id: str) -> dict[str, Any] | None:
    """Read the latest committed channel_values for one top-level relay thread."""
    if not checkpoints.has_relay():
        return None
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    with checkpoints.relay() as saver:
        head = saver.get_tuple(config)
    if head is None:
        return None
    values = head.checkpoint.get("channel_values")
    return dict(values) if isinstance(values, Mapping) else None


def extract_relay_artifact_ids(state: Mapping[str, Any]) -> set[str]:
    artifacts = set((state.get("baton") or {}).get("artifact_ids", ()))
    artifacts.update(aid for hop in state.get("trace", ()) for aid in hop.get("artifact_ids", ()))
    candidate = state.get("candidate") or {}
    artifacts.update(candidate[key] for key in ("patch_id", "test_report_id") if candidate.get(key))
    return artifacts


def resolve_model_router(state_dir: Path, stores: RuntimeStoreProvider | None = None) -> ModelRouter | None:
    if stores is not None:
        custom = getattr(stores, "model_router", None)
        if callable(custom):
            return custom()
    return ModelRouter.from_environment(state_dir.resolve() / "models.sqlite")


def resolve_model_accounting(
    state_dir: Path, stores: RuntimeStoreProvider | None, operations: Iterable[str],
) -> ModelAccounting:
    if stores is not None:
        accounting = getattr(stores, "model_accounting", None)
        if callable(accounting):
            return accounting(operations)
        charges = getattr(stores, "model_charges", None)
        if callable(charges):
            return ModelAccounting(*charges(operations))
    return BudgetStore.read_accounting(state_dir.resolve() / "models.sqlite", operations)
