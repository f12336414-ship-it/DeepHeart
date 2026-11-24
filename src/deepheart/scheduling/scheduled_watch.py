from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

from deepheart.runtime.storage.store import _json


SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_watch (
    source_id TEXT PRIMARY KEY,
    threshold INTEGER NOT NULL,
    idle_streak INTEGER NOT NULL DEFAULT 0,
    incident_open INTEGER NOT NULL DEFAULT 0,
    last_output REAL
);
CREATE TABLE IF NOT EXISTS schedule_observations (
    source_id TEXT NOT NULL,
    observation_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    task_id TEXT,
    observed_at REAL NOT NULL,
    PRIMARY KEY (source_id, observation_id)
);
"""

ScheduleOutcome = Literal["queued", "overlap", "no_work", "no_output", "produced", "failed", "cancelled", "unknown"]
_OUTCOMES = {"queued", "overlap", "no_work", "no_output", "produced", "failed", "cancelled", "unknown"}
_IDLE = {"no_work", "no_output"}


class ScheduleConflict(ValueError):
    """An observation identifier was already recorded with different results."""


@dataclass(frozen=True, slots=True)
class ScheduleObservation:
    source_id: str
    observation_id: str
    outcome: ScheduleOutcome
    task_id: str | None


def observe(
    conn: sqlite3.Connection, source_id: str, observation_id: str, outcome: ScheduleOutcome, *,
    now: float, task_id: str | None = None, alert_after: int | None = None,
) -> ScheduleObservation:
    if (
        any(not value.strip() or len(value) > 180 or any(ord(char) < 32 for char in value) for value in (source_id, observation_id))
        or outcome not in _OUTCOMES
        or (alert_after is not None and (type(alert_after) is not int or not 1 <= alert_after <= 1000))
    ):
        raise ValueError("A schedule needs stable IDs, a supported outcome and an alert threshold between 1 and 1000")
    result = ScheduleObservation(source_id, observation_id, outcome, task_id)
    existing = conn.execute(
        "SELECT outcome, task_id FROM schedule_observations WHERE source_id = ? AND observation_id = ?",
        (source_id, observation_id),
    ).fetchone()
    if existing is not None:
        if (existing["outcome"], existing["task_id"]) != (outcome, task_id):
            raise ScheduleConflict("The scheduled observation already belongs to another outcome")
        return result
    conn.execute("INSERT OR IGNORE INTO schedule_watch (source_id, threshold) VALUES (?, ?)", (source_id, alert_after or 3))
    state = conn.execute("SELECT * FROM schedule_watch WHERE source_id = ?", (source_id,)).fetchone()
    threshold, streak = alert_after or state["threshold"], state["idle_streak"]
    incident, last_output = bool(state["incident_open"]), state["last_output"]
    kind = None
    if outcome in _IDLE:
        streak += 1
        if streak >= threshold and not incident:
            incident = True
            kind = "schedule_idle"
    elif outcome == "produced":
        if incident:
            kind = "schedule_recovered"
        streak, incident, last_output = 0, False, now
    elif outcome in {"failed", "cancelled", "unknown"} and not incident:
        streak = 0
    conn.execute("INSERT INTO schedule_observations VALUES (?, ?, ?, ?, ?)", (source_id, observation_id, outcome, task_id, now))
    conn.execute("UPDATE schedule_watch SET threshold=?, idle_streak=?, incident_open=?, last_output=? WHERE source_id=?",
                 (threshold, streak, incident, last_output, source_id))
    if kind is not None:
        conn.execute("INSERT INTO task_events(task_id, kind, body) VALUES (?, ?, ?)", (f"schedule:{source_id}", kind, _json({
            "source_id": source_id, "observation_id": observation_id, "outcome": outcome, "task_id": task_id,
            "consecutive_idle": streak, "threshold": threshold, "last_output_at": last_output,
        })))
    return result
