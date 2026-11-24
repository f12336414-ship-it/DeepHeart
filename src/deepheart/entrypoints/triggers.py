"""Feed externally scheduled and event-driven jobs into the durable task queue."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from deepheart.runtime.errors import RelayError, TaskNotFound
from deepheart.runtime.models.model_router import CODING_MODEL_ROLES, model_selection
from deepheart.runtime.state import task_lock
from deepheart.scheduling.scheduled_watch import ScheduleObservation
from deepheart.scheduling.scheduler import TaskSubmission, TriggerReceipt, queue_for
from deepheart.workflows.engine import RelayEngine, validate_submission_models
from deepheart.workflows.runtime_stores import RuntimeStoreProvider, SQLiteRuntimeStores
from deepheart.workflows.worker import coding_payload

OverlapPolicy = Literal["skip", "replace", "queue_one"]


class TriggerSource(Protocol):
    """A trusted adapter provides one stable event identity on each invocation."""

    def dedup_key(self) -> str: ...


@dataclass(frozen=True, slots=True)
class ExternalEvent:
    event_id: str

    def dedup_key(self) -> str:
        return self.event_id


@dataclass(frozen=True, slots=True)
class IntervalEvent:
    """Use a wall-clock time slot when called by an existing scheduler such as systemd."""

    seconds: int
    clock: Callable[[], float] = time.time

    def dedup_key(self) -> str:
        if type(self.seconds) is not int or self.seconds < 1:
            raise ValueError("Trigger interval must be a positive number of whole seconds")
        return f"interval-{self.seconds}-{int(self.clock()) // self.seconds}"


def submit_triggered_coding(
    state_dir: Path,
    source_id: str,
    source: TriggerSource,
    overlap: OverlapPolicy,
    *,
    repo: Path,
    request: str,
    test_command: Sequence[str],
    priority: int = 3,
    max_hops: int = 6,
    follow_up: str | None = None,
    alert_after: int | None = None,
    model_overrides: Mapping[str, str] | None = None,
    stores: RuntimeStoreProvider | None = None,
) -> TriggerReceipt:
    event_id = source.dedup_key()
    if not source_id.strip() or not event_id.strip():
        raise ValueError("A trigger source ID and a deduplication key are required")
    identity = json.dumps([source_id, event_id], ensure_ascii=False).encode("utf-8")
    task_id = "trigger-" + hashlib.sha256(identity).hexdigest()[:40]
    selection = model_selection(model_overrides, CODING_MODEL_ROLES)
    submitted = {
        "repo": str(repo.absolute()), "request": request, "test_command": list(test_command),
        "max_hops": max_hops, "follow_up": follow_up, "priority": priority, "overlap": overlap,
        **selection,
    }
    provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
    with task_lock(state_dir, task_id):
        queue = queue_for(state_dir, stores=provider)
        existing = queue.trigger_receipt(source_id, event_id, submitted)
        if existing is not None:
            return existing
        try:
            RelayEngine(state_dir, stores=provider).status(task_id)
        except TaskNotFound:
            validate_submission_models(state_dir, selection, stores=provider)
            payload = coding_payload(state_dir, repo, request, test_command, max_hops=max_hops, follow_up=follow_up)
            payload.update(selection)
            return queue.submit_trigger(
                source_id, event_id, TaskSubmission(task_id, payload, "code", priority, payload["repo"]),
                overlap=overlap, original_request=submitted,
                alert_after=alert_after,
            )
        raise RelayError(f"Task {task_id!r} already exists as a direct relay")


def record_idle_trigger(
    state_dir: Path, source_id: str, source: TriggerSource, *, alert_after: int | None = None,
    stores: RuntimeStoreProvider | None = None,
) -> ScheduleObservation:
    """Record an actual empty poll from a trusted event adapter."""
    return queue_for(state_dir, stores=stores).record_trigger_idle(source_id, source.dedup_key(), alert_after=alert_after)
