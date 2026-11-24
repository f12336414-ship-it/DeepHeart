from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from deepheart.bots.lifecycle.optimization import OptimizationStore
from deepheart.bots.lifecycle.performance import PerformanceStore
from deepheart.bots.registry import BotRegistry
from deepheart.bots.skills.skill_catalog import SkillCatalog
from deepheart.memory.memory import MemoryStore
from deepheart.runtime.models.model_router import BudgetStore, ModelAccounting, ModelRouter
from deepheart.runtime.storage.checkpoints import (
    CheckpointProvider,
    RuntimeStoreProvider,
    SQLiteCheckpointProvider,
    resolve_model_accounting,
)
from deepheart.runtime.storage.store import ArtifactStore, EffectStore
from deepheart.scheduling.scheduler import TaskQueue

__all__ = [
    "CheckpointProvider",
    "RuntimeStoreExtensions",
    "RuntimeStoreProvider",
    "SQLiteCheckpointProvider",
    "SQLiteRuntimeStores",
]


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
        return ModelAccounting(*self.model_charges(operations))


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
        return ModelRouter.from_environment(self._root / "models.sqlite")

    def model_charges(self, operations: Iterable[str]) -> tuple[int | None, str | None, int]:
        return BudgetStore.read_charges(self._root / "models.sqlite", operations)

    def model_accounting(self, operations: Iterable[str]) -> ModelAccounting:
        if getattr(self.model_charges, "__func__", None) is not SQLiteRuntimeStores.model_charges:
            return ModelAccounting(*self.model_charges(operations))
        return resolve_model_accounting(self._root, None, operations)

    def performance(self) -> PerformanceStore:
        return PerformanceStore(self._root / "reflection.sqlite")

    def skills(self) -> SkillCatalog:
        return SkillCatalog.from_environment(self._root)

    def has_skills(self) -> bool:
        return (self._root / "skills.sqlite").is_file()

    def optimization(self, *, stores: RuntimeStoreProvider | None = None) -> OptimizationStore:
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
