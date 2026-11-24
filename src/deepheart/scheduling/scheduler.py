from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from deepheart.runtime.contracts import DEEPSEEK_RESEARCH_URL, authentication_needed, authentication_snapshot
from deepheart.runtime.errors import LeaseLost
from deepheart.runtime.state import private_state_directory
from deepheart.runtime.storage.checkpoints import RuntimeStoreProvider
from .scheduled_watch import SCHEMA as _WATCH_SCHEMA, ScheduleObservation, ScheduleOutcome, observe
from deepheart.runtime.storage.store import _json, _SQLite


_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_pools (
    pool TEXT PRIMARY KEY NOT NULL,
    capacity INTEGER NOT NULL CHECK (capacity > 0)
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY NOT NULL,
    payload TEXT NOT NULL,
    priority INTEGER NOT NULL CHECK (priority BETWEEN 0 AND 3),
    pool TEXT NOT NULL,
    resource_key TEXT,
    dedup_key TEXT UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'paused', 'completed', 'failed', 'cancelled')),
    worker_id TEXT,
    lease_token TEXT,
    lease_until REAL,
    result TEXT,
    error TEXT,
    pause_version INTEGER NOT NULL DEFAULT 0,
    pause_detail TEXT,
    approval TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    steer_version INTEGER NOT NULL DEFAULT 0,
    steer_payload TEXT,
    CHECK ((status = 'running') = (lease_token IS NOT NULL AND lease_until IS NOT NULL AND worker_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS tasks_by_pool ON tasks (pool, status);
CREATE INDEX IF NOT EXISTS tasks_by_lease ON tasks (status, lease_until);
CREATE INDEX IF NOT EXISTS tasks_by_web_dialog ON tasks(json_extract(payload,'$.web_dialog.key'))
    WHERE json_extract(payload,'$.web_dialog.key') IS NOT NULL;
CREATE INDEX IF NOT EXISTS publication_source_pending ON tasks (json_extract(payload, '$.source_thread'))
    WHERE json_extract(payload, '$.kind') = 'git_publication' AND status IN ('queued', 'running', 'paused');
CREATE UNIQUE INDEX IF NOT EXISTS leased_task_resources ON tasks (resource_key)
    WHERE status = 'running' AND resource_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS task_deliveries (
    task_id TEXT PRIMARY KEY REFERENCES tasks (task_id),
    record TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS connection_grants (
    bot_id TEXT NOT NULL, connector TEXT NOT NULL, provider TEXT NOT NULL,
    account TEXT NOT NULL, ciphertext BLOB NOT NULL,
    PRIMARY KEY (bot_id, connector, provider, account)
);
CREATE TABLE IF NOT EXISTS task_batches (
    batch_id TEXT PRIMARY KEY,
    plan TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id TEXT NOT NULL REFERENCES tasks (task_id),
    prerequisite TEXT NOT NULL REFERENCES tasks (task_id),
    PRIMARY KEY (task_id, prerequisite)
);
CREATE INDEX IF NOT EXISTS task_dependents ON task_dependencies (prerequisite);
CREATE TABLE IF NOT EXISTS trigger_tasks (
    task_id TEXT PRIMARY KEY REFERENCES tasks (task_id),
    source_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trigger_tasks_by_source ON trigger_tasks (source_id);
CREATE TABLE IF NOT EXISTS trigger_events (
    source_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    request TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('queued', 'skipped', 'coalesced')),
    task_id TEXT REFERENCES tasks (task_id),
    PRIMARY KEY (source_id, event_id)
);
CREATE TABLE IF NOT EXISTS task_events (
    cursor INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS task_events_by_task ON task_events (task_id, cursor);
CREATE VIEW IF NOT EXISTS web_task_scope AS
SELECT t.task_id, json_extract(coalesce(source.payload,t.payload),'$.web_dialog.owner') AS owner,
       json_type(coalesce(source.payload,t.payload),'$.chat_context') IS NOT NULL AS mobile
FROM tasks t LEFT JOIN tasks source ON json_extract(t.payload,'$.kind')='reflection'
   AND json_extract(t.payload,'$.thread') LIKE 'queue:%'
   AND source.task_id=substr(json_extract(t.payload,'$.thread'),7);
CREATE TABLE IF NOT EXISTS task_control_operations (
    operation_id TEXT PRIMARY KEY,
    request TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS task_event_submit AFTER INSERT ON tasks
BEGIN
    INSERT INTO task_events(task_id,kind,body) VALUES (
        NEW.task_id, 'submitted', json_object('status', NEW.status, 'pool', NEW.pool, 'priority', NEW.priority)
    );
END;
CREATE TRIGGER IF NOT EXISTS task_event_change
AFTER UPDATE OF status, cancel_requested, steer_version, pause_version ON tasks
WHEN OLD.status IS NOT NEW.status OR OLD.cancel_requested IS NOT NEW.cancel_requested
     OR OLD.steer_version IS NOT NEW.steer_version OR OLD.pause_version IS NOT NEW.pause_version
BEGIN
    INSERT INTO task_events(task_id,kind,body) VALUES (
        NEW.task_id,
        CASE
            WHEN OLD.status IS NOT NEW.status THEN 'status_changed'
            WHEN OLD.steer_version IS NOT NEW.steer_version THEN 'steered'
            ELSE 'cancel_requested'
        END,
        json_object(
            'status', NEW.status, 'previous_status', OLD.status,
            'cancel_requested', NEW.cancel_requested, 'steer_version', NEW.steer_version,
            'pause_version', NEW.pause_version
        )
    );
END;
"""

_DEFAULT_LIMITS = {"light": 4, "browser": 1, "code": 1}
TaskStatus = Literal["queued", "running", "paused", "completed", "failed", "cancelled"]


class TaskConflict(ValueError):
    """A task ID, event key, or decision has already been bound to another value."""


class TaskSteered(TaskConflict):
    """A new steering command superseded the worker's result."""


class DeliveryCancelled(TaskConflict):
    """The user cancelled before irreversible publication was reserved."""


@dataclass(frozen=True, slots=True)
class Task:
    task_id: str
    payload: Any
    priority: int
    pool: str
    resource_key: str | None
    status: TaskStatus
    result: Any
    error: str | None
    pause_version: int
    pause_detail: Any
    approval: Any
    cancel_requested: bool


@dataclass(frozen=True, slots=True)
class TaskSubmission:
    task_id: str
    payload: Any
    pool: str
    priority: int = 1
    resource_key: str | None = None
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TriggerReceipt:
    source_id: str
    event_id: str
    outcome: Literal["queued", "skipped", "coalesced"]
    task_id: str | None


@dataclass(frozen=True, slots=True)
class TaskEvent:
    cursor: int
    task_id: str
    kind: str
    body: Any
    recorded_at: str


@dataclass(frozen=True, slots=True)
class TaskLease:
    task: Task
    token: str
    worker_id: str
    expires_at: float


@dataclass(frozen=True, slots=True)
class TaskControl:
    cancel_requested: bool
    steer_version: int
    steer_payload: Any


def _read_json(text: str | None) -> Any:
    return json.loads(text) if text is not None else None


def _trigger_same_request(stored: str, submitted: str) -> bool:
    if stored == submitted:
        return True
    before = json.loads(stored)
    if not isinstance(before, dict) or set(before) != {"submission", "overlap"}:
        return False
    task = before["submission"]
    if not isinstance(task, dict) or task.get("pool") != "code" or task.get("depends_on"):
        return False
    payload = task.get("payload")
    fields = {"repo", "base_commit", "request", "test_command", "max_hops"}
    if (
        not isinstance(payload, dict)
        or not fields <= payload.keys()
        or payload.keys() - fields - {"follow_up"}
        or task.get("resource_key") != payload["repo"]
    ):
        return False
    original = {
        "repo": payload["repo"], "request": payload["request"], "test_command": payload["test_command"],
        "max_hops": payload["max_hops"], "follow_up": payload.get("follow_up"),
        "priority": task["priority"], "overlap": before["overlap"],
    }
    return _json(original) == submitted


def _authentication_pause(detail: Any) -> dict | None:
    if not isinstance(detail, dict) or detail.get("kind") not in {"browser_handoff", "browser_authentication"}:
        return None
    browser = detail.get("browser")
    if not isinstance(browser, dict) or not authentication_needed(browser):
        return None
    safe = authentication_snapshot(browser)
    return {"kind": "browser_authentication", "browser": safe, "summary": safe["summary"]}


def attended_pending(task: Task, pause_version: int) -> bool:
    return (
        task.status == "paused" and task.pool == "browser" and task.pause_version == pause_version
        and isinstance(task.payload, dict) and task.payload.get("attended") is True
        and task.payload.get("url") == DEEPSEEK_RESEARCH_URL
        and isinstance(task.pause_detail, dict) and task.pause_detail.get("kind") == "browser_attended"
    )


def _task(row: sqlite3.Row) -> Task:
    pause = _read_json(row["pause_detail"])
    authentication = _authentication_pause(pause)
    return Task(
        task_id=row["task_id"],
        payload=json.loads(row["payload"]),
        priority=row["priority"],
        pool=row["pool"],
        resource_key=row["resource_key"],
        status=row["status"],
        result=_read_json(row["result"]),
        error=row["error"],
        pause_version=row["pause_version"],
        pause_detail=authentication or pause,
        approval=None if authentication else _read_json(row["approval"]),
        cancel_requested=bool(row["cancel_requested"]),
    )


def _lease(row: sqlite3.Row) -> TaskLease:
    return TaskLease(_task(row), row["lease_token"], row["worker_id"], row["lease_until"])


def _event(row: sqlite3.Row) -> TaskEvent:
    return TaskEvent(row["cursor"], row["task_id"], row["kind"], json.loads(row["body"]), row["recorded_at"])


class TaskQueue:
    """Persistent priority scheduling for trusted workers sharing one SQLite database."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        pool_limits: Mapping[str, int] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if pool_limits is not None and (
            not pool_limits or any(not pool or type(limit) is not int or limit < 1 for pool, limit in pool_limits.items())
        ):
            raise ValueError("Specify at least one named pool with a positive integer limit")
        self._db = _SQLite(db_path, _SCHEMA + _WATCH_SCHEMA)
        self._clock = clock
        with self._db.write() as conn:
            stored = {row["pool"]: row["capacity"] for row in conn.execute("SELECT * FROM task_pools")}
            if not stored:
                stored = dict(_DEFAULT_LIMITS if pool_limits is None else pool_limits)
                conn.executemany("INSERT INTO task_pools VALUES (?, ?)", stored.items())
            elif pool_limits is not None and stored != pool_limits:
                raise TaskConflict("Worker pool limits must match the limits already stored by the queue")
        self._pool_limits = stored

    def submit(
        self,
        payload: Any,
        *,
        task_id: str | None = None,
        dedup_key: str | None = None,
        priority: int = 1,
        pool: str = "light",
        resource_key: str | None = None,
    ) -> Task:
        if task_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", task_id):
            raise ValueError(f"Invalid task ID: {task_id!r}")
        if type(priority) is not int or priority not in range(4):
            raise ValueError("Task priority must be P0, P1, P2 or P3")
        if pool not in self._pool_limits:
            raise ValueError(f"Unknown worker pool: {pool!r}")
        if dedup_key == "" or resource_key == "":
            raise ValueError("Resource and deduplication keys must be nonempty when supplied")
        encoded = _json(payload)
        with self._db.write() as conn:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ? OR dedup_key = ?", (task_id, dedup_key),
            ).fetchall()
            if existing:
                row = existing[0]
                fields = (row["payload"], row["priority"], row["pool"], row["resource_key"], row["dedup_key"])
                if (
                    len(existing) != 1
                    or (task_id is not None and task_id != row["task_id"])
                    or fields != (encoded, priority, pool, resource_key, dedup_key)
                ):
                    raise TaskConflict("Task identity already belongs to a different submission")
                return _task(row)
            row = conn.execute(
                """
                INSERT INTO tasks (task_id, payload, priority, pool, resource_key, dedup_key, status)
                VALUES (?, ?, ?, ?, ?, ?, 'queued') RETURNING *
                """,
                (task_id or uuid4().hex, encoded, priority, pool, resource_key, dedup_key),
            ).fetchone()
            return _task(row)

    def claim(self, worker_id: str, *, pool: str | None = None, lease_seconds: float = 30) -> TaskLease | None:
        if not worker_id:
            raise ValueError("A worker ID is required")
        if pool is not None and pool not in self._pool_limits:
            raise ValueError(f"Unknown worker pool: {pool!r}")
        self._validate_duration(lease_seconds)
        with self._db.write() as conn:
            now = self._clock()
            conn.execute(
                """
                UPDATE tasks SET status = CASE WHEN cancel_requested THEN 'cancelled' ELSE 'queued' END,
                    worker_id = NULL, lease_token = NULL, lease_until = NULL
                WHERE status = 'running' AND lease_until <= ?
                """,
                (now,),
            )
            self._block_dependents(conn)
            row = conn.execute(
                """
                SELECT ready.task_id FROM tasks AS ready JOIN task_pools AS pools ON pools.pool = ready.pool
                WHERE ready.status = 'queued' AND (? IS NULL OR ready.pool = ?)
                    AND (SELECT COUNT(*) FROM tasks AS running
                         WHERE running.status = 'running' AND running.pool = ready.pool) < pools.capacity
                    AND NOT EXISTS (SELECT 1 FROM tasks AS running
                                    WHERE running.status = 'running' AND running.resource_key = ready.resource_key)
                    AND NOT EXISTS (
                        SELECT 1 FROM task_dependencies AS d JOIN tasks AS upstream ON d.prerequisite = upstream.task_id
                        WHERE d.task_id = ready.task_id
                          AND (upstream.status != 'completed' OR json_extract(upstream.result, '$.status') = 'partial')
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM trigger_tasks AS mine JOIN trigger_tasks AS other USING (source_id)
                        JOIN tasks AS active ON active.task_id = other.task_id
                        WHERE mine.task_id = ready.task_id AND other.task_id != ready.task_id
                            AND active.status IN ('running', 'paused')
                    )
                ORDER BY CASE WHEN ready.approval IS NOT NULL THEN 0 ELSE ready.priority END, ready.rowid
                LIMIT 1
                """,
                (pool, pool),
            ).fetchone()
            if row is None:
                return None
            row = conn.execute(
                """
                UPDATE tasks SET status = 'running', worker_id = ?, lease_token = ?, lease_until = ?
                WHERE task_id = ? RETURNING *
                """,
                (worker_id, uuid4().hex, now + lease_seconds, row["task_id"]),
            ).fetchone()
            return _lease(row)

    def submit_batch(self, batch_id: str, submissions: Sequence[TaskSubmission]) -> tuple[Task, ...]:
        """Insert a validated DAG atomically and make an identical request replayable."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", batch_id) or not 1 <= len(submissions) <= 16:
            raise ValueError("A batch needs an ID and between 1 and 16 tasks")
        ids = {task.task_id for task in submissions}
        if len(ids) != len(submissions):
            raise ValueError("Batch task IDs must be unique")
        for task in submissions:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", task.task_id):
                raise ValueError(f"Invalid task ID: {task.task_id!r}")
            if task.pool not in self._pool_limits or type(task.priority) is not int or task.priority not in range(4):
                raise ValueError("Each batch task needs an allowed pool and priority P0 through P3")
            if not set(task.depends_on) <= ids or len(set(task.depends_on)) != len(task.depends_on):
                raise ValueError("Prerequisites must be unique task IDs in the same batch")
        TopologicalSorter({task.task_id: task.depends_on for task in submissions}).prepare()
        encoded = _json([asdict(task) for task in submissions])
        with self._db.write() as conn:
            existing = conn.execute("SELECT plan FROM task_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            if existing is not None:
                if existing["plan"] != encoded:
                    raise TaskConflict("This batch ID already refers to a different request")
                return tuple(_task(self._get(conn, task.task_id)) for task in submissions)
            for task in submissions:
                if conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task.task_id,)).fetchone() is not None:
                    raise TaskConflict(f"Task {task.task_id!r} already belongs to an existing submission")
                conn.execute(
                    "INSERT INTO tasks (task_id, payload, priority, pool, resource_key, status) VALUES (?, ?, ?, ?, ?, 'queued')",
                    (task.task_id, _json(task.payload), task.priority, task.pool, task.resource_key),
                )
            conn.executemany(
                "INSERT INTO task_dependencies VALUES (?, ?)",
                ((task.task_id, dependency) for task in submissions for dependency in task.depends_on),
            )
            conn.execute("INSERT INTO task_batches VALUES (?, ?)", (batch_id, encoded))
            return tuple(_task(self._get(conn, task.task_id)) for task in submissions)

    def batch(self, batch_id: str) -> tuple[Task, ...]:
        with self._db.connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT plan FROM task_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown batch {batch_id!r}")
            return tuple(_task(self._get(conn, entry["task_id"])) for entry in json.loads(row["plan"]))

    def prerequisites(self, task_id: str) -> tuple[Task, ...]:
        with self._db.connect() as conn:
            return tuple(
                _task(row) for row in conn.execute(
                    """SELECT t.* FROM task_dependencies AS d JOIN tasks AS t ON t.task_id = d.prerequisite
                       WHERE d.task_id = ? ORDER BY t.task_id""", (task_id,)
                )
            )

    def submit_trigger(
        self, source_id: str, event_id: str, submission: TaskSubmission, *, overlap: Literal["skip", "replace", "queue_one"],
        original_request: Any | None = None, alert_after: int | None = None,
    ) -> TriggerReceipt:
        """Deduplicate an event and decide its overlap with one serialized state change."""
        if not source_id or not event_id or max(len(source_id), len(event_id)) > 160:
            raise ValueError("Trigger source and event IDs must contain 1–160 characters")
        if overlap not in {"skip", "replace", "queue_one"}:
            raise ValueError("Unsupported trigger overlap policy")
        if submission.depends_on or submission.pool not in self._pool_limits or submission.priority not in range(4):
            raise ValueError("A trigger requires a standalone task and an allowed pool and priority")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", submission.task_id):
            raise ValueError("Invalid triggered task ID")
        request = _json(
            {"submission": asdict(submission), "overlap": overlap} if original_request is None else original_request
        )
        with self._db.write() as conn:
            replay = conn.execute(
                "SELECT * FROM trigger_events WHERE source_id = ? AND event_id = ?", (source_id, event_id),
            ).fetchone()
            if replay is not None:
                if not _trigger_same_request(replay["request"], request):
                    raise TaskConflict("The trigger event ID already belongs to different input")
                return TriggerReceipt(source_id, event_id, replay["outcome"], replay["task_id"])

            prior_observation = conn.execute(
                "SELECT 1 FROM schedule_observations WHERE source_id = ? AND observation_id = ?",
                (source_id, f"event:{event_id}"),
            ).fetchone()
            if prior_observation is not None:
                raise TaskConflict("The event was already recorded without work")

            active = conn.execute(
                """SELECT t.task_id, t.status, t.payload, EXISTS(
                       SELECT 1 FROM task_deliveries AS d WHERE d.task_id = t.task_id
                   ) AS sealed
                   FROM trigger_tasks AS g JOIN tasks AS t USING (task_id)
                   WHERE g.source_id = ? AND t.status IN ('queued', 'running', 'paused') ORDER BY t.rowid""",
                (source_id,),
            ).fetchall()
            outcome, task_id = "queued", submission.task_id
            pending = next((row for row in active if row["status"] == "queued"), None)
            if active and overlap == "skip":
                outcome, task_id = "skipped", None
            elif pending and overlap == "queue_one":
                outcome, task_id = "coalesced", pending["task_id"]
                new_payload = submission.payload
                old_payload = json.loads(pending["payload"])
                if (
                    isinstance(new_payload, dict)
                    and isinstance(old_payload, dict)
                    and submission.pool == "code"
                    and old_payload.get("repo") == new_payload.get("repo")
                    and "base_commit" in new_payload
                    and old_payload.get("base_commit") != new_payload["base_commit"]
                ):
                    updated = {**old_payload, "base_commit": new_payload["base_commit"]}
                    conn.execute("UPDATE tasks SET payload = ? WHERE task_id = ?", (_json(updated), task_id))
            if outcome == "queued":
                if overlap == "replace":
                    for prior in active:
                        if prior["sealed"]:
                            continue
                        row = conn.execute(
                            """UPDATE tasks SET cancel_requested = 1,
                               status = CASE WHEN status = 'running' THEN 'running' ELSE 'cancelled' END
                               WHERE task_id = ? RETURNING status""", (prior["task_id"],),
                        ).fetchone()
                        if row["status"] == "cancelled":
                            self._block_dependents(conn, prior["task_id"])
                if conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone() is not None:
                    raise TaskConflict(f"Triggered task ID {task_id!r} already exists")
                conn.execute(
                    """INSERT INTO tasks (task_id, payload, priority, pool, resource_key, status)
                       VALUES (?, ?, ?, ?, ?, 'queued')""",
                    (task_id, _json(submission.payload), submission.priority, submission.pool, submission.resource_key),
                )
                conn.execute("INSERT INTO trigger_tasks VALUES (?, ?)", (task_id, source_id))
            conn.execute("INSERT INTO trigger_events VALUES (?, ?, ?, ?, ?)", (source_id, event_id, request, outcome, task_id))
            observe(conn, source_id, f"event:{event_id}", "queued" if outcome == "queued" else "overlap",
                    now=self._clock(), task_id=task_id, alert_after=alert_after)
            return TriggerReceipt(source_id, event_id, outcome, task_id)

    def trigger_source(self, task_id: str) -> str | None:
        with self._db.connect() as conn:
            row = conn.execute("SELECT source_id FROM trigger_tasks WHERE task_id = ?", (task_id,)).fetchone()
        return row["source_id"] if row is not None else None

    def record_trigger_idle(self, source_id: str, event_id: str, *, alert_after: int | None = None) -> ScheduleObservation:
        if not source_id or not event_id or max(len(source_id), len(event_id)) > 160:
            raise ValueError("Trigger source and event IDs must contain 1–160 characters")
        with self._db.write() as conn:
            if conn.execute("SELECT 1 FROM trigger_events WHERE source_id = ? AND event_id = ?", (source_id, event_id)).fetchone():
                raise TaskConflict("The event was already submitted as a task trigger")
            return observe(conn, source_id, f"event:{event_id}", "no_work", now=self._clock(), alert_after=alert_after)

    def record_scheduled_result(
        self, source_id: str, run_id: str, outcome: Literal["no_output", "produced", "failed", "unknown"], *, alert_after: int | None = None,
    ) -> ScheduleObservation:
        with self._db.write() as conn:
            return observe(conn, source_id, f"run:{run_id}", outcome, now=self._clock(), alert_after=alert_after)

    def trigger_receipt(self, source_id: str, event_id: str, original_request: Any) -> TriggerReceipt | None:
        """Look up a delivered event without reevaluating its pinned task inputs."""
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM trigger_events WHERE source_id = ? AND event_id = ?", (source_id, event_id),
            ).fetchone()
        if row is None:
            return None
        if not _trigger_same_request(row["request"], _json(original_request)):
            raise TaskConflict("The trigger event ID already belongs to different input")
        return TriggerReceipt(source_id, event_id, row["outcome"], row["task_id"])

    def heartbeat(self, lease: TaskLease, *, lease_seconds: float = 30) -> TaskLease:
        self._validate_duration(lease_seconds)
        with self._db.write() as conn:
            now = self._clock()
            self._live_lease(conn, lease, now)
            row = conn.execute(
                "UPDATE tasks SET lease_until = ? WHERE task_id = ? RETURNING *",
                (now + lease_seconds, lease.task.task_id),
            ).fetchone()
            return _lease(row)

    def control(self, lease: TaskLease) -> TaskControl:
        with self._db.connect() as conn:
            row = self._live_lease(conn, lease, self._clock())
            return TaskControl(bool(row["cancel_requested"]), row["steer_version"], _read_json(row["steer_payload"]))

    def finish(self, lease: TaskLease, result: Any, *, steer_version: int | None = None, useful_output: bool | None = None) -> Task:
        return self._release(lease, "completed", result=_json(result), steer_version=steer_version, useful_output=useful_output)

    def fail(self, lease: TaskLease, error: str, *, steer_version: int | None = None) -> Task:
        return self._release(lease, "failed", error=error, steer_version=steer_version)

    def pause(self, lease: TaskLease, detail: Any) -> Task:
        return self._release(lease, "paused", pause_detail=_json(detail))

    def resume(self, task_id: str, approval: Any = None, *, pause_version: int) -> Task:
        encoded = _json(approval)
        with self._db.write() as conn:
            row = self._get(conn, task_id)
            if row["pause_version"] != pause_version or row["status"] == "cancelled":
                raise TaskConflict(f"Task {task_id!r} has no resumable pause at version {pause_version}")
            paused = _read_json(row["pause_detail"])
            if _authentication_pause(paused):
                raise TaskConflict("Authentication or verification requires the operator. This task can only be cancelled.")
            if row["status"] != "paused":
                if row["approval"] == encoded:
                    return _task(row)
                raise TaskConflict(f"Task {task_id!r} has no pending pause at version {pause_version}")
            if isinstance(paused, dict) and paused.get("kind") == "approval_required":
                required = {
                    "kind": "action_approval", "action_sha256": paused["action_sha256"],
                    "pause_version": pause_version,
                }
                if approval != required:
                    raise TaskConflict("This pause requires an explicit approval for the displayed action and version")
            elif isinstance(paused, dict) and paused.get("kind") == "clarification":
                if not isinstance(approval, dict) or approval.get("kind") != "clarification":
                    raise TaskConflict("请先回答 Bot 的问题。")
                answer = approval.get("answer")
                if not isinstance(answer, str) or not answer.strip() or len(answer) > 2000:
                    raise TaskConflict("补充说明须为 1 至 2000 个字符。")
                payload = _read_json(row["payload"])
                payload["request"] += "\n补充：" + answer.strip()
                payload.pop("tool_call", None)
                payload["kind"] = "assistance"
                conn.execute("UPDATE tasks SET payload=? WHERE task_id=?", (_json(payload), task_id))
            elif isinstance(paused, dict) and paused.get("kind") == "connection_authorization":
                raise TaskConflict("完成账号授权和连通验证后才能继续。")
            elif isinstance(paused, dict) and paused.get("kind") == "connection_identification":
                if (not isinstance(approval, dict) or approval.get("kind") != "connection_identification"
                        or approval.get("connector") != paused.get("connector") or not approval.get("provider")
                        or approval.get("pause_version") != pause_version):
                    raise TaskConflict("请填写账号以发现连接方式。")
            elif isinstance(paused, dict) and paused.get("kind") == "browser_handoff":
                if (
                    not isinstance(approval, dict)
                    or approval.get("kind") != "browser_continuation"
                    or approval.get("pause_version") != pause_version
                    or approval.get("browser_version") != paused["browser"]["version"]
                    or (bool(approval.get("fields")) == bool(approval.get("skip_interaction")))
                ):
                    raise TaskConflict("This pause requires an explicit browser continuation for both displayed versions")
            elif isinstance(paused, dict) and paused.get("kind") == "browser_attended":
                mode = json.loads(row["payload"])
                if mode.get("login_only"):
                    raise TaskConflict("This login-only pause requires the operator's own sign-in confirmation")
                if mode.get("chat_check"):
                    raise TaskConflict("This chat check requires a reply from the paired browser tab")
                if (
                    not isinstance(approval, dict)
                    or set(approval) != {"kind", "pause_version", "text_artifact"}
                    or approval["kind"] != "browser_attended_selection"
                    or approval["pause_version"] != pause_version
                    or not isinstance(approval["text_artifact"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", approval["text_artifact"])
                ):
                    raise TaskConflict("This pause requires a confirmed selection from the paired browser tab")
            elif isinstance(approval, dict) and approval.get("kind") in {
                "action_approval", "browser_continuation", "browser_attended_selection", "browser_attended_chat_reply",
                "clarification",
            }:
                raise TaskConflict("This pause is not waiting for an action approval")
            row = conn.execute(
                "UPDATE tasks SET status = 'queued', approval = ? WHERE task_id = ? RETURNING *",
                (encoded, task_id),
            ).fetchone()
            return _task(row)

    @staticmethod
    def _attended_event(conn: sqlite3.Connection, task_id: str, pause_version: int | None, kind: str) -> sqlite3.Row | None:
        return conn.execute(
            """SELECT * FROM task_events WHERE task_id = ? AND kind = ?
               AND (? IS NULL OR json_extract(body, '$.pause_version') = ?) ORDER BY cursor DESC LIMIT 1""",
            (task_id, kind, pause_version, pause_version),
        ).fetchone()

    def login_confirmation(self, task_id: str, *, pause_version: int | None = None) -> TaskEvent | None:
        with self._db.connect() as conn:
            row = self._attended_event(conn, task_id, pause_version, "browser_operator_confirmation")
            return _event(row) if row is not None else None

    def attended_opened(self, task_id: str, *, pause_version: int | None = None) -> TaskEvent | None:
        with self._db.connect() as conn:
            row = self._attended_event(conn, task_id, pause_version, "browser_opened")
            return _event(row) if row is not None else None

    def attended_chat_claim(self, task_id: str, *, pause_version: int) -> TaskEvent | None:
        with self._db.connect() as conn:
            row = self._attended_event(conn, task_id, pause_version, "browser_chat_claimed")
            return _event(row) if row is not None else None

    def attended_chat_reply(self, task_id: str, *, pause_version: int) -> TaskEvent | None:
        with self._db.connect() as conn:
            row = self._attended_event(conn, task_id, pause_version, "browser_chat_reply")
            return _event(row) if row is not None else None

    @staticmethod
    def _insert_attended_event(conn: sqlite3.Connection, task_id: str, pause_version: int,
                               kind: str, body: dict) -> sqlite3.Row:
        return conn.execute(
            "INSERT INTO task_events(task_id, kind, body) VALUES (?, ?, ?) RETURNING *",
            (task_id, kind, _json({**body, "pause_version": pause_version})),
        ).fetchone()

    def _record_attended(self, task_id: str, pause_version: int, kind: str, body: dict) -> TaskEvent:
        with self._db.write() as conn:
            task = _task(self._get(conn, task_id))
            if task.pause_version != pause_version:
                raise TaskConflict("The pause version does not match the attended DeepSeek task")
            receipt = self._attended_event(conn, task_id, pause_version, kind)
            if receipt is not None and _read_json(receipt["body"]).get("source") == body.get("source"):
                return _event(receipt)
            if not attended_pending(task, pause_version):
                raise TaskConflict("The task is not waiting for an attended DeepSeek handoff")
            if task.payload.get("chat_check") and kind == "browser_operator_confirmation":
                raise TaskConflict("This chat check requires an observed reply from DeepSeek")
            if kind == "browser_opened" and self._attended_event(conn, task_id, pause_version, "browser_paired") is None:
                raise TaskConflict("Opening requires a browser pairing at the same pause version")
            opened = None
            if task.payload.get("login_only") and kind == "browser_operator_confirmation":
                opened = self._attended_event(conn, task_id, pause_version, "browser_opened")
                if opened is None:
                    raise TaskConflict("Wait for DeepHeart to report opened at this pause version before confirming your sign-in")
            receipt = self._insert_attended_event(conn, task_id, pause_version, kind, body)
            if opened is not None:
                approval = {"kind": "browser_login_confirmation", "opened_cursor": opened["cursor"],
                            "confirmation_cursor": receipt["cursor"]}
                conn.execute("UPDATE tasks SET status = 'queued', approval = ? WHERE task_id = ?",
                             (_json(approval), task_id))
            return _event(receipt)

    def confirm_attended_login(self, task_id: str, *, pause_version: int) -> TaskEvent:
        """Record an operator statement. Research still needs its own selected text."""
        return self._record_attended(task_id, pause_version, "browser_operator_confirmation", {
            "source": "operator_confirmation", "operator_signed_in": True,
        })

    def record_attended_navigation(self, task_id: str, *, pause_version: int, status: Literal["paired", "opened"],
                                   source: Literal["browser_extension", "playwright"] = "browser_extension") -> TaskEvent:
        if status not in {"paired", "opened"}:
            raise ValueError("An attended navigation receipt must be paired or opened")
        return self._record_attended(task_id, pause_version, f"browser_{status}", {
            "source": source, "status": status,
        })

    def claim_attended_chat(self, task_id: str, *, pause_version: int) -> TaskEvent:
        """Allow one attempt to send. A claim conveys no evidence of delivery."""
        with self._db.write() as conn:
            task = _task(self._get(conn, task_id))
            opened = self._attended_event(conn, task_id, pause_version, "browser_opened")
            if (
                not attended_pending(task, pause_version) or task.payload.get("chat_check") is not True
                or opened is None or _read_json(opened["body"]).get("source") != "playwright"
                or self._attended_event(conn, task_id, pause_version, "browser_chat_claimed") is not None
            ):
                raise TaskConflict("This DeepSeek chat check has no new send attempt available")
            receipt = self._insert_attended_event(conn, task_id, pause_version, "browser_chat_claimed", {
                "source": "playwright", "status": "claimed",
            })
            return _event(receipt)

    def confirm_attended_chat(self, task_id: str, *, pause_version: int, claim_cursor: int,
                              reply: str, reply_artifact: str) -> TaskEvent:
        with self._db.write() as conn:
            task = _task(self._get(conn, task_id))
            claim = self._attended_event(conn, task_id, pause_version, "browser_chat_claimed")
            if (
                not attended_pending(task, pause_version) or task.payload.get("chat_check") is not True
                or claim is None or claim["cursor"] != claim_cursor
                or not re.fullmatch(r"DEEPHEART-[0-9a-f]{16}", reply) or task.payload.get("chat_marker") != reply
                or not re.fullmatch(r"[0-9a-f]{64}", reply_artifact)
            ):
                raise TaskConflict("This DeepSeek chat reply does not match the claimed attempt")
            receipt = self._insert_attended_event(conn, task_id, pause_version, "browser_chat_reply", {
                "source": "attended_chat_reply", "reply": reply, "reply_artifact": reply_artifact,
                "claim_cursor": claim_cursor,
            })
            approval = {"kind": "browser_attended_chat_reply", "reply_cursor": receipt["cursor"]}
            conn.execute("UPDATE tasks SET status = 'queued', approval = ? WHERE task_id = ?",
                         (_json(approval), task_id))
            return _event(receipt)

    def steer(
        self, task_id: str, payload: Any, *, operation_id: str | None = None, expected_version: int | None = None,
    ) -> TaskControl:
        encoded = _json(payload)
        operation = _json(["steer", task_id, payload, expected_version])
        with self._db.write() as conn:
            replay = self._stored_control(conn, operation_id, operation)
            if replay is not None:
                return TaskControl(**replay)
            current = self._get(conn, task_id)
            current_payload = _read_json(current["payload"])
            if isinstance(current_payload, dict) and current_payload.get("kind") == "connection":
                raise TaskConflict("更换连接目标需重新派单。")
            if expected_version is not None and current["steer_version"] != expected_version:
                raise TaskConflict("The task changed after this control operation was planned")
            if conn.execute("SELECT 1 FROM task_deliveries WHERE task_id = ?", (task_id,)).fetchone():
                raise TaskConflict("The approved publication has already been reserved")
            row = conn.execute(
                """
                UPDATE tasks SET steer_version = steer_version + 1, steer_payload = ?
                WHERE task_id = ? AND status IN ('queued', 'running', 'paused') AND NOT cancel_requested RETURNING *
                """,
                (encoded, task_id),
            ).fetchone()
            if row is None:
                self._get(conn, task_id)
                raise TaskConflict(f"Task {task_id!r} is no longer accepting steering")
            result = TaskControl(False, row["steer_version"], json.loads(row["steer_payload"]))
            self._remember_control(conn, operation_id, operation, result)
            return result

    def cancellation_receipt(self, task_id: str, *, operation_id: str, expected_version: int | None) -> Task | None:
        """Read the exact completed cancellation without dispatching a new control."""
        with self._db.connect() as conn:
            replay = self._stored_control(conn, operation_id, _json(["cancel", task_id, expected_version]))
        return Task(**replay) if replay is not None else None

    def cancel(
        self, task_id: str, *, operation_id: str | None = None, expected_version: int | None = None,
    ) -> Task:
        operation = _json(["cancel", task_id, expected_version])
        with self._db.write() as conn:
            replay = self._stored_control(conn, operation_id, operation)
            if replay is not None:
                return Task(**replay)
            row = self._get(conn, task_id)
            if expected_version is not None and row["steer_version"] != expected_version:
                raise TaskConflict("The task changed after this control operation was planned")
            if row["status"] not in {"queued", "running", "paused"}:
                result = _task(row)
                self._remember_control(conn, operation_id, operation, result)
                return result
            if conn.execute("SELECT 1 FROM task_deliveries WHERE task_id = ?", (task_id,)).fetchone():
                raise TaskConflict("The approved publication has already been reserved")
            row = conn.execute(
                """
                UPDATE tasks SET cancel_requested = 1,
                    status = CASE WHEN status = 'running' THEN 'running' ELSE 'cancelled' END
                WHERE task_id = ? RETURNING *
                """,
                (task_id,),
            ).fetchone()
            if row["status"] == "cancelled":
                self._block_dependents(conn, task_id)
            result = _task(row)
            self._remember_control(conn, operation_id, operation, result)
            return result

    @staticmethod
    def _stored_control(conn: sqlite3.Connection, operation_id: str | None, request: str) -> Any | None:
        if operation_id is None:
            return None
        if not operation_id or len(operation_id) > 180:
            raise ValueError("Control operation ID must contain 1–180 characters")
        row = conn.execute(
            "SELECT request,result FROM task_control_operations WHERE operation_id = ?", (operation_id,),
        ).fetchone()
        if row is None:
            return None
        if row["request"] != request:
            raise TaskConflict("The control operation ID already belongs to different input")
        return json.loads(row["result"])

    @staticmethod
    def _remember_control(
        conn: sqlite3.Connection, operation_id: str | None, request: str, result: Task | TaskControl,
    ) -> None:
        if operation_id is not None:
            conn.execute("INSERT INTO task_control_operations VALUES (?, ?, ?)", (operation_id, request, _json(asdict(result))))

    def get(self, task_id: str) -> Task:
        with self._db.connect() as conn:
            return _task(self._get(conn, task_id))

    def inspect_control(self, task_id: str) -> tuple[Task, TaskControl]:
        with self._db.connect() as conn:
            row = self._get(conn, task_id)
            return _task(row), TaskControl(
                bool(row["cancel_requested"]), row["steer_version"], _read_json(row["steer_payload"]),
            )

    def active_public_tasks(self, focus: str, *, repository: str | None = None, limit: int = 16) -> tuple[Task, ...]:
        if not 1 <= limit <= 16:
            raise ValueError("At most 16 active tasks may be supplied to intake")
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.* FROM tasks AS t
                WHERE t.status IN ('queued', 'running', 'paused') AND NOT t.cancel_requested
                  AND t.pool IN ('code', 'light', 'browser')
                  AND json_type(t.payload, '$.request') = 'text'
                  AND json_type(t.payload, '$.web_dialog') IS NULL AND json_type(t.payload, '$.chat_context') IS NULL
                  AND coalesce(json_extract(t.payload, '$.kind'), '') NOT IN ('reflection', 'skill_recovery')
                  AND NOT EXISTS (SELECT 1 FROM task_deliveries AS d WHERE d.task_id = t.task_id)
                ORDER BY (instr(lower(?), lower(t.task_id)) > 0) DESC,
                         (t.resource_key = ?) DESC, (t.status = 'running') DESC, t.rowid DESC
                LIMIT ?
                """,
                (focus, repository, limit),
            )
            return tuple(_task(row) for row in rows)

    def reserve_delivery(self, lease: TaskLease, record: Any, *, steer_version: int) -> None:
        """Seal an authorized delivery under the live, unsteered task lease."""
        task_id = lease.task.task_id
        encoded = _json(record)
        with self._db.write() as conn:
            row = self._live_lease(conn, lease, self._clock())
            if row["cancel_requested"]:
                raise DeliveryCancelled("The user cancelled the task before publication")
            if row["steer_version"] != steer_version:
                raise TaskSteered("Task direction changed before publication")
            existing = conn.execute("SELECT record FROM task_deliveries WHERE task_id = ?", (task_id,)).fetchone()
            if existing is None:
                conn.execute("INSERT INTO task_deliveries VALUES (?, ?)", (task_id, encoded))
            elif existing["record"] != encoded:
                raise TaskConflict("Publication reservation has different approved input")

    def delivery(self, task_id: str) -> Any | None:
        with self._db.connect() as conn:
            row = conn.execute("SELECT record FROM task_deliveries WHERE task_id = ?", (task_id,)).fetchone()
            return json.loads(row["record"]) if row is not None else None

    def transfer(self, lease: TaskLease, pool: str, *, checkpoint: Mapping[str, Any]) -> Task:
        """Release a stage's pool slot and queue its checkpoint in the next pool."""
        if pool not in self._pool_limits:
            raise ValueError(f"Unknown worker pool: {pool!r}")
        task_id = lease.task.task_id
        with self._db.write() as conn:
            current = self._live_lease(conn, lease, self._clock())
            if conn.execute("SELECT 1 FROM task_deliveries WHERE task_id = ?", (task_id,)).fetchone():
                raise TaskConflict("A reserved publication cannot be transferred to another pool")
            status = "cancelled" if current["cancel_requested"] else "queued"
            payload = json.loads(current["payload"])
            row = conn.execute(
                """UPDATE tasks SET status=?, pool=?, payload=?, resource_key=NULL, worker_id=NULL,
                   lease_token=NULL, lease_until=NULL, approval=NULL, pause_detail=NULL
                   WHERE task_id=? RETURNING *""",
                (status, pool, _json({**payload, **checkpoint}), task_id),
            ).fetchone()
            if status == "cancelled":
                self._block_dependents(conn, task_id)
            return _task(row)

    def discard_unstarted_delivery(self, lease: TaskLease) -> None:
        """Release a reservation after the trusted publisher proved no send occurred."""
        with self._db.write() as conn:
            self._live_lease(conn, lease, self._clock())
            conn.execute("DELETE FROM task_deliveries WHERE task_id = ?", (lease.task.task_id,))

    def list_tasks(self, *, status: TaskStatus | None = None, web_owner: str | None = None) -> list[Task]:
        with self._db.connect() as conn:
            rows = conn.execute("""SELECT t.* FROM tasks t JOIN web_task_scope s ON s.task_id=t.task_id
                WHERE (? IS NULL OR t.status=?) AND (? IS NULL OR (NOT s.mobile AND (s.owner IS NULL OR s.owner=?)))
                ORDER BY t.rowid""", (status,status,web_owner,web_owner))
            return [_task(row) for row in rows]

    def visible_on_web(self, task_id, owner):
        with self._db.connect() as conn:
            return conn.execute("""SELECT 1 FROM web_task_scope WHERE task_id=? AND NOT mobile
                AND (owner IS NULL OR owner=?)""", (task_id,owner)).fetchone() is not None

    def task_status(self, task_id: str) -> TaskStatus:
        with self._db.connect() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown task: {task_id!r}")
        return row["status"]

    def readonly_cancellation(self, task_id: str) -> TaskEvent | None:
        """Read the final cancellation event for an ordinary read-only task."""
        with self._db.connect() as conn:
            row = conn.execute(
                """SELECT e.* FROM tasks AS t JOIN task_events AS e USING (task_id)
                   WHERE t.task_id = ? AND t.status = 'cancelled'
                     AND json_extract(t.payload, '$.kind') = 'assistance'
                     AND json_type(t.payload, '$.browser_capture') IS NULL
                     AND e.kind = 'status_changed' AND json_extract(e.body, '$.status') = 'cancelled'
                   ORDER BY e.cursor DESC LIMIT 1""",
                (task_id,),
            ).fetchone()
            return _event(row) if row is not None else None

    def has_active_tasks(self) -> bool:
        with self._db.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM tasks WHERE status IN ('queued', 'running', 'paused') LIMIT 1",
            ).fetchone() is not None

    def active_readonly_recipients(self) -> set[str]:
        with self._db.connect() as conn:
            return {row[0] for row in conn.execute(
                """SELECT DISTINCT json_extract(payload, '$.bot_id') FROM tasks
                   WHERE status IN ('queued', 'running', 'paused') AND json_extract(payload, '$.kind') IN ('assistance','connection')
                   AND json_type(payload, '$.bot_id') = 'text'"""
            )}

    def pin_tool_call(self, lease: TaskLease, call: dict) -> TaskLease:
        """Fence selection against cancellation or a replaced lease before any external read."""
        with self._db.write() as conn:
            current = self._live_lease(conn, lease, self._clock())
            payload = _read_json(current["payload"])
            if current["cancel_requested"]:
                return _lease(current)
            if current["steer_version"] and call["tool"] != "conversation":
                raise TaskConflict("任务指令已变更，请重新派发外部查询。")
            if payload.get("tool_call") is not None:
                return _lease(current)
            payload["tool_call"] = call
            if call["tool"] != "conversation":
                payload.update(kind="connection", bot_id=payload.get("bot_id", "analyst"))
            row = conn.execute("UPDATE tasks SET payload=? WHERE task_id=? RETURNING *",
                               (_json(payload), lease.task.task_id)).fetchone()
            conn.execute("INSERT INTO task_events(task_id, kind, body) VALUES (?, 'tool_selected', ?)",
                         (lease.task.task_id, _json({"tool": call["tool"]})))
            return _lease(row)

    def assign_recipient(self, lease: TaskLease, bot_id: str) -> TaskLease:
        with self._db.write() as conn:
            current = self._live_lease(conn, lease, self._clock())
            payload = _read_json(current["payload"])
            recipient = payload["tool_call"].get("recipient")
            if current["cancel_requested"] or not recipient:
                return _lease(current)
            if (recipient.get("bot_id") != bot_id or "chat_context" in payload or not payload.get("choose_tool")
                    or payload.get("entry_bot") != payload.get("bot_id", "analyst")):
                raise TaskConflict("任务没有授权本次派单。")
            payload["routed_from"] = payload.get("bot_id", "analyst")
            payload["bot_id"] = bot_id
            del payload["tool_call"]["recipient"]
            row = conn.execute("UPDATE tasks SET payload=? WHERE task_id=? RETURNING *",
                               (_json(payload), lease.task.task_id)).fetchone()
            conn.execute("INSERT INTO task_events(task_id,kind,body) VALUES (?,'bot_assigned',?)",
                         (lease.task.task_id, _json({"from": payload["routed_from"], "to": bot_id})))
            return _lease(row)

    def web_turns(self, task_id: str) -> list[dict]:
        """Answer and question pairs that were complete when this web turn was submitted."""
        with self._db.connect() as conn:
            rows = conn.execute("""SELECT substr(json_extract(old.payload,'$.request'),1,1200) AS user,
                    substr(coalesce(json_extract(old.result,'$.summary'),json_extract(old.result,'$.answer'),
                        json_extract(old.pause_detail,'$.summary')),1,2400) AS assistant,
                    json_extract(old.payload,'$.bot_id') AS bot, old.task_id AS turn_id,
                    json_array_length(old.result,'$.mail_source.uids') AS listed_mail
                FROM tasks cur JOIN task_events start ON start.task_id=cur.task_id AND start.kind='submitted'
                JOIN tasks old ON json_extract(old.payload,'$.web_dialog.key')=json_extract(cur.payload,'$.web_dialog.key')
                JOIN task_events done ON done.task_id=old.task_id AND done.kind='status_changed'
                    AND json_extract(done.body,'$.status')=old.status AND done.cursor<start.cursor
                WHERE cur.task_id=? AND old.task_id!=cur.task_id
                    AND (json_extract(cur.payload,'$.routed_from') IS NULL OR
                         json_extract(old.payload,'$.bot_id') IN (json_extract(cur.payload,'$.routed_from'),
                                                                  json_extract(cur.payload,'$.bot_id')))
                    AND (old.status='completed' OR
                    (old.status='paused' AND json_extract(old.pause_detail,'$.kind') IN
                     ('clarification','connection_discovery','connection_identification','connection_authorization')))
                    AND assistant IS NOT NULL
                ORDER BY done.cursor DESC LIMIT 8""", (task_id,)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def connection_inventory(self, bot_id: str) -> list[dict]:
        """Public metadata for this bot, without account identifiers or encrypted credentials."""
        with self._db.connect() as conn:
            rows = conn.execute(
                """SELECT connector, provider, COUNT(*) AS accounts FROM connection_grants
                   WHERE bot_id=? GROUP BY connector, provider ORDER BY connector, provider""", (bot_id,),
            )
            return [dict(row) for row in rows]

    def connection_grants(self, bot_id: str, connector: str, provider: str) -> dict[str, bytes]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT account, ciphertext FROM connection_grants WHERE bot_id=? AND connector=? AND provider=?",
                (bot_id, connector, provider),
            )
            return {row["account"]: row["ciphertext"] for row in rows}

    def finish_connection(self, task_id: str, pause_version: int, *, connector: str, provider: str,
                          account: str, ciphertext: bytes, result: dict) -> Task:
        """Commit the verified binding and its completion receipt together."""
        with self._db.write() as conn:
            row = self._get(conn, task_id)
            task = _task(row)
            detail = task.pause_detail or {}
            if (task.status != "paused" or task.cancel_requested or task.pause_version != pause_version
                    or task.payload.get("kind") != "connection" or detail.get("kind") != "connection_authorization"
                    or detail.get("connector") != connector or detail["plan"]["provider"] != provider):
                raise TaskConflict("授权请求已失效，请刷新任务。")
            conn.execute(
                """INSERT INTO connection_grants VALUES (?,?,?,?,?) ON CONFLICT(bot_id,connector,provider,account)
                   DO UPDATE SET ciphertext=excluded.ciphertext""",
                (task.payload["bot_id"], connector, provider, account, ciphertext),
            )
            updated = conn.execute(
                "UPDATE tasks SET status='completed', result=?, pause_detail=NULL WHERE task_id=? RETURNING *",
                (_json(result), task_id),
            ).fetchone()
            return _task(updated)

    def has_pending_publication(self, source_thread: str) -> bool:
        with self._db.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM tasks WHERE json_extract(payload, '$.kind') = 'git_publication' "
                "AND status IN ('queued', 'running', 'paused') AND json_extract(payload, '$.source_thread') = ? LIMIT 1",
                (source_thread,),
            ).fetchone() is not None

    def known_submission(self, dedup_key: str) -> bool:
        with self._db.connect() as conn:
            return conn.execute("SELECT 1 FROM tasks WHERE dedup_key = ?", (dedup_key,)).fetchone() is not None

    def events(self, after: int = 0, *, task_id: str | None = None, limit: int = 100,
               web_owner: str | None = None) -> tuple[TaskEvent, ...]:
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Event cursor must be nonnegative and page size between 1 and 1000")
        with self._db.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM task_events WHERE cursor > ? AND (? IS NULL OR task_id = ?)
                   AND (? IS NULL OR EXISTS (SELECT 1 FROM web_task_scope s WHERE s.task_id=task_events.task_id
                       AND NOT s.mobile AND (s.owner IS NULL OR s.owner=?)))
                   ORDER BY cursor LIMIT ?""",
                (after, task_id, task_id, web_owner, web_owner, limit),
            )
            return tuple(_event(row) for row in rows)

    @staticmethod
    def _get(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown task: {task_id!r}")
        return row

    @staticmethod
    def _validate_duration(lease_seconds: float) -> None:
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("Lease duration must be a positive finite number of seconds")

    @staticmethod
    def _block_dependents(conn: sqlite3.Connection, task_id: str | None = None) -> None:
        conn.execute(
            """
            WITH RECURSIVE blocked(task_id) AS (
                SELECT task_id FROM tasks
                WHERE (status IN ('failed', 'cancelled')
                       OR (status = 'completed' AND json_extract(result, '$.status') = 'partial'))
                  AND (? IS NULL OR task_id = ?)
                UNION
                SELECT d.task_id FROM task_dependencies AS d JOIN blocked ON d.prerequisite = blocked.task_id
            )
            UPDATE tasks SET status = 'failed', error = 'A prerequisite failed or was cancelled'
            WHERE status = 'queued' AND task_id IN (SELECT task_id FROM blocked)
            """,
            (task_id, task_id),
        )

    @staticmethod
    def _live_lease(conn: sqlite3.Connection, lease: TaskLease, now: float) -> sqlite3.Row:
        row = conn.execute(
            """
            SELECT * FROM tasks WHERE task_id = ? AND status = 'running'
                AND lease_token = ? AND worker_id = ? AND lease_until > ?
            """,
            (lease.task.task_id, lease.token, lease.worker_id, now),
        ).fetchone()
        if row is None:
            raise LeaseLost(f"Worker {lease.worker_id!r} lost its lease for task {lease.task.task_id!r}")
        return row

    def _release(
        self,
        lease: TaskLease,
        status: TaskStatus,
        *,
        result: str | None = None,
        error: str | None = None,
        pause_detail: str | None = None,
        steer_version: int | None = None,
        useful_output: bool | None = None,
    ) -> Task:
        with self._db.write() as conn:
            current = self._live_lease(conn, lease, self._clock())
            if current["cancel_requested"]:
                status, result, error, pause_detail = "cancelled", None, None, None
            elif steer_version is not None and current["steer_version"] != steer_version:
                raise TaskSteered(f"A new steering command arrived for task {lease.task.task_id!r}")
            row = conn.execute(
                """
                UPDATE tasks SET status = ?, result = ?, error = ?, pause_detail = ?,
                    approval = CASE WHEN ? = 'paused' THEN NULL ELSE approval END,
                    pause_version = pause_version + ?,
                    worker_id = NULL, lease_token = NULL, lease_until = NULL
                WHERE task_id = ? RETURNING *
                """,
                (status, result, error, pause_detail, status, int(status == "paused"), lease.task.task_id),
            ).fetchone()
            authentication = _authentication_pause(_read_json(pause_detail)) if status == "paused" else None
            if authentication:
                browser = authentication["browser"]
                conn.execute(
                    "INSERT INTO task_events(task_id, kind, body) VALUES (?, 'browser_authentication', ?)",
                    (row["task_id"], _json({
                        "status": "paused", "pause_version": row["pause_version"],
                        "browser_version": browser["version"], "operator_action": browser["operator_action"],
                        "summary": browser["summary"],
                    })),
                )
            if status in {"failed", "cancelled"} or (
                status == "completed" and (parsed := _read_json(result)) is not None
                and isinstance(parsed, dict) and parsed.get("status") == "partial"
            ):
                self._block_dependents(conn, lease.task.task_id)
            if status in {"completed", "failed", "cancelled"}:
                linked = conn.execute("SELECT source_id FROM trigger_tasks WHERE task_id = ?", (lease.task.task_id,)).fetchone()
                if linked is not None:
                    outcome: ScheduleOutcome = (
                        "cancelled" if status == "cancelled" else "failed" if status == "failed" else
                        "unknown" if useful_output is None else "produced" if useful_output else "no_output"
                    )
                    observe(conn, linked["source_id"], f"task:{lease.task.task_id}", outcome,
                            now=self._clock(), task_id=lease.task.task_id)
            return _task(row)


def queue_for(state_dir: Path, *, stores: RuntimeStoreProvider | None = None) -> TaskQueue:
    private_state_directory(state_dir)
    if stores is not None:
        return stores.queue()
    return TaskQueue(state_dir.resolve() / "queue.sqlite")


def queued_task(state_dir: Path, task_id: str, *, stores: RuntimeStoreProvider | None = None) -> Task | None:
    if stores is not None:
        if not stores.has_queue():
            return None
        private_state_directory(state_dir)
        try:
            return stores.queue().get(task_id)
        except KeyError:
            return None
    root = state_dir.resolve()
    queue_db = root / "queue.sqlite"
    if not queue_db.is_file():
        return None
    private_state_directory(state_dir)
    try:
        return TaskQueue(queue_db).get(task_id)
    except KeyError:
        return None
