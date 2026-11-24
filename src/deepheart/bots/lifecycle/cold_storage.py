from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3

from deepheart.runtime.storage.store import _json


SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_cold_storage (
    task_scope TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    payload BLOB,
    archived_at REAL NOT NULL,
    purged_at REAL,
    PRIMARY KEY (task_scope, bot_id)
);
CREATE TABLE IF NOT EXISTS bot_registration_fingerprints (
    task_scope TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    initial_digest TEXT NOT NULL,
    PRIMARY KEY (task_scope, bot_id)
);
"""


def _without_prompt(encoded: str) -> str:
    return _json({**json.loads(encoded), "system_prompt": ""})


def _recipe_bundle(conn: sqlite3.Connection, bot: str) -> sqlite3.Row | None:
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'imported_bot_recipes' AND type = 'table'").fetchone()
    return conn.execute("SELECT * FROM imported_bot_recipes WHERE bot_id = ?", (bot,)).fetchone() if table else None


def imported_recipe_quarantined(conn: sqlite3.Connection, bot: str) -> bool:
    recipe = _recipe_bundle(conn, bot)
    return recipe is not None and recipe["reviewer"] is None


def pack_bot(conn: sqlite3.Connection, bot: str, *, now: float, purge: bool) -> None:
    """Atomically replace dormant recipe bodies with compressed storage and audit metadata."""
    scope = ""
    prior = conn.execute("SELECT * FROM bot_cold_storage WHERE task_scope = ? AND bot_id = ?", (scope, bot)).fetchone()
    if purge and prior is not None and prior["payload"] is not None:
        conn.execute("UPDATE bot_cold_storage SET payload = NULL, purged_at = ? WHERE task_scope = ? AND bot_id = ?",
                     (now, scope, bot))
        return
    current = conn.execute("SELECT card FROM bot_registry WHERE task_scope = ? AND bot_id = ?", (scope, bot)).fetchone()
    versions = list(conn.execute("SELECT version, card FROM bot_versions WHERE task_scope = ? AND bot_id = ?", (scope, bot)))
    recipe = _recipe_bundle(conn, bot)
    bundle = {"schema": 1, "bot": bot, "scope": scope, "current": current["card"],
              "versions": {str(row["version"]): row["card"] for row in versions},
              "recipe": recipe["bundle"] if recipe else None}
    encoded = gzip.compress(_json(bundle).encode("utf-8"), mtime=0)
    audit = hashlib.sha256(encoded).hexdigest()
    initial = min(versions, key=lambda row: row["version"])["card"]
    conn.execute("INSERT OR IGNORE INTO bot_registration_fingerprints VALUES (?, ?, ?)",
                 (scope, bot, hashlib.sha256(initial.encode("utf-8")).hexdigest()))
    conn.execute(
        """
        INSERT INTO bot_cold_storage VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(task_scope, bot_id)
        DO UPDATE SET digest = excluded.digest, payload = excluded.payload, archived_at = excluded.archived_at,
                      purged_at = excluded.purged_at
        """,
        (scope, bot, audit, None if purge else encoded, now, now if purge else None),
    )
    conn.execute("UPDATE bot_registry SET card = ? WHERE task_scope = ? AND bot_id = ?", (_without_prompt(current["card"]), scope, bot))
    conn.executemany("UPDATE bot_versions SET card = ? WHERE task_scope = ? AND bot_id = ? AND version = ?",
                     ((_without_prompt(row["card"]), scope, bot, row["version"]) for row in versions))
    requests = conn.execute("SELECT operation_id, request FROM bot_version_requests WHERE task_scope = '' AND bot_id = ? AND length(request) > 64",
                            (bot,)).fetchall()
    conn.executemany("UPDATE bot_version_requests SET request = ? WHERE task_scope = '' AND bot_id = ? AND operation_id = ?",
                     ((hashlib.sha256(row["request"].encode()).hexdigest(), bot, row["operation_id"]) for row in requests))
    if recipe is not None:
        conn.execute("UPDATE imported_bot_recipes SET bundle = '' WHERE bot_id = ?", (bot,))


def restore_bot(conn: sqlite3.Connection, bot: str, current: str) -> None:
    row = conn.execute("SELECT * FROM bot_cold_storage WHERE task_scope = '' AND bot_id = ?", (bot,)).fetchone()
    if row is None or not row["payload"] or hashlib.sha256(row["payload"]).hexdigest() != row["digest"]:
        raise PermissionError("Cold recipe is missing or failed its integrity check")
    record = json.loads(gzip.decompress(row["payload"]))
    if record.get("schema") != 1 or record.get("bot") != bot or record.get("scope") != "" or _without_prompt(record["current"]) != current:
        raise PermissionError("Cold recipe does not match its registered identity or capability ceiling")
    for version, card in record["versions"].items():
        hot = conn.execute("SELECT card FROM bot_versions WHERE task_scope = '' AND bot_id = ? AND version = ?",
                          (bot, int(version))).fetchone()
        if hot is None or hot["card"] != _without_prompt(card):
            raise PermissionError("Cold recipe history does not match its retained audit metadata")
        conn.execute("UPDATE bot_versions SET card = ? WHERE task_scope = '' AND bot_id = ? AND version = ?",
                     (card, bot, int(version)))
    conn.execute("UPDATE bot_registry SET card = ? WHERE task_scope = '' AND bot_id = ?", (record["current"], bot))
    if record["recipe"] is not None:
        recipe = _recipe_bundle(conn, bot)
        if recipe is None or hashlib.sha256(record["recipe"].encode("utf-8")).hexdigest() != recipe["digest"]:
            raise PermissionError("Cold imported recipe no longer matches its reviewed digest")
        conn.execute("UPDATE imported_bot_recipes SET bundle = ? WHERE bot_id = ?", (record["recipe"], bot))
    conn.execute("UPDATE bot_cold_storage SET payload = NULL WHERE task_scope = '' AND bot_id = ?", (bot,))
