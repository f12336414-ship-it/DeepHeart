"""Persistent SQLite store for Muse bot heartbeats and managed local services."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from deepheart.runtime.storage.store import _SQLite
from deepheart.scheduling.notifications import identity

_MAX_ACTIVE_HEARTBEATS = 20
_MAX_INTERVAL_MINUTES = 10080
_MAX_CUSTOM_TOOLS_PER_BOT = 30
_MAX_CHANNEL_PROBES = 50
_MAX_PROBE_SEEN_PER_PROBE = 500
_MAX_GLOBAL_LESSONS = 200
_MAX_LLM_USAGE_ROWS = 10000
_LLM_USAGE_RETENTION_SECONDS = 14 * 86400.0
_SAFE_TOOL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}$")
_VALID_LESSON_CATEGORIES = frozenset({"browser", "script", "auth", "workflow", "general"})
_SAFE_LESSON_SCOPE_RE = re.compile(r"^[a-z0-9._:-]{1,120}$")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_-]{3,40}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_heartbeats (
    id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    binding TEXT,
    channel TEXT,
    interval_minutes INTEGER NOT NULL,
    prompt TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    next_run_at REAL NOT NULL,
    last_run_at REAL,
    last_status TEXT,
    last_summary TEXT,
    run_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    mode TEXT NOT NULL DEFAULT 'chat',
    active_start_hour INTEGER NOT NULL DEFAULT 9,
    active_end_hour INTEGER NOT NULL DEFAULT 23,
    max_posts_per_day INTEGER NOT NULL DEFAULT 0,
    max_engagements_per_day INTEGER NOT NULL DEFAULT 0,
    min_post_cooldown_minutes INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS bot_heartbeats_due ON bot_heartbeats (enabled, next_run_at);
CREATE TABLE IF NOT EXISTS bot_activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    heartbeat_id TEXT,
    day TEXT NOT NULL,
    action_type TEXT NOT NULL,
    goal TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    metrics_json TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS bot_activity_log_bot_day ON bot_activity_log (bot_id, day, created_at DESC);
CREATE TABLE IF NOT EXISTS bot_playbooks (
    bot_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    content TEXT NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'self',
    created_at REAL NOT NULL,
    PRIMARY KEY (bot_id, version)
);
CREATE INDEX IF NOT EXISTS bot_playbooks_latest ON bot_playbooks (bot_id, version DESC);
CREATE TABLE IF NOT EXISTS local_services (
    name TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    command TEXT NOT NULL,
    cwd TEXT NOT NULL,
    log_path TEXT NOT NULL,
    pid INTEGER,
    pgid INTEGER,
    status TEXT NOT NULL,
    started_at REAL,
    stopped_at REAL
);
CREATE TABLE IF NOT EXISTS custom_tools (
    tool_key TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    kind TEXT NOT NULL,
    project TEXT,
    command TEXT,
    url TEXT,
    session_name TEXT,
    created_at REAL NOT NULL,
    last_used_at REAL
);
CREATE INDEX IF NOT EXISTS custom_tools_by_bot ON custom_tools (bot_id, name);
CREATE TABLE IF NOT EXISTS channel_probes (
    probe_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    channel TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('http_feed', 'webhook', 'script')),
    target_bot_id TEXT NOT NULL,
    coordinator_bot_id TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    interval_seconds INTEGER NOT NULL DEFAULT 300,
    max_wakes_per_hour INTEGER NOT NULL DEFAULT 6,
    config_json TEXT NOT NULL DEFAULT '{}',
    next_check_at REAL NOT NULL,
    last_checked_at REAL,
    last_event_at REAL,
    last_status TEXT,
    last_summary TEXT,
    events_total INTEGER NOT NULL DEFAULT 0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS channel_probes_due ON channel_probes (enabled, kind, next_check_at);
CREATE TABLE IF NOT EXISTS channel_probe_seen (
    probe_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    seen_at REAL NOT NULL,
    emitted INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (probe_id, event_key)
);
CREATE INDEX IF NOT EXISTS channel_probe_seen_time ON channel_probe_seen (probe_id, seen_at DESC);
CREATE TABLE IF NOT EXISTS bot_delegations (
    delegation_id TEXT PRIMARY KEY,
    parent_task_id TEXT NOT NULL,
    child_task_id TEXT NOT NULL,
    from_bot_id TEXT NOT NULL,
    to_bot_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    result_summary TEXT,
    callback_task_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS bot_delegations_recent ON bot_delegations (created_at DESC);
CREATE INDEX IF NOT EXISTS bot_delegations_child ON bot_delegations (child_task_id);
CREATE TABLE IF NOT EXISTS bot_health_incidents (
    incident_key TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('healing', 'needs_boss', 'resolved')),
    error_code TEXT NOT NULL,
    summary TEXT NOT NULL,
    recovery_hint TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 1,
    heal_attempts INTEGER NOT NULL DEFAULT 0,
    max_heal_attempts INTEGER NOT NULL DEFAULT 2,
    last_heal_at REAL,
    last_notified_at REAL,
    notified_count INTEGER NOT NULL DEFAULT 0,
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS idx_bot_health_bot_status ON bot_health_incidents (bot_id, status, last_seen_at DESC);
CREATE TABLE IF NOT EXISTS bot_kpi_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    handle TEXT NOT NULL DEFAULT '',
    followers INTEGER NOT NULL DEFAULT 0,
    following INTEGER NOT NULL DEFAULT 0,
    posts_total INTEGER NOT NULL DEFAULT 0,
    avg_views REAL NOT NULL DEFAULT 0.0,
    total_views INTEGER NOT NULL DEFAULT 0,
    total_engagements INTEGER NOT NULL DEFAULT 0,
    metrics_json TEXT,
    recorded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_kpi_bot_time ON bot_kpi_snapshots (bot_id, channel, recorded_at DESC);
CREATE TABLE IF NOT EXISTS bot_experiments (
    experiment_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    track TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'x',
    hypothesis TEXT NOT NULL,
    success_criteria TEXT NOT NULL,
    stop_loss_hours INTEGER NOT NULL DEFAULT 48,
    stop_loss_posts INTEGER NOT NULL DEFAULT 5,
    status TEXT NOT NULL CHECK (status IN ('active', 'succeeded', 'failed', 'pivoted')),
    baseline_followers INTEGER NOT NULL DEFAULT 0,
    latest_followers INTEGER NOT NULL DEFAULT 0,
    posts_count INTEGER NOT NULL DEFAULT 0,
    avg_views REAL NOT NULL DEFAULT 0.0,
    verdict_note TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    ended_at REAL
);
CREATE INDEX IF NOT EXISTS idx_bot_experiments_bot_status ON bot_experiments (bot_id, status, started_at DESC);
CREATE TABLE IF NOT EXISTS bot_backlog_items (
    item_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    series_key TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('pending', 'in_progress', 'draft', 'done', 'cancelled')) DEFAULT 'pending',
    priority INTEGER NOT NULL DEFAULT 10,
    source TEXT NOT NULL DEFAULT 'owner',
    external_ref TEXT NOT NULL DEFAULT '',
    result_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_backlog_bot_status ON bot_backlog_items (bot_id, status, priority ASC, created_at ASC);
CREATE TABLE IF NOT EXISTS global_lessons (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT 'global',
    category TEXT NOT NULL DEFAULT 'general',
    symptom TEXT NOT NULL,
    fix TEXT NOT NULL,
    fingerprint TEXT NOT NULL UNIQUE,
    hit_count INTEGER NOT NULL DEFAULT 1,
    helpful_count INTEGER NOT NULL DEFAULT 0,
    source_bot_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('active', 'retired')) DEFAULT 'active',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_used_at REAL
);
CREATE INDEX IF NOT EXISTS idx_global_lessons_scope_status ON global_lessons (status, scope, hit_count DESC, updated_at DESC);
CREATE TABLE IF NOT EXISTS llm_usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    task_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    session_reused INTEGER NOT NULL DEFAULT 0,
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    response_chars INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_time_bot ON llm_usage_log (created_at DESC, bot_id, stage);
"""


def _row_dict(row: Any) -> dict[str, Any]:
    return dict(row)


def _service_dict(row: Any) -> dict[str, Any]:
    data = dict(row)
    try:
        data["command"] = json.loads(data["command"])
    except (TypeError, ValueError):
        data["command"] = []
    return data


def _tool_dict(row: Any) -> dict[str, Any]:
    data = dict(row)
    raw_cmd = data.get("command")
    if isinstance(raw_cmd, str) and raw_cmd:
        try:
            data["command"] = json.loads(raw_cmd)
        except (TypeError, ValueError):
            data["command"] = []
    else:
        data["command"] = []
    return data


def _probe_dict(row: Any) -> dict[str, Any]:
    data = dict(row)
    raw_cfg = data.pop("config_json", "{}")
    try:
        parsed = json.loads(raw_cfg) if isinstance(raw_cfg, str) and raw_cfg else {}
    except (TypeError, ValueError):
        parsed = {}
    data["config"] = parsed if isinstance(parsed, dict) else {}
    data["enabled"] = bool(data.get("enabled"))
    return data


def _normalize_lesson_scope(scope: str) -> str:
    raw = str(scope or "").strip().lower()
    if not raw or raw in {"global", "*"}:
        return "global"
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        raw = (parsed.hostname or "").strip().lower()
    else:
        raw = raw.split("/", 1)[0].split(":", 1)[0].strip()
    if raw.startswith("www.") and len(raw) > 4:
        raw = raw[4:]
    raw = raw.strip("./ ")
    if not raw or raw in {"global", "*"}:
        return "global"
    if _SAFE_LESSON_SCOPE_RE.fullmatch(raw):
        return raw
    return "global"


def _lesson_fingerprint(scope: str, category: str, symptom: str) -> str:
    normalized = re.sub(r"[\s\W_]+", " ", str(symptom or "")[:160].lower()).strip()
    return identity("global_lesson", scope, category, normalized)[:24]


