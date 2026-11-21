from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TypedDict

from filelock import FileLock, Timeout

from fastbot.memory.memory import MemoryPrincipal
from fastbot.runtime.models.model_router import ModelAccounting
from fastbot.runtime.storage.runtime_stores import RuntimeStoreExtensions, RuntimeStoreProvider, SQLiteRuntimeStores
from fastbot.bots.skills.skill_catalog import reusable_skill_id
from fastbot.runtime.storage.store import IndeterminateEffect, _json, _SQLite


_SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_performance (
    task_id TEXT NOT NULL,
    role TEXT NOT NULL,
    version INTEGER NOT NULL,
    space_id TEXT NOT NULL,
    sample TEXT NOT NULL,
    eligible_for_optimization INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, role, version)
);
CREATE INDEX IF NOT EXISTS performance_for_version ON relay_performance (role, space_id, version);
CREATE TABLE IF NOT EXISTS reflection_sweep (id INTEGER PRIMARY KEY CHECK(id = 1), cursor TEXT NOT NULL);
"""
_FINAL = {"succeeded", "partial", "failed"}
_NEGATIVE = {"rejected", "tests_failed", "failure", "resource_limit", "failed"}
_REVIEWER_NEGATIVE = {"failure", "resource_limit", "failed"}
_SUCCESSFUL_HOPS = {"candidate", "approved", "finish", "handoff", "forked", "succeeded"}


class ModelPerformance(TypedDict):
    model_id: str | None
    settled_calls: int
    unresolved_bills: int
    settled_cost: int | None
    unresolved_reserved_cost: int
    successful_hops: int
    failed_hops: int


@dataclass(frozen=True, slots=True)
class PerformanceSample:
    task_id: str
    space_id: str
    role: str
    version: int
    task_succeeded: bool
    hops: int
    reworks: int
    test_returncode: int | None
    review_approved: bool
    settled_cost: int | None
    currency: str | None
    unresolved_bills: int
    failed_hops: int | None = None
    unattributed_hops: int = 0
    role_succeeded: bool | None = None
    settled_usage: dict[str, int] | None = None
    incomplete_usage_operations: int | None = None
    user_corrections: int | None = None
    model_breakdown: list[ModelPerformance] | None = None
    unattributed_model_hops: int | None = None
    settled_cost_complete: bool | None = None

    @property
    def succeeded_for_role(self) -> bool:
        return self.task_succeeded if self.role_succeeded is None else self.role_succeeded


class PerformanceStore:
    def __init__(self, path: Path) -> None:
        self._db = _SQLite(path, _SCHEMA)
        with self._db.write() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(relay_performance)")}
            if "eligible_for_optimization" not in columns:
                # Older rows do not distinguish harvested receipts from already observed receipts.
                conn.execute("ALTER TABLE relay_performance ADD COLUMN eligible_for_optimization INTEGER NOT NULL DEFAULT 0")

    def record(self, sample: PerformanceSample) -> PerformanceSample:
        with self._db.write() as conn:
            conn.execute(
                """
                INSERT INTO relay_performance (task_id, role, version, space_id, sample, eligible_for_optimization)
                VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(task_id, role, version) DO NOTHING
                """,
                (sample.task_id, sample.role, sample.version, sample.space_id, _json(asdict(sample))),
            )
            recorded = self._recorded(conn, sample)
            if recorded is None:
                raise RuntimeError("The performance receipt was not recorded")
            return PerformanceSample(**recorded)

    @staticmethod
    def _recorded(conn, sample: PerformanceSample) -> dict | None:
        row = conn.execute("SELECT sample FROM relay_performance WHERE task_id = ? AND role = ? AND version = ?",
                           (sample.task_id, sample.role, sample.version)).fetchone()
        if row is None:
            return None
        recorded = json.loads(row["sample"])
        if recorded["space_id"] != sample.space_id:
            raise ValueError("An existing performance receipt belongs to a different project")
        return recorded

    def enrich_legacy_models(self, sample: PerformanceSample) -> PerformanceSample | None:
        """Add verified detail without changing a prior metric or its observation status."""
        with self._db.write() as conn:
            recorded = self._recorded(conn, sample)
            if recorded is None:
                return None
            observed = asdict(sample)
            if "model_breakdown" not in recorded and _json({key: observed[key] for key in recorded}) == _json(recorded):
                recorded.update(model_breakdown=sample.model_breakdown,
                                unattributed_model_hops=sample.unattributed_model_hops)
                conn.execute(
                    "UPDATE relay_performance SET sample = ? WHERE task_id = ? AND role = ? AND version = ?",
                    (_json(recorded), sample.task_id, sample.role, sample.version),
                )
            return PerformanceSample(**recorded)

    def optimization_eligibility(self, sample: PerformanceSample) -> bool | None:
        """Return whether the receipt was recorded with optimization tracking, if it exists."""
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT eligible_for_optimization FROM relay_performance "
                "WHERE task_id = ? AND role = ? AND version = ? AND space_id = ?",
                (sample.task_id, sample.role, sample.version, sample.space_id),
            ).fetchone()
        return bool(row[0]) if row is not None else None

    def samples(self, role: str, space_id: str, version: int) -> list[PerformanceSample]:
        with self._db.connect() as conn:
            return [PerformanceSample(**json.loads(row["sample"])) for row in conn.execute(
                "SELECT sample FROM relay_performance WHERE role = ? AND space_id = ? AND version = ? ORDER BY rowid",
                (role, space_id, version),
            )]

    def contains_tasks(self, role: str, space_id: str, task_ids: set[str]) -> bool:
        with self._db.connect() as conn:
            return all(conn.execute(
                "SELECT 1 FROM relay_performance WHERE task_id = ? AND role = ? AND space_id = ?",
                (task_id, role, space_id),
            ).fetchone() is not None for task_id in task_ids)


    def sweep_cursor(self) -> str:
        with self._db.connect() as conn:
            row = conn.execute("SELECT cursor FROM reflection_sweep WHERE id = 1").fetchone()
        return row["cursor"] if row is not None else ""

    def advance_sweep(self, thread: str) -> None:
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO reflection_sweep VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET cursor = excluded.cursor",
                (thread,),
            )


def record_relay_result(
    state_dir: Path, report: Mapping[str, Any], *, stores: RuntimeStoreProvider | None = None,
) -> list[PerformanceSample]:
    """Harvest only controller fields from a finalized relay, without retaining its conversation."""
    space, task = report.get("space_id"), report.get("task_id")
    if report.get("status") not in _FINAL or not isinstance(space, str) or not isinstance(task, str):
        return []
    groups: dict[tuple[str, int], list[tuple[str, str | None, int | None]]] = {}
    unattributed: dict[tuple[str, int], int] = {}
    previous = 0
    previous_steer: int | None = 0
    for hop in report.get("trace", []):
        role, version = hop.get("role"), hop.get("bot_version")
        number = hop.get("number")
        if not isinstance(role, str) or type(version) is not int or type(number) is not int or number <= previous:
            continue
        key = (role, version)
        steer = hop.get("steer_version")
        corrections = None
        if type(steer) is int and steer >= (previous_steer if previous_steer is not None else 0):
            if previous_steer is not None:
                corrections = steer - previous_steer
            elif steer == 0:
                corrections = 0
            previous_steer = steer
        else:
            previous_steer = None
        if hop.get("outcome") == "parallel":
            executions = hop.get("fork_executions")
            if executions:
                for index, execution in enumerate(executions):
                    lane_role, lane_version = execution.get("role"), execution.get("bot_version")
                    if not isinstance(lane_role, str) or type(lane_version) is not int:
                        unattributed[key] = unattributed.get(key, 0) + 1
                        continue
                    operation_id = execution.get("operation_id")
                    expected = [task, previous + 1, "assistance"]
                    if index:
                        expected.append(index)
                    if operation_id != json.dumps(expected, ensure_ascii=False):
                        operation_id = None
                    lane_corrections = corrections if index == 0 else (0 if previous_steer is not None else None)
                    groups.setdefault((lane_role, lane_version), []).append((execution["status"], operation_id, lane_corrections))
            else:
                # An old aggregate trace preserves the parent, but has no trusted lane versions.
                operation_id = json.dumps([task, previous + 1, "assistance"], ensure_ascii=False)
                groups.setdefault(key, []).append(("forked", operation_id, corrections))
                unattributed[key] = unattributed.get(key, 0) + number - previous - 1
        else:
            step = {"coder": "code", "reviewer": "review"}.get(role, "assistance")
            outcome = hop["outcome"]
            operation_id = None if outcome == "steered" else json.dumps([task, number, step], ensure_ascii=False)
            groups.setdefault(key, []).append((outcome, operation_id, corrections))
        previous = number
    if not groups:
        return []
    provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
    extensions = RuntimeStoreExtensions(state_dir, provider)
    store = extensions.performance()
    memory = provider.memory()
    output = []
    for (role, version), hops in groups.items():
        outcomes = [outcome for outcome, _, _ in hops]
        operations = [operation for _, operation, _ in hops if operation is not None]
        accounting = extensions.model_accounting(operations)
        breakdown, unattributed_models = _model_breakdown(accounting, hops, role=role)
        unattributed_hops = unattributed.get((role, version), 0)
        complete_cost = _settled_cost_complete(accounting, hops, unattributed_hops)
        usage = None
        if accounting.settled_usage is not None:
            usage = asdict(accounting.settled_usage)
            usage["total_tokens"] = accounting.settled_usage.input_tokens + accounting.settled_usage.output_tokens
        negative = _REVIEWER_NEGATIVE if role == "reviewer" else _NEGATIVE
        failures = sum(outcome in negative for outcome in outcomes)
        role_succeeded = failures == 0 if any(outcome in {"forked", "succeeded", "failed"} for outcome in outcomes) else None
        corrections = [count for _, _, count in hops if count is not None]
        sample = PerformanceSample(
            task_id=task, space_id=space, role=role, version=version, task_succeeded=report["status"] == "succeeded",
            hops=len(hops), reworks=max(0, len(hops) - 1) if role == "coder" else failures,
            test_returncode=report.get("last_test_returncode") if role in {"coder", "reviewer"} else None,
            review_approved="approved" in outcomes, settled_cost=accounting.settled_cost, currency=accounting.currency,
            unresolved_bills=accounting.unresolved_bills, failed_hops=failures, unattributed_hops=unattributed_hops,
            role_succeeded=role_succeeded, settled_usage=usage, incomplete_usage_operations=accounting.incomplete_usage_operations,
            user_corrections=sum(corrections) if len(corrections) == len(hops) else None,
            model_breakdown=breakdown, unattributed_model_hops=unattributed_models,
            settled_cost_complete=complete_cost,
        )
        recorded = store.record(sample)
        if (complete_cost is True and recorded.model_breakdown is None and breakdown
                and all(entry["model_id"] is not None for entry in breakdown)):
            enrich = getattr(store, "enrich_legacy_models", None)
            if callable(enrich):
                recorded = enrich(sample) or recorded
        sample = recorded
        output.append(sample)
        if reusable_skill_id(role):
            continue
        principal = MemoryPrincipal(task, role, space, can_write=True)
        key = "relay:" + hashlib.sha256(_json([task, role, version]).encode("utf-8")).hexdigest()
        source = f"checkpoint:{task}:{role}:v{version}"
        # Operational measurements stay bot-private; raw task and tool text is excluded.
        evidence = asdict(sample)
        del evidence["model_breakdown"], evidence["unattributed_model_hops"], evidence["settled_cost_complete"]
        for field in ("settled_usage", "incomplete_usage_operations", "user_corrections"):
            if evidence[field] is None:
                del evidence[field]
        memory.record_runtime_evidence(principal, key, _json(evidence), source_ref=source)
    return output


def _settled_cost_complete(
    accounting: ModelAccounting, hops: list[tuple[str, str | None, int | None]], unattributed_hops: int,
) -> bool | None:
    bills_by_operation = getattr(accounting, "bills_by_operation", None)
    if bills_by_operation is None:
        return None
    if unattributed_hops or accounting.unresolved_bills or accounting.settled_cost is None or not accounting.currency:
        return False
    operations = [operation for outcome, operation, _ in hops if outcome != "steered"]
    if not operations or None in operations or len(set(operations)) != len(operations):
        return False
    total = 0
    for operation in operations:
        bills = bills_by_operation.get(operation, ())
        if not bills:
            return False
        for bill in bills:
            cost = bill.settled_cost
            if type(cost) is not int or cost < 0 or bill.unresolved_reserved_cost is not None:
                return False
            total += cost
    return total == accounting.settled_cost


def _model_breakdown(
    accounting: ModelAccounting, hops: list[tuple[str, str | None, int | None]], *, role: str | None = None,
) -> tuple[list[ModelPerformance] | None, int | None]:
    bills_by_operation = getattr(accounting, "bills_by_operation", None)
    if bills_by_operation is None:
        return None, None
    negative = _REVIEWER_NEGATIVE if role == "reviewer" else _NEGATIVE
    positive = _SUCCESSFUL_HOPS | ({"rejected", "tests_failed"} if role == "reviewer" else frozenset())
    by_model: dict[str | None, ModelPerformance] = {}
    unattributed = 0
    for outcome, operation, _ in hops:
        if outcome == "steered":
            continue
        bills = bills_by_operation.get(operation, ()) if operation is not None else ()
        for bill in bills:
            summary = by_model.setdefault(bill.model_id, ModelPerformance(
                model_id=bill.model_id, settled_calls=0, unresolved_bills=0, settled_cost=None,
                unresolved_reserved_cost=0, successful_hops=0, failed_hops=0,
            ))
            if bill.unresolved_reserved_cost is not None:
                summary["unresolved_bills"] += 1
                summary["unresolved_reserved_cost"] += bill.unresolved_reserved_cost
            else:
                summary["settled_calls"] += 1
                if bill.settled_cost is not None:
                    summary["settled_cost"] = (summary["settled_cost"] or 0) + bill.settled_cost

        failed = outcome in negative
        if not failed and outcome not in positive:
            continue
        models = {bill.model_id for bill in bills}
        if len(models) == 1 and bills[0].model_id is not None and any(bill.settled_cost is not None for bill in bills):
            by_model[bills[0].model_id]["failed_hops" if failed else "successful_hops"] += 1
        else:
            unattributed += 1

    costs = [entry["settled_cost"] for entry in by_model.values() if entry["settled_cost"] is not None]
    if ((sum(costs) if costs else None) != accounting.settled_cost
            or sum(entry["unresolved_bills"] for entry in by_model.values()) != accounting.unresolved_bills):
        return None, None
    breakdown = [by_model[key] for key in sorted(by_model, key=lambda key: (key is None, key or ""))]
    return breakdown, unattributed


def observe_relay_result(
    state_dir: Path,
    report: Mapping[str, Any],
    *,
    stores: RuntimeStoreProvider | None = None,
    strict: bool = False,
    check: Callable[[], None] | None = None,
) -> list[PerformanceSample]:
    """Process final receipts independently of acknowledged task delivery."""
    from fastbot.bots.registry import RegistryConflict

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


def _reflection_key(task: str) -> str:
    return "fastbot-reflection/" + hashlib.sha256(task.encode("utf-8")).hexdigest()


def enqueue_reflection(
    state_dir: Path, report: Mapping[str, Any], *, stores: RuntimeStoreProvider | None = None, strict: bool = False,
) -> None:
    """Queue an independently recoverable low-priority fact harvest after delivery."""
    task = report.get("task_id")
    if report.get("status") not in _FINAL or not report.get("space_id") or not task or not report.get("trace"):
        return
    try:
        provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
        provider.queue().submit(
            {"kind": "reflection", "thread": task}, dedup_key=_reflection_key(task), priority=3, pool="light",
        )
    except Exception:
        if strict:
            raise
        logging.getLogger(__name__).error("Could not enqueue finalized relay receipts. Replay with the reflection command.")


def recover_reflection_submissions(state_dir: Path, *, stores: RuntimeStoreProvider | None = None) -> None:
    """Close the crash gap after delivery by inspecting a bounded native checkpoint page."""
    from fastbot.workflows.engine import RelayEngine, queued_task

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
