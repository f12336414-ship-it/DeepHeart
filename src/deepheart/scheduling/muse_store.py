"""Persistent SQLite store for Muse bot heartbeats and managed local services."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from deepheart.runtime.storage.store import _SQLite
from deepheart.scheduling.notifications import identity

_MAX_ACTIVE_HEARTBEATS = 20
_MAX_INTERVAL_MINUTES = 10080
_MAX_CUSTOM_TOOLS_PER_BOT = 30
_MAX_CHANNEL_PROBES = 50
_MAX_PROBE_SEEN_PER_PROBE = 500
_SAFE_TOOL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}$")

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

    def reschedule_next_run(self, heartbeat_id: str, next_run_at: float) -> None:
        with self._db.write() as conn:
            conn.execute(
                "UPDATE bot_heartbeats SET next_run_at = ? WHERE id = ? AND enabled = 1",
                (float(next_run_at), heartbeat_id),
            )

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
