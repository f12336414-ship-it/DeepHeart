"""Finalize relay reflection receipts and trigger bounded optimization stages."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from deepheart.bots.lifecycle.performance import (
    PerformanceSample,
    _reflection_key,
    enqueue_reflection,
    record_relay_result,
)
from deepheart.bots.registry import RegistryConflict
from deepheart.bots.skills.skill_catalog import reusable_skill_id
from deepheart.runtime.storage.checkpoints import RuntimeStoreProvider
from deepheart.runtime.storage.store import IndeterminateEffect
from deepheart.scheduling.scheduler import queued_task
from .engine import RelayEngine
from .runtime_stores import RuntimeStoreExtensions, SQLiteRuntimeStores


def observe_relay_result(
    state_dir: Path,
    report: Mapping[str, Any],
    *,
    stores: RuntimeStoreProvider | None = None,
    strict: bool = False,
    check: Callable[[], None] | None = None,
) -> list[PerformanceSample]:
    """Process final receipts independently of acknowledged task delivery."""
    try:
        provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
        samples = record_relay_result(state_dir, report, stores=provider)
        if not samples:
            return samples
        optimization = RuntimeStoreExtensions(state_dir, provider).optimization()
        registry = provider.registry()
        observe_and_stage = getattr(optimization, "observe_and_stage", None)
        first_indeterminate: IndeterminateEffect | None = None
        for sample in samples:
            if reusable_skill_id(sample.role):
                continue
            if check is not None:
                check()
            try:
                if not (callable(observe_and_stage) and observe_and_stage(registry, sample)):
                    # Older injected stores own the separate observation and proposal steps.
                    optimization.observe(sample)
                    current_trial = optimization.trial(sample.role, sample.space_id)
                    trigger = current_trial is None or (
                        current_trial["phase"] == "promoted" and current_trial["candidate_version"] == sample.version
                    )
                    if (not sample.succeeded_for_role or sample.reworks) and trigger:
                        try:
                            if registry.get(sample.role).lifecycle == "persistent":
                                optimization.stage(registry, sample.role, sample.space_id, signal=sample)
                        except (KeyError, RegistryConflict):
                            continue
                if optimization.trial(sample.role, sample.space_id) is not None:
                    optimization.evaluate_authorized(registry, sample.role, sample.space_id)
            except IndeterminateEffect as exc:
                if first_indeterminate is None:
                    first_indeterminate = exc
        if first_indeterminate is not None:
            if strict:
                raise first_indeterminate
            logging.getLogger(__name__).error(
                "Could not harvest finalized relay receipts. Replay with the reflection command."
            )
        return samples
    except Exception:
        if strict:
            raise
        logging.getLogger(__name__).error("Could not harvest finalized relay receipts. Replay with the reflection command.")
        return []


def recover_reflection_submissions(state_dir: Path, *, stores: RuntimeStoreProvider | None = None) -> None:
    """Close the crash gap after delivery by inspecting a bounded native checkpoint page."""
    provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
    if not provider.checkpoints.has_relay():
        return
    try:
        with FileLock(state_dir / "reflection-sweep.lock", timeout=0):
            store = RuntimeStoreExtensions(state_dir, provider).performance()
            engine = RelayEngine(state_dir, stores=provider)
            queue = provider.queue()
            threads = engine.runtime_checkpoint_threads(after=store.sweep_cursor(), limit=24)

            for thread in threads:
                if not queue.known_submission(_reflection_key(thread)):
                    owner = queued_task(state_dir, thread.removeprefix("queue:"), stores=provider) if thread.startswith("queue:") else None
                    if not thread.startswith("queue:") or (owner is not None and owner.status in {"completed", "failed"}):
                        snapshot = engine.runtime_task(thread)
                        if snapshot is not None and not snapshot.resumable:
                            enqueue_reflection(state_dir, engine.status(thread), stores=provider, strict=True)
                store.advance_sweep(thread)
            if len(threads) < 24:
                store.advance_sweep("")
    except Timeout:
        return
    except Exception:
        logging.getLogger(__name__).error("Could not reconcile reflection submissions. A later sweep will retry.")
