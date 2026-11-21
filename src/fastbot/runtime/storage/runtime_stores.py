from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, closing
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite import SqliteSaver

from fastbot.memory.memory import MemoryStore
from fastbot.bots.registry import BotRegistry
from fastbot.scheduling.scheduler import TaskQueue
from .store import ArtifactStore, EffectStore

if TYPE_CHECKING:
    from fastbot.runtime.models.model_router import ModelAccounting, ModelRouter
    from fastbot.bots.lifecycle.optimization import OptimizationStore
    from fastbot.bots.lifecycle.performance import PerformanceStore
    from fastbot.bots.skills.skill_catalog import SkillCatalog


class CheckpointProvider(Protocol):
    def relay(self) -> AbstractContextManager[BaseCheckpointSaver]: ...
    def agents(self) -> AbstractContextManager[BaseCheckpointSaver]: ...
    def has_relay(self) -> bool: ...
    def task_threads(self, *, after: str = "", limit: int | None = None) -> tuple[str, ...]: ...


class RuntimeStoreProvider(Protocol):
    checkpoints: CheckpointProvider

    def registry(self, *, tool_permissions: Mapping[str, Iterable[str]] | None = None) -> BotRegistry: ...
    def artifacts(self) -> ArtifactStore: ...
    def effects(self) -> EffectStore: ...
    def memory(self) -> MemoryStore: ...
    def queue(self) -> TaskQueue: ...
    def has_registry(self) -> bool: ...
    def has_artifacts(self) -> bool: ...
    def has_memory(self) -> bool: ...
    def has_queue(self) -> bool: ...


class RuntimeStoreExtensions:
    """Bind optional factories while accepting providers with the original interface."""

    model_router: Callable[[], ModelRouter | None]
    model_charges: Callable[[Iterable[str]], tuple[int | None, str | None, int]]
    model_accounting: Callable[[Iterable[str]], ModelAccounting]
    performance: Callable[[], PerformanceStore]
    skills: Callable[[], SkillCatalog]
    has_skills: Callable[[], bool]
    has_optimization: Callable[[], bool]
    optimization: Callable[[], OptimizationStore]

    def __init__(self, state_dir: Path, stores: RuntimeStoreProvider) -> None:
        default = SQLiteRuntimeStores(state_dir)
        self.model_router = getattr(stores, "model_router", default.model_router)
        self.model_charges = getattr(stores, "model_charges", default.model_charges)
        accounting = getattr(stores, "model_accounting", None)
        if accounting is not None:
            self.model_accounting = accounting
        elif hasattr(stores, "model_charges"):
            self.model_accounting = self._legacy_accounting
        else:
            self.model_accounting = default.model_accounting
        self.performance = getattr(stores, "performance", default.performance)
        self.skills = getattr(stores, "skills", default.skills)
        self.has_skills = getattr(stores, "has_skills", lambda: hasattr(stores, "skills") or default.has_skills())
        self.has_optimization = getattr(stores, "has_optimization", default.has_optimization)
        self.optimization = getattr(stores, "optimization", lambda: default.optimization(stores=stores))

    def _legacy_accounting(self, operations: Iterable[str]) -> ModelAccounting:
        from fastbot.runtime.models.model_router import ModelAccounting

        return ModelAccounting(*self.model_charges(operations))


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


class SQLiteRuntimeStores:
    """Default controller stores. Keep the original storage filenames for existing runtime state."""

    def __init__(self, state_dir: Path, *, checkpoints: CheckpointProvider | None = None) -> None:
        root = state_dir.resolve()
        self._root = root
        self.checkpoints = checkpoints if checkpoints is not None else SQLiteCheckpointProvider(root)
        self._relay = root / "relay.sqlite"
        self._memory = root / "memory.sqlite"
        self._queue = root / "queue.sqlite"

    def registry(self, *, tool_permissions: Mapping[str, Iterable[str]] | None = None) -> BotRegistry:
        return BotRegistry(self._relay, tool_permissions=tool_permissions)

    def artifacts(self) -> ArtifactStore:
        return ArtifactStore(self._relay)

    def effects(self) -> EffectStore:
        return EffectStore(self._relay)

    def memory(self) -> MemoryStore:
        return MemoryStore(self._memory)

    def queue(self) -> TaskQueue:
        return TaskQueue(self._queue)

    def model_router(self) -> ModelRouter | None:
        from fastbot.runtime.models.model_router import ModelRouter

        return ModelRouter.from_environment(self._root / "models.sqlite")

    def model_charges(self, operations: Iterable[str]) -> tuple[int | None, str | None, int]:
        from fastbot.runtime.models.model_router import BudgetStore

        return BudgetStore.read_charges(self._root / "models.sqlite", operations)

    def model_accounting(self, operations: Iterable[str]) -> ModelAccounting:
        from fastbot.runtime.models.model_router import BudgetStore, ModelAccounting

        if getattr(self.model_charges, "__func__", None) is not SQLiteRuntimeStores.model_charges:
            return ModelAccounting(*self.model_charges(operations))
        return BudgetStore.read_accounting(self._root / "models.sqlite", operations)

    def performance(self) -> PerformanceStore:
        from fastbot.bots.lifecycle.performance import PerformanceStore

        return PerformanceStore(self._root / "reflection.sqlite")

    def skills(self) -> SkillCatalog:
        from fastbot.bots.skills.skill_catalog import SkillCatalog

        return SkillCatalog.from_environment(self._root)

    def has_skills(self) -> bool:
        return (self._root / "skills.sqlite").is_file()

    def optimization(self, *, stores: RuntimeStoreProvider | None = None) -> OptimizationStore:
        from fastbot.bots.lifecycle.optimization import OptimizationStore

        return OptimizationStore(self._root, stores=self if stores is None else stores)

    def has_optimization(self) -> bool:
        return (self._root / "optimization.sqlite").is_file()

    def has_registry(self) -> bool:
        return self._relay.is_file()

    def has_artifacts(self) -> bool:
        return self._relay.is_file()

    def has_memory(self) -> bool:
        return self._memory.is_file()

    def has_queue(self) -> bool:
        return self._queue.is_file()