def _lesson_tokens(text: str) -> set[str]:
    sample = str(text or "")[:400].lower()
    tokens: set[str] = set(_ASCII_TOKEN_RE.findall(sample))
    for run in _CJK_RUN_RE.findall(sample):
        for i in range(len(run) - 1):
            tokens.add(run[i : i + 2])
    return tokens


_HEARTBEAT_MIGRATIONS = (
    ("mode", "TEXT NOT NULL DEFAULT 'chat'"),
    ("active_start_hour", "INTEGER NOT NULL DEFAULT 9"),
    ("active_end_hour", "INTEGER NOT NULL DEFAULT 23"),
    ("max_posts_per_day", "INTEGER NOT NULL DEFAULT 0"),
    ("max_engagements_per_day", "INTEGER NOT NULL DEFAULT 0"),
    ("min_post_cooldown_minutes", "INTEGER NOT NULL DEFAULT 0"),
)


class MuseStore:
    """Durable store for Muse periodic bot heartbeats and local service processes."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self._db = _SQLite(self.state_dir / "muse.sqlite", _SCHEMA)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        with self._db.write() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(bot_heartbeats)")}
            for col_name, col_def in _HEARTBEAT_MIGRATIONS:
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE bot_heartbeats ADD COLUMN {col_name} {col_def}")
            log_cols = {r[1] for r in conn.execute("PRAGMA table_info(bot_activity_log)")}
            if "metrics_json" not in log_cols:
                conn.execute("ALTER TABLE bot_activity_log ADD COLUMN metrics_json TEXT")

    def upsert_heartbeat(
        self,
        bot_id: str,
        prompt: str,
        interval_minutes: int,
        *,
        binding: str | None = None,
        channel: str | None = None,
        mode: str = "chat",
        active_start_hour: int = 9,
        active_end_hour: int = 23,
        max_posts_per_day: int = 0,
        max_engagements_per_day: int = 0,
        min_post_cooldown_minutes: int = 0,
        next_run_at: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_bot = bot_id.strip()
        clean_prompt = prompt.strip()
        if not clean_bot or not clean_prompt:
            raise ValueError("心跳需要有效的 Bot 编号和提示内容。")
        if type(interval_minutes) is not int or not (1 <= interval_minutes <= _MAX_INTERVAL_MINUTES):
            raise ValueError(f"心跳间隔必须在 1 到 {_MAX_INTERVAL_MINUTES} 分钟之间。")
        if mode not in {"chat", "autonomous"}:
            raise ValueError("心跳模式必须是 chat 或 autonomous。")
        if not (0 <= active_start_hour <= 23) or not (1 <= active_end_hour <= 24) or active_start_hour == active_end_hour:
            raise ValueError("活跃时段起止小时无效。")
        if not (0 <= max_posts_per_day <= 500) or not (0 <= max_engagements_per_day <= 1000) or not (0 <= min_post_cooldown_minutes <= 720):
            raise ValueError("每日限额或冷却参数超出合法范围。")
        ts = time.time() if now is None else float(now)
        hb_id = identity("heartbeat", clean_bot, binding or "web", clean_prompt)[:24]
        next_run = float(next_run_at) if next_run_at is not None else ts + interval_minutes * 60.0
        with self._db.write() as conn:
            if mode == "autonomous":
                existing_auto = conn.execute(
                    """
                    SELECT id FROM bot_heartbeats
                    WHERE bot_id = ? AND COALESCE(binding, '') = COALESCE(?, '') AND mode = 'autonomous'
                    ORDER BY enabled DESC, created_at DESC LIMIT 1
                    """,
                    (clean_bot, binding),
                ).fetchone()
                if existing_auto is not None:
                    hb_id = existing_auto["id"]
            existing = conn.execute("SELECT id, enabled FROM bot_heartbeats WHERE id = ?", (hb_id,)).fetchone()
            if existing is None or not existing["enabled"]:
                active = conn.execute("SELECT count(*) FROM bot_heartbeats WHERE enabled = 1").fetchone()[0]
                if active >= _MAX_ACTIVE_HEARTBEATS:
                    raise ValueError(f"最多同时启用 {_MAX_ACTIVE_HEARTBEATS} 个定时心跳。")
            conn.execute(
                """
                INSERT INTO bot_heartbeats (
                    id, bot_id, binding, channel, interval_minutes, prompt, enabled,
                    next_run_at, last_run_at, last_status, last_summary, run_count, created_at,
                    mode, active_start_hour, active_end_hour, max_posts_per_day, max_engagements_per_day, min_post_cooldown_minutes
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, NULL, NULL, NULL, 0, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    binding = excluded.binding,
                    channel = excluded.channel,
                    interval_minutes = excluded.interval_minutes,
                    prompt = excluded.prompt,
                    enabled = 1,
                    next_run_at = excluded.next_run_at,
                    mode = excluded.mode,
                    active_start_hour = excluded.active_start_hour,
                    active_end_hour = excluded.active_end_hour,
                    max_posts_per_day = excluded.max_posts_per_day,
                    max_engagements_per_day = excluded.max_engagements_per_day,
                    min_post_cooldown_minutes = excluded.min_post_cooldown_minutes
                """,
                (
                    hb_id, clean_bot, binding, channel, interval_minutes, clean_prompt, next_run, ts,
                    mode, active_start_hour, active_end_hour, max_posts_per_day, max_engagements_per_day, min_post_cooldown_minutes,
                ),
            )
            row = conn.execute("SELECT * FROM bot_heartbeats WHERE id = ?", (hb_id,)).fetchone()
            return _row_dict(row)

    def list_heartbeats(self, *, bot_id: str | None = None) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            if bot_id:
                rows = conn.execute(
                    "SELECT * FROM bot_heartbeats WHERE bot_id = ? ORDER BY created_at DESC, id",
                    (bot_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM bot_heartbeats ORDER BY created_at DESC, id").fetchall()
            return [_row_dict(r) for r in rows]

    def get_heartbeat(self, heartbeat_id: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute("SELECT * FROM bot_heartbeats WHERE id = ?", (heartbeat_id,)).fetchone()
            return _row_dict(row) if row is not None else None

    def set_enabled(self, heartbeat_id: str, enabled: bool, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            row = conn.execute("SELECT * FROM bot_heartbeats WHERE id = ?", (heartbeat_id,)).fetchone()
            if row is None:
                return None
            if enabled and not row["enabled"]:
                active = conn.execute("SELECT count(*) FROM bot_heartbeats WHERE enabled = 1").fetchone()[0]
                if active >= _MAX_ACTIVE_HEARTBEATS:
                    raise ValueError(f"最多同时启用 {_MAX_ACTIVE_HEARTBEATS} 个定时心跳。")
            next_run = ts + int(row["interval_minutes"]) * 60.0 if enabled else row["next_run_at"]
            updated = conn.execute(
                "UPDATE bot_heartbeats SET enabled = ?, next_run_at = ? WHERE id = ? RETURNING *",
                (1 if enabled else 0, next_run, heartbeat_id),
            ).fetchone()
            return _row_dict(updated) if updated is not None else None

    def delete_heartbeat(self, heartbeat_id: str) -> bool:
        with self._db.write() as conn:
            cur = conn.execute("DELETE FROM bot_heartbeats WHERE id = ?", (heartbeat_id,))
            return cur.rowcount > 0

    def claim_due(self, now: float | None = None, *, limit: int = 8) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            rows = conn.execute(
                """
                SELECT * FROM bot_heartbeats
                WHERE enabled = 1 AND next_run_at <= ?
                ORDER BY next_run_at ASC, id ASC
                LIMIT ?
                """,
                (ts, max(1, int(limit))),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            for row in rows:
                next_run = ts + int(row["interval_minutes"]) * 60.0
                conn.execute(
                    "UPDATE bot_heartbeats SET next_run_at = ? WHERE id = ? AND enabled = 1 AND next_run_at = ?",
                    (next_run, row["id"], row["next_run_at"]),
                )
                item = _row_dict(row)
                item["next_run_at"] = next_run
                claimed.append(item)
            return claimed

    def record_run(self, heartbeat_id: str, *, status: str, summary: str, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            conn.execute(
                """
                UPDATE bot_heartbeats
                SET run_count = run_count + 1,
                    last_run_at = ?,
                    last_status = ?,
                    last_summary = ?
                WHERE id = ?
                """,
                (ts, status, summary[:2000], heartbeat_id),
            )

    def mark_heartbeat_healed(
        self,
        heartbeat_id: str,
        *,
        summary: str,
        now: float | None = None,
        reschedule_soon_seconds: int | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            conn.execute(
                """
                UPDATE bot_heartbeats
                SET last_run_at = ?,
                    last_status = 'ok',
                    last_summary = ?
                WHERE id = ?
                """,
                (ts, summary[:2000], heartbeat_id),
            )
            if reschedule_soon_seconds is not None and reschedule_soon_seconds >= 0:
                soon = ts + float(reschedule_soon_seconds)
                conn.execute(
                    """
                    UPDATE bot_heartbeats
                    SET next_run_at = CASE WHEN next_run_at > ? THEN ? ELSE next_run_at END
                    WHERE id = ? AND enabled = 1
                    """,
                    (soon, soon, heartbeat_id),
                )

    def reschedule_next_run(self, heartbeat_id: str, next_run_at: float) -> None:
        with self._db.write() as conn:
            conn.execute(
                "UPDATE bot_heartbeats SET next_run_at = ? WHERE id = ? AND enabled = 1",
                (float(next_run_at), heartbeat_id),
            )

    def update_heartbeat_schedule(
        self,
        heartbeat_id: str,
        *,
        active_start_hour: int,
        active_end_hour: int,
        interval_minutes: int | None = None,
        enabled: bool | None = None,
        wake_soon: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if not (0 <= active_start_hour <= 23) or not (1 <= active_end_hour <= 24) or active_start_hour == active_end_hour:
            raise ValueError("活跃时段起止小时无效。")
        if interval_minutes is not None and (
            type(interval_minutes) is not int or not (1 <= interval_minutes <= _MAX_INTERVAL_MINUTES)
        ):
            raise ValueError(f"心跳间隔必须在 1 到 {_MAX_INTERVAL_MINUTES} 分钟之间。")
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            row = conn.execute("SELECT * FROM bot_heartbeats WHERE id = ?", (heartbeat_id,)).fetchone()
            if row is None:
                return None
            new_interval = interval_minutes if interval_minutes is not None else int(row["interval_minutes"])
            new_enabled = int(bool(enabled)) if enabled is not None else int(row["enabled"])
            if enabled is True and not row["enabled"]:
                active = conn.execute("SELECT count(*) FROM bot_heartbeats WHERE enabled = 1").fetchone()[0]
                if active >= _MAX_ACTIVE_HEARTBEATS:
                    raise ValueError(f"最多同时启用 {_MAX_ACTIVE_HEARTBEATS} 个定时心跳。")
            conn.execute(
                """
                UPDATE bot_heartbeats
                SET active_start_hour = ?,
                    active_end_hour = ?,
                    interval_minutes = ?,
                    enabled = ?
                WHERE id = ?
                """,
                (active_start_hour, active_end_hour, new_interval, new_enabled, heartbeat_id),
            )
            if wake_soon and new_enabled == 1:
                soon = ts + 30.0
                conn.execute(
                    """
                    UPDATE bot_heartbeats
                    SET next_run_at = CASE WHEN next_run_at > ? THEN ? ELSE next_run_at END,
                        last_status = CASE WHEN last_status = 'sleep' THEN 'ok' ELSE last_status END,
                        last_summary = CASE WHEN last_status = 'sleep' THEN '作息已调整，已起身返岗待命。' ELSE last_summary END
                    WHERE id = ?
                    """,
                    (soon, soon, heartbeat_id),
                )
            updated = conn.execute("SELECT * FROM bot_heartbeats WHERE id = ?", (heartbeat_id,)).fetchone()
            return _row_dict(updated) if updated is not None else None

    def log_activity(
        self,
        bot_id: str,
        *,
        heartbeat_id: str | None,
        action_type: str,
        goal: str,
        status: str,
        summary: str,
        metrics: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        metrics_raw = json.dumps(metrics, ensure_ascii=False)[:2000] if metrics is not None else None
        with self._db.write() as conn:
            conn.execute(
                """
                INSERT INTO bot_activity_log (
                    bot_id, heartbeat_id, day, action_type, goal, status, summary, metrics_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (bot_id.strip(), heartbeat_id, day, action_type, goal[:1000], status, summary[:2000], metrics_raw, ts),
            )

    def get_playbook(self, bot_id: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM bot_playbooks WHERE bot_id = ? ORDER BY version DESC LIMIT 1",
                (bot_id.strip(),),
            ).fetchone()
            return _row_dict(row) if row is not None else None

    def list_playbook_versions(self, bot_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_playbooks WHERE bot_id = ? ORDER BY version DESC LIMIT ?",
                (bot_id.strip(), max(1, int(limit))),
            ).fetchall()
            return [_row_dict(r) for r in rows]

    def update_playbook(
        self,
        bot_id: str,
        content: str,
        *,
        reason: str = "自我复盘更新",
        source: str = "self",
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_bot = bot_id.strip()
        clean_content = content.strip()
        clean_reason = reason.strip() or "自我复盘更新"
        if not clean_bot or not clean_content or len(clean_content) > 4000:
            raise ValueError("Playbook 需要有效的 Bot 编号和 1–4000 字内容。")
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            next_ver = conn.execute(
                "SELECT coalesce(max(version), 0) + 1 FROM bot_playbooks WHERE bot_id = ?",
                (clean_bot,),
            ).fetchone()[0]
            row = conn.execute(
                """
                INSERT INTO bot_playbooks (bot_id, version, content, reason, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                RETURNING *
                """,
                (clean_bot, int(next_ver), clean_content, clean_reason[:300], source.strip() or "self", ts),
            ).fetchone()
            return _row_dict(row)

    def rollback_playbook(
        self,
        bot_id: str,
        target_version: int | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        clean_bot = bot_id.strip()
        with self._db.connect() as conn:
            if target_version is None:
                rows = conn.execute(
                    "SELECT * FROM bot_playbooks WHERE bot_id = ? ORDER BY version DESC LIMIT 2",
                    (clean_bot,),
                ).fetchall()
                target = rows[1] if len(rows) >= 2 else None
            else:
                target = conn.execute(
                    "SELECT * FROM bot_playbooks WHERE bot_id = ? AND version = ?",
                    (clean_bot, int(target_version)),
                ).fetchone()
        if target is None:
            return None
        return self.update_playbook(
            clean_bot,
            target["content"],
            reason=f"回滚至 v{target['version']}",
            source="rollback",
            now=now,
        )

    def recent_activities(self, bot_id: str, *, limit: int = 12) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_activity_log WHERE bot_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                (bot_id.strip(), max(1, int(limit))),
            ).fetchall()
            return [_row_dict(r) for r in rows]

    def recent_published_posts(
        self,
        bot_id: str,
        *,
        days: int = 30,
        limit: int = 30,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent published social posts/events (including event-triggered X posts) within N days."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(1, int(days)) * 86400.0
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM bot_activity_log
                WHERE bot_id = ? AND created_at >= ? AND status = 'ok'
                  AND (
                    action_type = 'post'
                    OR summary LIKE '%x.com/%/status/%'
                    OR summary LIKE '%twitter.com/%/status/%'
                  )
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (bot_id.strip(), cutoff, max(1, int(limit))),
            ).fetchall()
            return [_row_dict(r) for r in rows]

    def recent_activities_all(self, *, limit: int = 30) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_activity_log ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [_row_dict(r) for r in rows]

    def today_activity_stats(self, bot_id: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        clean_bot = bot_id.strip()
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT action_type, status, created_at FROM bot_activity_log WHERE bot_id = ? AND day = ? ORDER BY created_at DESC, id DESC",
                (clean_bot, day),
            ).fetchall()
            last_post_row = conn.execute(
                "SELECT created_at FROM bot_activity_log WHERE bot_id = ? AND action_type = 'post' AND status = 'ok' ORDER BY created_at DESC, id DESC LIMIT 1",
                (clean_bot,),
            ).fetchone()
        posts = sum(1 for r in rows if r["action_type"] == "post" and r["status"] == "ok")
        engagements = sum(1 for r in rows if r["action_type"] == "engage" and r["status"] == "ok")
        browses = sum(1 for r in rows if r["action_type"] in {"browse", "research"} and r["status"] == "ok")
        reviews = sum(1 for r in rows if r["action_type"] == "review" and r["status"] == "ok")
        rests = sum(1 for r in rows if r["action_type"] == "rest")
        minutes_since_last_post = round((ts - float(last_post_row["created_at"])) / 60.0, 1) if last_post_row else None
        return {
            "day": day,
            "posts": posts,
            "engagements": engagements,
            "browses": browses,
            "reviews": reviews,
            "rests": rests,
            "total": len(rows),
            "minutes_since_last_post": minutes_since_last_post,
        }

    def upsert_service(
        self,
        name: str,
        project: str,
        command: list[str] | tuple[str, ...],
        cwd: str | Path,
        log_path: str | Path,
        *,
        pid: int | None,
        pgid: int | None,
        status: str = "running",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            row = conn.execute(
                """
                INSERT INTO local_services (name, project, command, cwd, log_path, pid, pgid, status, started_at, stopped_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(name) DO UPDATE SET
                    project = excluded.project,
                    command = excluded.command,
                    cwd = excluded.cwd,
                    log_path = excluded.log_path,
                    pid = excluded.pid,
                    pgid = excluded.pgid,
                    status = excluded.status,
                    started_at = excluded.started_at,
                    stopped_at = NULL
                RETURNING *
                """,
                (name, project, json.dumps(list(command), ensure_ascii=False), str(cwd), str(log_path), pid, pgid, status, ts),
            ).fetchone()
            return _service_dict(row)

    def get_service(self, name: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute("SELECT * FROM local_services WHERE name = ?", (name,)).fetchone()
            return _service_dict(row) if row is not None else None

    def list_services(self) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute("SELECT * FROM local_services ORDER BY started_at DESC, name ASC").fetchall()
            return [_service_dict(r) for r in rows]

    def mark_stopped(self, name: str, *, status: str = "stopped", now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            row = conn.execute(
                "UPDATE local_services SET status = ?, stopped_at = ? WHERE name = ? RETURNING *",
                (status, ts, name),
            ).fetchone()
            return _service_dict(row) if row is not None else None

    def upsert_custom_tool(
        self,
        bot_id: str,
        name: str,
        description: str,
        kind: str,
        *,
        project: str | None = None,
        command: list[str] | tuple[str, ...] | None = None,
        url: str | None = None,
        session_name: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_bot = bot_id.strip()
        clean_name = name.strip()
        clean_desc = description.strip()
        if not clean_bot or not _SAFE_TOOL_RE.fullmatch(clean_name) or not clean_desc:
            raise ValueError("自定义工具需要合法的名称、描述和所属 Bot。")
        if kind not in {"script", "browser"}:
            raise ValueError("自定义工具类型必须是 script 或 browser。")
        if kind == "browser" and not (url and url.strip()):
            raise ValueError("浏览器自定义工具需要提供目标 URL。")
        if kind == "script" and (not project or not command):
            raise ValueError("脚本自定义工具需要提供项目名与执行命令。")
        ts = time.time() if now is None else float(now)
        tool_key = f"{clean_bot}:{clean_name}"
        encoded_cmd = json.dumps(list(command), ensure_ascii=False) if command else None
        with self._db.write() as conn:
            existing = conn.execute("SELECT 1 FROM custom_tools WHERE tool_key = ?", (tool_key,)).fetchone()
            if existing is None:
                count = conn.execute("SELECT count(*) FROM custom_tools WHERE bot_id = ?", (clean_bot,)).fetchone()[0]
                if count >= _MAX_CUSTOM_TOOLS_PER_BOT:
                    raise ValueError(f"每个 Bot 最多注册 {_MAX_CUSTOM_TOOLS_PER_BOT} 个自定义工具。")
            row = conn.execute(
                """
                INSERT INTO custom_tools (
                    tool_key, bot_id, name, description, kind, project, command, url, session_name, created_at, last_used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(tool_key) DO UPDATE SET
                    description = excluded.description,
                    kind = excluded.kind,
                    project = excluded.project,
                    command = excluded.command,
                    url = excluded.url,
                    session_name = excluded.session_name
                RETURNING *
                """,
                (tool_key, clean_bot, clean_name, clean_desc, kind, project, encoded_cmd, url, session_name, ts),
            ).fetchone()
            return _tool_dict(row)

    def list_custom_tools(self, *, bot_id: str | None = None) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            if bot_id:
                rows = conn.execute(
                    "SELECT * FROM custom_tools WHERE bot_id = ? ORDER BY created_at DESC, name ASC",
                    (bot_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM custom_tools ORDER BY created_at DESC, name ASC").fetchall()
            return [_tool_dict(r) for r in rows]

    def get_custom_tool(self, bot_id: str, name: str) -> dict[str, Any] | None:
        tool_key = f"{bot_id.strip()}:{name.strip()}"
        with self._db.connect() as conn:
            row = conn.execute("SELECT * FROM custom_tools WHERE tool_key = ?", (tool_key,)).fetchone()
            return _tool_dict(row) if row is not None else None

    def mark_custom_tool_used(self, bot_id: str, name: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        tool_key = f"{bot_id.strip()}:{name.strip()}"
        with self._db.write() as conn:
            conn.execute("UPDATE custom_tools SET last_used_at = ? WHERE tool_key = ?", (ts, tool_key))

    def delete_custom_tool(self, bot_id: str, name: str) -> bool:
        tool_key = f"{bot_id.strip()}:{name.strip()}"
        with self._db.write() as conn:
            cur = conn.execute("DELETE FROM custom_tools WHERE tool_key = ?", (tool_key,))
            return cur.rowcount > 0

    def upsert_probe(
        self,
        probe_id: str,
        *,
        name: str,
        channel: str,
        kind: str,
        target_bot_id: str,
        coordinator_bot_id: str | None = "dafeiyu",
        enabled: bool = True,
        interval_seconds: int = 300,
        max_wakes_per_hour: int = 6,
        config: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_id = probe_id.strip()
        clean_name = name.strip()
        clean_channel = channel.strip()
        clean_target = target_bot_id.strip()
        clean_coord = coordinator_bot_id.strip() if isinstance(coordinator_bot_id, str) and coordinator_bot_id.strip() else None
        if not _SAFE_TOOL_RE.fullmatch(clean_id):
            raise ValueError("探针 ID 仅允许字母、数字、下划线与短横线（1–49 字符）。")
        if not clean_name or not clean_channel or not clean_target:
            raise ValueError("探针需要有效的名称、渠道名与目标 Bot。")
        if kind not in {"http_feed", "webhook", "script"}:
            raise ValueError("探针类型必须是 http_feed、webhook 或 script。")
        clamped_interval = max(30, min(86400, int(interval_seconds)))
        clamped_wakes = max(1, min(60, int(max_wakes_per_hour)))
        cfg_json = json.dumps(dict(config or {}), ensure_ascii=False)
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            existing = conn.execute("SELECT 1 FROM channel_probes WHERE probe_id = ?", (clean_id,)).fetchone()
            if existing is None:
                total = conn.execute("SELECT count(*) FROM channel_probes").fetchone()[0]
                if total >= _MAX_CHANNEL_PROBES:
                    raise ValueError(f"最多注册 {_MAX_CHANNEL_PROBES} 个渠道探针。")
            row = conn.execute(
                """
                INSERT INTO channel_probes (
                    probe_id, name, channel, kind, target_bot_id, coordinator_bot_id,
                    enabled, interval_seconds, max_wakes_per_hour, config_json,
                    next_check_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(probe_id) DO UPDATE SET
                    name = excluded.name,
                    channel = excluded.channel,
                    kind = excluded.kind,
                    target_bot_id = excluded.target_bot_id,
                    coordinator_bot_id = excluded.coordinator_bot_id,
                    enabled = excluded.enabled,
                    interval_seconds = excluded.interval_seconds,
                    max_wakes_per_hour = excluded.max_wakes_per_hour,
                    config_json = excluded.config_json
                RETURNING *
                """,
                (
                    clean_id,
                    clean_name[:120],
                    clean_channel[:48],
                    kind,
                    clean_target,
                    clean_coord,
                    1 if enabled else 0,
                    clamped_interval,
                    clamped_wakes,
                    cfg_json,
                    ts,
                    ts,
                ),
            ).fetchone()
            return _probe_dict(row)

    def get_probe(self, probe_id: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute("SELECT * FROM channel_probes WHERE probe_id = ?", (probe_id.strip(),)).fetchone()
            return _probe_dict(row) if row is not None else None

    def list_probes(self, *, target_bot_id: str | None = None, enabled_only: bool = False) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if target_bot_id:
            clauses.append("target_bot_id = ?")
            params.append(target_bot_id.strip())
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM channel_probes {where} ORDER BY enabled DESC, created_at ASC, probe_id ASC",
                tuple(params),
            ).fetchall()
            return [_probe_dict(r) for r in rows]

    def set_probe_enabled(self, probe_id: str, enabled: bool, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            if enabled:
                row = conn.execute(
                    "UPDATE channel_probes SET enabled = 1, next_check_at = ? WHERE probe_id = ? RETURNING *",
                    (ts, probe_id.strip()),
                ).fetchone()
            else:
                row = conn.execute(
                    "UPDATE channel_probes SET enabled = 0 WHERE probe_id = ? RETURNING *",
                    (probe_id.strip(),),
                ).fetchone()
            return _probe_dict(row) if row is not None else None

    def delete_probe(self, probe_id: str) -> bool:
        clean_id = probe_id.strip()
        with self._db.write() as conn:
            conn.execute("DELETE FROM channel_probe_seen WHERE probe_id = ?", (clean_id,))
            cur = conn.execute("DELETE FROM channel_probes WHERE probe_id = ?", (clean_id,))
            return cur.rowcount > 0

    def claim_due_probes(self, *, now: float | None = None, limit: int = 2) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            rows = conn.execute(
                """
                SELECT * FROM channel_probes
                WHERE enabled = 1 AND kind != 'webhook' AND next_check_at <= ?
                ORDER BY next_check_at ASC, probe_id ASC
                LIMIT ?
                """,
                (ts, max(1, int(limit))),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            for row in rows:
                interval = max(30, int(row["interval_seconds"]) if row["interval_seconds"] is not None else 300)
                next_check = ts + interval
                conn.execute(
                    "UPDATE channel_probes SET next_check_at = ? WHERE probe_id = ? AND enabled = 1 AND next_check_at = ?",
                    (next_check, row["probe_id"], row["next_check_at"]),
                )
                item = _probe_dict(row)
                item["next_check_at"] = next_check
                claimed.append(item)
            return claimed

    def record_probe_check(
        self,
        probe_id: str,
        *,
        status: str,
        summary: str,
        had_event: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        clean_id = probe_id.strip()
        is_err = status == "error"
        with self._db.write() as conn:
            row = conn.execute(
                """
                UPDATE channel_probes
                SET last_checked_at = ?,
                    last_status = ?,
                    last_summary = ?,
                    last_event_at = CASE WHEN ? THEN ? ELSE last_event_at END,
                    events_total = events_total + CASE WHEN ? THEN 1 ELSE 0 END,
                    consecutive_errors = CASE WHEN ? THEN consecutive_errors + 1 ELSE 0 END
                WHERE probe_id = ?
                RETURNING *
                """,
                (
                    ts,
                    status[:48],
                    summary[:400],
                    1 if had_event else 0,
                    ts,
                    1 if had_event else 0,
                    1 if is_err else 0,
                    clean_id,
                ),
            ).fetchone()
            return _probe_dict(row) if row is not None else None

    def count_probe_seen(self, probe_id: str) -> int:
        with self._db.connect() as conn:
            return int(conn.execute("SELECT count(*) FROM channel_probe_seen WHERE probe_id = ?", (probe_id.strip(),)).fetchone()[0])

    def is_probe_seen(self, probe_id: str, event_key: str) -> bool:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM channel_probe_seen WHERE probe_id = ? AND event_key = ?",
                (probe_id.strip(), event_key.strip()),
            ).fetchone()
            return row is not None

    def count_probe_wakes_since(self, probe_id: str, since_ts: float) -> int:
        with self._db.connect() as conn:
            return int(
                conn.execute(
                    "SELECT count(*) FROM channel_probe_seen WHERE probe_id = ? AND emitted = 1 AND seen_at >= ?",
                    (probe_id.strip(), float(since_ts)),
                ).fetchone()[0]
            )

    def mark_probe_seen(
        self,
        probe_id: str,
        event_key: str,
        *,
        emitted: bool = True,
        now: float | None = None,
    ) -> bool:
        ts = time.time() if now is None else float(now)
        clean_probe = probe_id.strip()
        clean_key = event_key.strip()[:120]
        with self._db.write() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO channel_probe_seen (probe_id, event_key, seen_at, emitted)
                VALUES (?, ?, ?, ?)
                """,
                (clean_probe, clean_key, ts, 1 if emitted else 0),
            )
            inserted = cur.rowcount > 0
            if inserted:
                total = conn.execute("SELECT count(*) FROM channel_probe_seen WHERE probe_id = ?", (clean_probe,)).fetchone()[0]
                if total > _MAX_PROBE_SEEN_PER_PROBE:
                    conn.execute(
                        """
                        DELETE FROM channel_probe_seen
                        WHERE probe_id = ? AND event_key IN (
                            SELECT event_key FROM channel_probe_seen
                            WHERE probe_id = ?
                            ORDER BY seen_at DESC, event_key DESC
                            LIMIT -1 OFFSET ?
                        )
                        """,
                        (clean_probe, clean_probe, _MAX_PROBE_SEEN_PER_PROBE),
                    )
            return inserted

    def create_delegation(
        self,
        delegation_id: str,
        *,
        parent_task_id: str,
        child_task_id: str,
        from_bot_id: str,
        to_bot_id: str,
        channel: str,
        goal: str,
        status: str = "queued",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            row = conn.execute(
                """
                INSERT INTO bot_delegations (
                    delegation_id, parent_task_id, child_task_id, from_bot_id, to_bot_id,
                    channel, goal, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(delegation_id) DO UPDATE SET
                    status = excluded.status,
                    updated_at = excluded.updated_at
                RETURNING *
                """,
                (
                    delegation_id.strip(),
                    parent_task_id.strip(),
                    child_task_id.strip(),
                    from_bot_id.strip(),
                    to_bot_id.strip(),
                    channel.strip()[:48],
                    goal.strip()[:1200],
                    status,
                    ts,
                    ts,
                ),
            ).fetchone()
            return _row_dict(row)

    def get_delegation_by_child(self, child_task_id: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM bot_delegations WHERE child_task_id = ?",
                (child_task_id.strip(),),
            ).fetchone()
            return _row_dict(row) if row is not None else None

    def update_delegation_by_child(
        self,
        child_task_id: str,
        *,
        status: str,
        result_summary: str | None = None,
        callback_task_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            row = conn.execute(
                """
                UPDATE bot_delegations
                SET status = ?,
                    result_summary = coalesce(?, result_summary),
                    callback_task_id = coalesce(?, callback_task_id),
                    updated_at = ?
                WHERE child_task_id = ?
                RETURNING *
                """,
                (
                    status,
                    result_summary[:1000] if result_summary is not None else None,
                    callback_task_id,
                    ts,
                    child_task_id.strip(),
                ),
            ).fetchone()
            return _row_dict(row) if row is not None else None

    def list_delegations(self, *, limit: int = 20, bot_id: str | None = None) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            if bot_id:
                clean_bot = bot_id.strip()
                rows = conn.execute(
                    """
                    SELECT * FROM bot_delegations
                    WHERE from_bot_id = ? OR to_bot_id = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (clean_bot, clean_bot, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bot_delegations ORDER BY created_at DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            return [_row_dict(r) for r in rows]

    def get_health_incident(self, incident_key: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM bot_health_incidents WHERE incident_key = ?",
                (incident_key.strip(),),
            ).fetchone()
            return _row_dict(row) if row is not None else None

    def record_health_failure(
        self,
        incident_key: str,
        *,
        bot_id: str,
        source_kind: str,
        source_id: str,
        error_code: str,
        summary: str,
        recovery_hint: str = "",
        severity: str = "sick",
        max_heal_attempts: int = 2,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        key = incident_key.strip()
        clean_bot = bot_id.strip()
        clean_summary = summary.strip()[:600]
        clean_hint = recovery_hint.strip()[:400]
        limit = max(0, int(max_heal_attempts))
        with self._db.write() as conn:
            existing = conn.execute(
                "SELECT * FROM bot_health_incidents WHERE incident_key = ?",
                (key,),
            ).fetchone()
            if existing is None or existing["status"] == "resolved":
                status = "needs_boss" if limit <= 0 else "healing"
                row = conn.execute(
                    """
                    INSERT INTO bot_health_incidents (
                        incident_key, bot_id, source_kind, source_id, severity, status,
                        error_code, summary, recovery_hint, consecutive_failures,
                        heal_attempts, max_heal_attempts, last_heal_at, last_notified_at,
                        notified_count, first_seen_at, last_seen_at, resolved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, NULL, NULL, 0, ?, ?, NULL)
                    ON CONFLICT(incident_key) DO UPDATE SET
                        bot_id = excluded.bot_id,
                        source_kind = excluded.source_kind,
                        source_id = excluded.source_id,
                        severity = excluded.severity,
                        status = excluded.status,
                        error_code = excluded.error_code,
                        summary = excluded.summary,
                        recovery_hint = excluded.recovery_hint,
                        consecutive_failures = 1,
                        heal_attempts = 0,
                        max_heal_attempts = excluded.max_heal_attempts,
                        last_heal_at = NULL,
                        last_notified_at = NULL,
                        notified_count = 0,
                        first_seen_at = excluded.first_seen_at,
                        last_seen_at = excluded.last_seen_at,
                        resolved_at = NULL
                    RETURNING *
                    """,
                    (
                        key,
                        clean_bot,
                        source_kind.strip()[:48],
                        source_id.strip()[:120],
                        severity.strip()[:24],
                        status,
                        error_code.strip()[:64],
                        clean_summary,
                        clean_hint,
                        limit,
                        ts,
                        ts,
                    ),
                ).fetchone()
                return _row_dict(row)

            eff_max = min(int(existing["max_heal_attempts"]), limit)
            heal_attempts = int(existing["heal_attempts"])
            next_status = "needs_boss" if (eff_max <= 0 or heal_attempts >= eff_max or existing["status"] == "needs_boss") else "healing"
            row = conn.execute(
                """
                UPDATE bot_health_incidents
                SET severity = ?,
                    status = ?,
                    error_code = ?,
                    summary = ?,
                    recovery_hint = ?,
                    consecutive_failures = consecutive_failures + 1,
                    max_heal_attempts = ?,
                    last_seen_at = ?
                WHERE incident_key = ?
                RETURNING *
                """,
                (
                    severity.strip()[:24],
                    next_status,
                    error_code.strip()[:64],
                    clean_summary,
                    clean_hint,
                    eff_max,
                    ts,
                    key,
                ),
            ).fetchone()
            return _row_dict(row)

    def mark_health_heal_attempted(
        self,
        incident_key: str,
        *,
        status: str = "healing",
        summary: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        key = incident_key.strip()
        with self._db.write() as conn:
            row = conn.execute(
                """
                UPDATE bot_health_incidents
                SET heal_attempts = heal_attempts + 1,
                    last_heal_at = ?,
                    last_seen_at = ?,
                    status = ?,
                    summary = coalesce(?, summary)
                WHERE incident_key = ? AND status != 'resolved'
                RETURNING *
                """,
                (ts, ts, status, summary.strip()[:600] if summary else None, key),
            ).fetchone()
            return _row_dict(row) if row is not None else None

    def mark_health_notified(self, incident_key: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        key = incident_key.strip()
        with self._db.write() as conn:
            row = conn.execute(
                """
                UPDATE bot_health_incidents
                SET status = 'needs_boss',
                    last_notified_at = ?,
                    notified_count = notified_count + 1,
                    last_seen_at = ?
                WHERE incident_key = ? AND status != 'resolved'
                RETURNING *
                """,
                (ts, ts, key),
            ).fetchone()
            return _row_dict(row) if row is not None else None

    def resolve_health_incident(
        self,
        incident_key: str,
        *,
        summary: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Resolve an open incident and return the prior open state (or None if not open)."""
        ts = time.time() if now is None else float(now)
        key = incident_key.strip()
        with self._db.write() as conn:
            prev = conn.execute(
                "SELECT * FROM bot_health_incidents WHERE incident_key = ? AND status != 'resolved'",
                (key,),
            ).fetchone()
            if prev is None:
                return None
            prev_dict = _row_dict(prev)
            conn.execute(
                """
                UPDATE bot_health_incidents
                SET status = 'resolved',
                    resolved_at = ?,
                    last_seen_at = ?,
                    summary = coalesce(?, summary)
                WHERE incident_key = ?
                """,
                (ts, ts, summary.strip()[:600] if summary else None, key),
            )
            return prev_dict

    def list_health_incidents(
        self,
        *,
        bot_id: str | None = None,
        include_resolved: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_resolved:
            clauses.append("status != 'resolved'")
        if bot_id:
            clauses.append("bot_id = ?")
            params.append(bot_id.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM bot_health_incidents {where_sql} ORDER BY CASE status WHEN 'needs_boss' THEN 0 WHEN 'healing' THEN 1 ELSE 2 END, last_seen_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [_row_dict(r) for r in rows]

    def open_incidents_by_bot(self) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in self.list_health_incidents(include_resolved=False, limit=200):
            grouped.setdefault(str(item["bot_id"]), []).append(item)
        return grouped

    def record_kpi_snapshot(
        self,
        bot_id: str,
        channel: str,
        *,
        handle: str = "",
        followers: int = 0,
        following: int = 0,
        posts_total: int = 0,
        avg_views: float = 0.0,
        total_views: int = 0,
        total_engagements: int = 0,
        metrics: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_bot = (bot_id or "").strip()
        clean_channel = (channel or "x").strip()[:32] or "x"
        if not clean_bot:
            raise ValueError("bot_id is required")
        ts = time.time() if now is None else float(now)
        encoded_metrics = json.dumps(metrics, ensure_ascii=False)[:4000] if metrics is not None else None
        with self._db.write() as conn:
            row = conn.execute(
                """
                INSERT INTO bot_kpi_snapshots (
                    bot_id, channel, handle, followers, following, posts_total,
                    avg_views, total_views, total_engagements, metrics_json, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING *
                """,
                (
                    clean_bot,
                    clean_channel,
                    str(handle or "").strip()[:80],
                    max(0, int(followers)),
                    max(0, int(following)),
                    max(0, int(posts_total)),
                    round(max(0.0, float(avg_views)), 2),
                    max(0, int(total_views)),
                    max(0, int(total_engagements)),
                    encoded_metrics,
                    ts,
                ),
            ).fetchone()
            conn.execute(
                """
                UPDATE bot_experiments
                SET latest_followers = ?, avg_views = ?
                WHERE bot_id = ? AND channel = ? AND status = 'active'
                """,
                (max(0, int(followers)), round(max(0.0, float(avg_views)), 2), clean_bot, clean_channel),
            )
            return _row_dict(row)

    def list_kpi_snapshots(
        self,
        bot_id: str,
        *,
        channel: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clean_bot = (bot_id or "").strip()
        with self._db.connect() as conn:
            if channel:
                rows = conn.execute(
                    "SELECT * FROM bot_kpi_snapshots WHERE bot_id = ? AND channel = ? ORDER BY recorded_at DESC, id DESC LIMIT ?",
                    (clean_bot, channel.strip(), max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bot_kpi_snapshots WHERE bot_id = ? ORDER BY recorded_at DESC, id DESC LIMIT ?",
                    (clean_bot, max(1, int(limit))),
                ).fetchall()
            return [_row_dict(r) for r in rows]

    def start_experiment(
        self,
        bot_id: str,
        *,
        track: str,
        channel: str = "x",
        hypothesis: str,
        success_criteria: str,
        stop_loss_hours: int = 48,
        stop_loss_posts: int = 5,
        baseline_followers: int | None = None,
        pivot_reason: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_bot = (bot_id or "").strip()
        clean_track = (track or "").strip()[:80]
        clean_channel = (channel or "x").strip()[:32] or "x"
        clean_hyp = (hypothesis or "").strip()[:400]
        clean_criteria = (success_criteria or "").strip()[:300]
        if not clean_bot or not clean_track or not clean_hyp or not clean_criteria:
            raise ValueError("bot_id, track, hypothesis, and success_criteria are required")
        ts = time.time() if now is None else float(now)
        clamped_hours = max(6, min(336, int(stop_loss_hours)))
        clamped_posts = max(2, min(50, int(stop_loss_posts)))
        with self._db.write() as conn:
            conn.execute(
                """
                UPDATE bot_experiments
                SET status = 'pivoted',
                    ended_at = ?,
                    verdict_note = CASE
                        WHEN verdict_note = '' THEN ?
                        ELSE verdict_note
                    END
                WHERE bot_id = ? AND status = 'active'
                """,
                (ts, (pivot_reason or "已止损切换至新赛道实验").strip()[:400], clean_bot),
            )
            base_f = baseline_followers
            if base_f is None:
                latest = conn.execute(
                    "SELECT followers FROM bot_kpi_snapshots WHERE bot_id = ? AND channel = ? ORDER BY recorded_at DESC, id DESC LIMIT 1",
                    (clean_bot, clean_channel),
                ).fetchone()
                base_f = int(latest["followers"]) if latest is not None else 0
            base_f = max(0, int(base_f))
            exp_id = identity("exp", clean_bot, clean_track, f"{ts:.6f}")[:20]
            row = conn.execute(
                """
                INSERT INTO bot_experiments (
                    experiment_id, bot_id, track, channel, hypothesis, success_criteria,
                    stop_loss_hours, stop_loss_posts, status, baseline_followers, latest_followers,
                    posts_count, avg_views, verdict_note, started_at, ended_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, 0, 0.0, '', ?, NULL)
                RETURNING *
                """,
                (
                    exp_id,
                    clean_bot,
                    clean_track,
                    clean_channel,
                    clean_hyp,
                    clean_criteria,
                    clamped_hours,
                    clamped_posts,
                    base_f,
                    base_f,
                    ts,
                ),
            ).fetchone()
            return _row_dict(row)

    def conclude_experiment(
        self,
        bot_id: str,
        experiment_id: str,
        *,
        status: str,
        verdict_note: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        clean_bot = (bot_id or "").strip()
        clean_id = (experiment_id or "").strip()
        clean_status = (status or "").strip()
        if clean_status not in {"succeeded", "failed", "pivoted"}:
            raise ValueError("status must be succeeded, failed, or pivoted")
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            row = conn.execute(
                """
                UPDATE bot_experiments
                SET status = ?, verdict_note = ?, ended_at = coalesce(ended_at, ?)
                WHERE bot_id = ? AND experiment_id = ?
                RETURNING *
                """,
                (clean_status, (verdict_note or "").strip()[:400], ts, clean_bot, clean_id),
            ).fetchone()
            return _row_dict(row) if row is not None else None

    def list_experiments(self, bot_id: str, *, limit: int = 15) -> list[dict[str, Any]]:
        clean_bot = (bot_id or "").strip()
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_experiments WHERE bot_id = ? ORDER BY started_at DESC LIMIT ?",
                (clean_bot, max(1, int(limit))),
            ).fetchall()
            return [_row_dict(r) for r in rows]

    def upsert_backlog_item(
        self,
        bot_id: str,
        *,
        title: str,
        item_id: str | None = None,
        series_key: str = "",
        details: str = "",
        status: str = "pending",
        priority: int = 10,
        source: str = "owner",
        external_ref: str = "",
        result_note: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_bot = (bot_id or "").strip()
        clean_title = (title or "").strip()[:200]
        clean_status = (status or "pending").strip()
        if not clean_bot:
            raise ValueError("bot_id is required")
        if not clean_title:
            raise ValueError("title is required")
        if clean_status not in {"pending", "in_progress", "draft", "done", "cancelled"}:
            raise ValueError("invalid backlog status")
        clean_series = (series_key or "").strip()[:64]
        clean_details = (details or "").strip()[:1200]
        clean_source = (source or "owner").strip()[:32] or "owner"
        clean_ref = (external_ref or "").strip()[:512]
        clean_note = (result_note or "").strip()[:400]
        clamped_priority = max(1, min(100, int(priority)))
        ts = time.time() if now is None else float(now)

        with self._db.write() as conn:
            existing = None
            clean_id = (item_id or "").strip()
            if clean_id:
                existing = conn.execute(
                    "SELECT * FROM bot_backlog_items WHERE bot_id = ? AND item_id = ?",
                    (clean_bot, clean_id),
                ).fetchone()
            else:
                existing = conn.execute(
                    "SELECT * FROM bot_backlog_items WHERE bot_id = ? AND title = ? AND status IN ('pending', 'in_progress', 'draft') ORDER BY created_at DESC LIMIT 1",
                    (clean_bot, clean_title),
                ).fetchone()

            if existing is not None:
                row = conn.execute(
                    """
                    UPDATE bot_backlog_items
                    SET series_key = CASE WHEN ? != '' THEN ? ELSE series_key END,
                        title = ?,
                        details = CASE WHEN ? != '' THEN ? ELSE details END,
                        status = ?,
                        priority = ?,
                        external_ref = CASE WHEN ? != '' THEN ? ELSE external_ref END,
                        result_note = CASE WHEN ? != '' THEN ? ELSE result_note END,
                        updated_at = ?
                    WHERE bot_id = ? AND item_id = ?
                    RETURNING *
                    """,
                    (
                        clean_series, clean_series,
                        clean_title,
                        clean_details, clean_details,
                        clean_status,
                        clamped_priority,
                        clean_ref, clean_ref,
                        clean_note, clean_note,
                        ts,
                        clean_bot,
                        existing["item_id"],
                    ),
                ).fetchone()
                return _row_dict(row)

            new_id = clean_id or identity("bl", clean_bot, clean_title, f"{ts:.6f}")[:20]
            row = conn.execute(
                """
                INSERT INTO bot_backlog_items (
                    item_id, bot_id, series_key, title, details, status, priority,
                    source, external_ref, result_note, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING *
                """,
                (
                    new_id,
                    clean_bot,
                    clean_series,
                    clean_title,
                    clean_details,
                    clean_status,
                    clamped_priority,
                    clean_source,
                    clean_ref,
                    clean_note,
                    ts,
                    ts,
                ),
            ).fetchone()
            return _row_dict(row)

    def list_backlog_items(
        self,
        bot_id: str,
        *,
        include_done: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clean_bot = (bot_id or "").strip()
        with self._db.connect() as conn:
            if include_done:
                rows = conn.execute(
                    "SELECT * FROM bot_backlog_items WHERE bot_id = ? ORDER BY priority ASC, created_at ASC LIMIT ?",
                    (clean_bot, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bot_backlog_items WHERE bot_id = ? AND status IN ('pending', 'in_progress', 'draft') ORDER BY priority ASC, created_at ASC LIMIT ?",
                    (clean_bot, max(1, int(limit))),
                ).fetchall()
            return [_row_dict(r) for r in rows]

    def update_backlog_item(
        self,
        bot_id: str,
        item_id: str,
        *,
        status: str | None = None,
        details: str | None = None,
        external_ref: str | None = None,
        result_note: str | None = None,
        priority: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        clean_bot = (bot_id or "").strip()
        clean_id = (item_id or "").strip()
        if not clean_bot or not clean_id:
            return None
        if status is not None and status not in {"pending", "in_progress", "draft", "done", "cancelled"}:
            raise ValueError("invalid backlog status")
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            cur = conn.execute(
                "SELECT * FROM bot_backlog_items WHERE bot_id = ? AND item_id = ?",
                (clean_bot, clean_id),
            ).fetchone()
            if cur is None:
                return None
            row = conn.execute(
                """
                UPDATE bot_backlog_items
                SET status = ?,
                    details = ?,
                    external_ref = ?,
                    result_note = ?,
                    priority = ?,
                    updated_at = ?
                WHERE bot_id = ? AND item_id = ?
                RETURNING *
                """,
                (
                    status if status is not None else cur["status"],
                    (details or "").strip()[:1200] if details is not None else cur["details"],
                    (external_ref or "").strip()[:512] if external_ref is not None else cur["external_ref"],
                    (result_note or "").strip()[:400] if result_note is not None else cur["result_note"],
                    max(1, min(100, int(priority))) if priority is not None else cur["priority"],
                    ts,
                    clean_bot,
                    clean_id,
                ),
            ).fetchone()
            return _row_dict(row) if row is not None else None

    def growth_diagnosis(self, bot_id: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        clean_bot = (bot_id or "").strip()
        kpis = self.list_kpi_snapshots(clean_bot, limit=20)
        posts = self.recent_published_posts(clean_bot, days=30, limit=30, now=ts)
        experiments = self.list_experiments(clean_bot, limit=15)

        with self._db.connect() as conn:
            pivot_row = conn.execute(
                """
                SELECT created_at FROM bot_activity_log
                WHERE bot_id = ? AND action_type = 'strategy_pivot' AND status = 'ok'
                ORDER BY created_at DESC, id DESC LIMIT 1
                """,
                (clean_bot,),
            ).fetchone()

        latest_kpi = kpis[0] if kpis else None
        hours_since_last_kpi = (
            round(max(0.0, (ts - float(latest_kpi["recorded_at"])) / 3600.0), 2)
            if latest_kpi is not None
            else None
        )
        needs_kpi_refresh = latest_kpi is None or (hours_since_last_kpi is not None and hours_since_last_kpi >= 6.0)

        posts_last_48h = sum(1 for p in posts if float(p.get("created_at") or 0.0) >= ts - 48 * 3600.0)
        posts_last_7d = sum(1 for p in posts if float(p.get("created_at") or 0.0) >= ts - 7 * 86400.0)

        followers_delta_48h = 0
        if latest_kpi is not None:
            same_channel = [k for k in kpis if k.get("channel") == latest_kpi.get("channel")]
            window_48h = [k for k in same_channel if float(k["recorded_at"]) >= ts - 48 * 3600.0]
            baseline_snap = window_48h[-1] if len(window_48h) >= 2 else (same_channel[-1] if len(same_channel) >= 2 else latest_kpi)
            followers_delta_48h = int(latest_kpi["followers"]) - int(baseline_snap["followers"])

        active_exp = next((e for e in experiments if e.get("status") == "active"), None)
        if active_exp is not None:
            posts_since_start = sum(
                1 for p in posts if float(p.get("created_at") or 0.0) >= float(active_exp["started_at"])
            )
            hours_elapsed = round(max(0.0, (ts - float(active_exp["started_at"])) / 3600.0), 1)
            active_exp = {
                **active_exp,
                "posts_count": posts_since_start,
                "hours_elapsed": hours_elapsed,
            }

        failed_or_pivoted_tracks: list[str] = []
        seen_tracks: set[str] = set()
        for exp in experiments:
            if exp.get("status") in {"failed", "pivoted"}:
                tr = str(exp.get("track") or "").strip()
                if tr and tr not in seen_tracks:
                    seen_tracks.add(tr)
                    failed_or_pivoted_tracks.append(tr)

        hours_since_last_pivot = (
            round(max(0.0, (ts - float(pivot_row["created_at"])) / 3600.0), 2)
            if pivot_row is not None
            else None
        )
        pivot_cooldown_active = hours_since_last_pivot is not None and hours_since_last_pivot < 6.0

        stagnation_detected = False
        stagnation_reason = ""
        if latest_kpi is not None:
            if active_exp is not None:
                exp_gain = int(latest_kpi["followers"]) - int(active_exp["baseline_followers"])
                hit_window = (
                    float(active_exp["hours_elapsed"]) >= int(active_exp["stop_loss_hours"])
                    or int(active_exp["posts_count"]) >= int(active_exp["stop_loss_posts"])
                )
                if hit_window and exp_gain <= 0 and float(latest_kpi["avg_views"]) < 50.0:
                    stagnation_detected = True
                    stagnation_reason = (
                        f"当前实验赛道「{active_exp['track']}」已运行 {active_exp['hours_elapsed']}h / "
                        f"发帖 {active_exp['posts_count']} 条，粉丝净增 {exp_gain}，均播 {latest_kpi['avg_views']:.1f} (<50)，触发止损线。"
                    )
            else:
                if (
                    (posts_last_48h >= 2 or posts_last_7d >= 3)
                    and int(latest_kpi["followers"]) <= 0
                    and followers_delta_48h <= 0
                    and float(latest_kpi["avg_views"]) < 30.0
                ):
                    stagnation_detected = True
                    stagnation_reason = (
                        f"近48h发帖 {posts_last_48h} 篇（近7天 {posts_last_7d} 篇），当前粉丝 {latest_kpi['followers']}（48h净增 {followers_delta_48h}），"
                        f"近期均播仅 {latest_kpi['avg_views']:.1f}，旧单发打法无自然流量，必须止损换赛道。"
                    )

        recommended_action = (
            "strategy_pivot"
            if (stagnation_detected and not pivot_cooldown_active)
            else ("review" if needs_kpi_refresh and posts_last_7d > 0 else "continue")
        )
        return {
            "latest_kpi": latest_kpi,
            "hours_since_last_kpi": hours_since_last_kpi,
            "needs_kpi_refresh": needs_kpi_refresh,
            "posts_last_48h": posts_last_48h,
            "posts_last_7d": posts_last_7d,
            "followers_delta_48h": followers_delta_48h,
            "active_experiment": active_exp,
            "recent_experiments": experiments[:6],
            "failed_or_pivoted_tracks": failed_or_pivoted_tracks,
            "hours_since_last_pivot": hours_since_last_pivot,
            "pivot_cooldown_active": pivot_cooldown_active,
            "stagnation_detected": stagnation_detected,
            "stagnation_reason": stagnation_reason,
            "recommended_action": recommended_action,
        }

    def upsert_global_lesson(
        self,
        *,
        scope: str = "global",
        category: str = "general",
        symptom: str,
        fix: str,
        source_bot_id: str = "",
        fingerprint: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Insert or reinforce a cross-bot reusable lesson in global_lessons."""
        clean_symptom = str(symptom or "").strip()[:240]
        clean_fix = str(fix or "").strip()[:360]
        if not clean_symptom or not clean_fix:
            raise ValueError("共享经验教训的 symptom 和 fix 均不能为空。")
        norm_scope = _normalize_lesson_scope(scope)
        raw_cat = str(category or "").strip().lower()
        norm_cat = raw_cat if raw_cat in _VALID_LESSON_CATEGORIES else "general"
        clean_bot = str(source_bot_id or "").strip()[:64]
        fp = (
            fingerprint.strip()[:80]
            if fingerprint and fingerprint.strip()
            else _lesson_fingerprint(norm_scope, norm_cat, clean_symptom)
        )
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            existing = conn.execute(
                "SELECT id FROM global_lessons WHERE fingerprint = ?",
                (fp,),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE global_lessons
                    SET symptom = ?, fix = ?, hit_count = hit_count + 1, status = 'active', updated_at = ?
                    WHERE fingerprint = ?
                    """,
                    (clean_symptom, clean_fix, ts, fp),
                )
            else:
                lesson_id = identity("glesson", fp)[:20]
                conn.execute(
                    """
                    INSERT INTO global_lessons (
                        id, scope, category, symptom, fix, fingerprint,
                        hit_count, helpful_count, source_bot_id, status,
                        created_at, updated_at, last_used_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?, 'active', ?, ?, NULL)
                    """,
                    (lesson_id, norm_scope, norm_cat, clean_symptom, clean_fix, fp, clean_bot, ts, ts),
                )
            active_count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM global_lessons WHERE status = 'active'"
            ).fetchone()
            active_count = int(active_count_row["cnt"]) if active_count_row is not None else 0
            if active_count > _MAX_GLOBAL_LESSONS:
                overflow = active_count - _MAX_GLOBAL_LESSONS
                conn.execute(
                    """
                    UPDATE global_lessons
                    SET status = 'retired', updated_at = ?
                    WHERE id IN (
                        SELECT id FROM global_lessons
                        WHERE status = 'active'
                        ORDER BY hit_count ASC, COALESCE(last_used_at, created_at) ASC, updated_at ASC
                        LIMIT ?
                    )
                    """,
                    (ts, overflow),
                )
            row = conn.execute(
                "SELECT * FROM global_lessons WHERE fingerprint = ?",
                (fp,),
            ).fetchone()
        assert row is not None
        return _row_dict(row)

    def query_global_lessons(
        self,
        *,
        domains: tuple[str, ...] | list[str] = (),
        query_text: str = "",
        limit: int = 5,
        mark_used: bool = True,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Query top matching active cross-bot lessons ranked by domain match, keywords, and hit count."""
        norm_domains = tuple(
            dict.fromkeys(
                d for d in (_normalize_lesson_scope(item) for item in domains) if d != "global"
            )
        )
        query_tokens = _lesson_tokens(query_text)
        capped_limit = max(1, min(10, int(limit)))
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM global_lessons WHERE status = 'active'"
            ).fetchall()

        scored: list[tuple[tuple[int, int, float], dict[str, Any]]] = []
        for raw_row in rows:
            item = _row_dict(raw_row)
            row_scope = str(item.get("scope") or "global")
            score = 0
            if row_scope in norm_domains:
                score += 100
            elif row_scope != "global" and any(
                d.endswith("." + row_scope) or row_scope.endswith("." + d)
                for d in norm_domains
            ):
                score += 65
            elif row_scope == "global":
                score += 25
            else:
                # Unrelated non-global domain: require strong keyword overlap before including.
                overlap_pre = len(query_tokens & _lesson_tokens(f"{item['symptom']} {item['fix']}")) if query_tokens else 0
                if overlap_pre < 2:
                    continue
                score += 10

            overlap = len(query_tokens & _lesson_tokens(f"{item['symptom']} {item['fix']}")) if query_tokens else 0
            score += 12 * min(overlap, 4)
            hit_count = int(item.get("hit_count") or 1)
            score += min(hit_count, 10) * 2
            if score < 25:
                continue
            scored.append(((score, hit_count, float(item.get("updated_at") or 0.0)), item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        selected = [item for _, item in scored[:capped_limit]]
        if mark_used and selected:
            ts = time.time() if now is None else float(now)
            ids = [item["id"] for item in selected]
            placeholders = ",".join("?" for _ in ids)
            with self._db.write() as conn:
                conn.execute(
                    f"UPDATE global_lessons SET last_used_at = ? WHERE id IN ({placeholders})",
                    (ts, *ids),
                )
            for item in selected:
                item["last_used_at"] = ts
        return selected

    def list_global_lessons(
        self,
        *,
        status: str | None = "active",
        scope: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List global cross-bot lessons ordered by hit count and recency."""
        clauses: list[str] = []
        params: list[Any] = []
        if status in {"active", "retired"}:
            clauses.append("status = ?")
            params.append(status)
        if scope is not None and scope.strip():
            clauses.append("scope = ?")
            params.append(_normalize_lesson_scope(scope))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(200, int(limit))))
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM global_lessons {where} ORDER BY hit_count DESC, updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [_row_dict(r) for r in rows]

    def retire_global_lesson(self, lesson_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        """Retire a global lesson by ID."""
        clean_id = str(lesson_id or "").strip()
        if not clean_id:
            return None
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            cur = conn.execute(
                "UPDATE global_lessons SET status = 'retired', updated_at = ? WHERE id = ?",
                (ts, clean_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM global_lessons WHERE id = ?", (clean_id,)).fetchone()
        return _row_dict(row) if row is not None else None

    def record_llm_usage(
        self,
        *,
        bot_id: str,
        task_id: str = "",
        stage: str,
        model: str = "",
        session_reused: bool = False,
        prompt_chars: int = 0,
        response_chars: int = 0,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        total_tokens: int | None = None,
        duration_ms: int = 0,
        status: str = "ok",
        now: float | None = None,
    ) -> None:
        """Persist one structured LLM invocation usage telemetry sample with bounded retention."""
        clean_bot = str(bot_id or "").strip()[:64] or "unknown"
        clean_task = str(task_id or "").strip()[:96]
        clean_stage = str(stage or "").strip()[:64] or "unknown"
        clean_model = str(model or "").strip()[:120]
        clean_status = str(status or "").strip()[:24] or "ok"
        p_chars = max(0, int(prompt_chars))
        r_chars = max(0, int(response_chars))
        in_tok = max(0, int(input_tokens)) if input_tokens is not None else None
        out_tok = max(0, int(output_tokens)) if output_tokens is not None else None
        tot_tok = max(0, int(total_tokens)) if total_tokens is not None else (
            (in_tok + out_tok) if (in_tok is not None and out_tok is not None) else None
        )
        dur_ms = max(0, int(duration_ms))
        ts = time.time() if now is None else float(now)
        with self._db.write() as conn:
            cur = conn.execute(
                """
                INSERT INTO llm_usage_log (
                    bot_id, task_id, stage, model, session_reused,
                    prompt_chars, response_chars, input_tokens, output_tokens, total_tokens,
                    duration_ms, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_bot,
                    clean_task,
                    clean_stage,
                    clean_model,
                    1 if session_reused else 0,
                    p_chars,
                    r_chars,
                    in_tok,
                    out_tok,
                    tot_tok,
                    dur_ms,
                    clean_status,
                    ts,
                ),
            )
            rowid = int(cur.lastrowid or 0)
            if rowid > 0 and rowid % 100 == 0:
                conn.execute(
                    "DELETE FROM llm_usage_log WHERE created_at < ?",
                    (ts - _LLM_USAGE_RETENTION_SECONDS,),
                )
                conn.execute(
                    """
                    DELETE FROM llm_usage_log WHERE id NOT IN (
                        SELECT id FROM llm_usage_log ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (_MAX_LLM_USAGE_ROWS,),
                )

    def summarize_llm_usage(self, *, hours: float = 24.0, now: float | None = None) -> dict[str, Any]:
        """Summarize LLM invocation counts, session reuse rate, and estimated/actual token volume."""
        window_hours = max(0.1, float(hours))
        ts = time.time() if now is None else float(now)
        since = ts - window_hours * 3600.0
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM llm_usage_log WHERE created_at >= ?",
                (since,),
            ).fetchall()

        def _empty_bucket() -> dict[str, Any]:
            return {
                "calls": 0,
                "reused_calls": 0,
                "error_calls": 0,
                "prompt_chars": 0,
                "response_chars": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "est_input_tokens": 0,
                "est_output_tokens": 0,
                "duration_ms_sum": 0,
            }

        totals = _empty_bucket()
        by_bot_map: dict[str, dict[str, Any]] = {}
        by_stage_map: dict[str, dict[str, Any]] = {}

        def _accum(bucket: dict[str, Any], row: Any) -> None:
            p_chars = int(row["prompt_chars"] or 0)
            r_chars = int(row["response_chars"] or 0)
            in_tok = row["input_tokens"]
            out_tok = row["output_tokens"]
            tot_tok = row["total_tokens"]
            est_in = int(in_tok) if in_tok is not None else p_chars // 3
            est_out = int(out_tok) if out_tok is not None else r_chars // 3
            bucket["calls"] += 1
            if int(row["session_reused"] or 0):
                bucket["reused_calls"] += 1
            if str(row["status"] or "ok") != "ok":
                bucket["error_calls"] += 1
            bucket["prompt_chars"] += p_chars
            bucket["response_chars"] += r_chars
            bucket["input_tokens"] += int(in_tok or 0)
            bucket["output_tokens"] += int(out_tok or 0)
            bucket["total_tokens"] += int(tot_tok) if tot_tok is not None else (int(in_tok or 0) + int(out_tok or 0))
            bucket["est_input_tokens"] += est_in
            bucket["est_output_tokens"] += est_out
            bucket["duration_ms_sum"] += int(row["duration_ms"] or 0)

        for row in rows:
            _accum(totals, row)
            b_key = str(row["bot_id"] or "unknown")
            s_key = str(row["stage"] or "unknown")
            _accum(by_bot_map.setdefault(b_key, _empty_bucket()), row)
            _accum(by_stage_map.setdefault(s_key, _empty_bucket()), row)

        def _finalize(bucket: dict[str, Any], extra: dict[str, Any] | None = None) -> dict[str, Any]:
            calls = bucket["calls"]
            out = {
                **(extra or {}),
                "calls": calls,
                "reused_calls": bucket["reused_calls"],
                "reuse_rate": round(bucket["reused_calls"] / calls, 3) if calls > 0 else 0.0,
                "error_calls": bucket["error_calls"],
                "prompt_chars": bucket["prompt_chars"],
                "response_chars": bucket["response_chars"],
                "input_tokens": bucket["input_tokens"],
                "output_tokens": bucket["output_tokens"],
                "total_tokens": bucket["total_tokens"],
                "est_input_tokens": bucket["est_input_tokens"],
                "est_output_tokens": bucket["est_output_tokens"],
                "avg_duration_ms": round(bucket["duration_ms_sum"] / calls) if calls > 0 else 0,
            }
            return out

        by_bot = sorted(
            (_finalize(b, {"bot_id": k}) for k, b in by_bot_map.items()),
            key=lambda x: (x["est_input_tokens"] + x["est_output_tokens"], x["calls"]),
            reverse=True,
        )[:15]
        by_stage = sorted(
            (_finalize(b, {"stage": k}) for k, b in by_stage_map.items()),
            key=lambda x: (x["est_input_tokens"] + x["est_output_tokens"], x["calls"]),
            reverse=True,
        )[:15]

        return {
            "window_hours": window_hours,
            "totals": _finalize(totals),
            "by_bot": by_bot,
            "by_stage": by_stage,
        }

    def purge_bot(self, bot_id: str) -> dict[str, int]:
        """Remove scheduled probes, heartbeats, health alerts, tools, playbooks, and logs for a deleted bot."""
        clean_id = (bot_id or "").strip()
        if not clean_id:
            return {
                "probes": 0,
                "heartbeats": 0,
                "incidents": 0,
                "playbooks": 0,
                "custom_tools": 0,
                "activities": 0,
                "delegations": 0,
            }
        with self._db.write() as conn:
            conn.execute(
                "DELETE FROM channel_probe_seen WHERE probe_id IN (SELECT probe_id FROM channel_probes WHERE target_bot_id = ?)",
                (clean_id,),
            )
            probes = conn.execute("DELETE FROM channel_probes WHERE target_bot_id = ?", (clean_id,)).rowcount
            conn.execute("UPDATE channel_probes SET coordinator_bot_id = NULL WHERE coordinator_bot_id = ?", (clean_id,))
            heartbeats = conn.execute("DELETE FROM bot_heartbeats WHERE bot_id = ?", (clean_id,)).rowcount
            incidents = conn.execute("DELETE FROM bot_health_incidents WHERE bot_id = ?", (clean_id,)).rowcount
            playbooks = conn.execute("DELETE FROM bot_playbooks WHERE bot_id = ?", (clean_id,)).rowcount
            custom_tools = conn.execute("DELETE FROM custom_tools WHERE bot_id = ?", (clean_id,)).rowcount
            activities = conn.execute("DELETE FROM bot_activity_log WHERE bot_id = ?", (clean_id,)).rowcount
            kpis = conn.execute("DELETE FROM bot_kpi_snapshots WHERE bot_id = ?", (clean_id,)).rowcount
            experiments = conn.execute("DELETE FROM bot_experiments WHERE bot_id = ?", (clean_id,)).rowcount
            backlog_items = conn.execute("DELETE FROM bot_backlog_items WHERE bot_id = ?", (clean_id,)).rowcount
            delegations = conn.execute(
                "DELETE FROM bot_delegations WHERE from_bot_id = ? OR to_bot_id = ?",
                (clean_id, clean_id),
            ).rowcount
        return {
            "probes": int(probes or 0),
            "heartbeats": int(heartbeats or 0),
            "incidents": int(incidents or 0),
            "playbooks": int(playbooks or 0),
            "custom_tools": int(custom_tools or 0),
            "activities": int(activities or 0),
            "kpis": int(kpis or 0),
            "experiments": int(experiments or 0),
            "backlog_items": int(backlog_items or 0),
            "delegations": int(delegations or 0),
        }
