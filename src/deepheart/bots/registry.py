from __future__ import annotations

import json
import hashlib
import re
import sqlite3
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from deepheart.bots.lifecycle.cold_storage import SCHEMA as _COLD_SCHEMA, imported_recipe_quarantined, pack_bot, restore_bot
from deepheart.runtime.models.model_router import MODEL_TIERS
from deepheart.runtime.storage.store import _json, _SQLite


BUILTIN_BOT_IDS = frozenset({"coder", "reviewer", "analyst"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS community_bot_sources (
    bot_id TEXT PRIMARY KEY NOT NULL, source_id TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS community_bot_installs (
    bot_id TEXT PRIMARY KEY NOT NULL, issuer TEXT NOT NULL, source TEXT NOT NULL,
    pending_receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS community_receipt_errors (
    bot_id TEXT PRIMARY KEY REFERENCES community_bot_installs(bot_id), reason TEXT NOT NULL, retry_at REAL
);
CREATE TABLE IF NOT EXISTS bot_registry (
    task_scope TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    card TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'archived')),
    creator_id TEXT,
    operation_id TEXT,
    PRIMARY KEY (task_scope, bot_id),
    UNIQUE (task_scope, operation_id)
);
CREATE INDEX IF NOT EXISTS bot_registry_by_bot_id ON bot_registry (bot_id);
CREATE TABLE IF NOT EXISTS bot_versions (
    task_scope TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    card TEXT NOT NULL,
    based_on INTEGER,
    evidence TEXT,
    PRIMARY KEY (task_scope, bot_id, version)
);
CREATE TABLE IF NOT EXISTS bot_version_events (
    task_scope TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('promote', 'rollback')),
    previous_version INTEGER NOT NULL,
    next_version INTEGER NOT NULL,
    evidence TEXT NOT NULL,
    occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS bot_version_requests (
    task_scope TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    request TEXT NOT NULL,
    PRIMARY KEY (task_scope, bot_id, operation_id)
);
CREATE TABLE IF NOT EXISTS bot_usage (
    task_scope TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    last_used REAL NOT NULL,
    cooling TEXT NOT NULL CHECK (cooling IN ('active', 'idle', 'archived', 'cold', 'purged')),
    pinned INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_scope, bot_id)
);
"""


@dataclass(frozen=True, slots=True)
class BotCard:
    bot_id: str
    name: str
    duty: str
    system_prompt: str
    tools: tuple[str, ...] = ()
    permissions: frozenset[str] = frozenset()
    lifecycle: Literal["persistent", "ephemeral"] = "persistent"
    status: Literal["active", "archived"] = "active"
    version: int = 1
    model_tier: str | None = None

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,63}", self.bot_id):
            raise ValueError(f"Invalid bot ID: {self.bot_id!r}")
        if not self.name.strip() or self.lifecycle not in {"persistent", "ephemeral"}:
            raise ValueError("Bot name and valid lifecycle are required")
        if self.status not in {"active", "archived"} or self.version < 1:
            raise ValueError("A valid bot status and positive version are required")
        if self.model_tier is not None and self.model_tier not in MODEL_TIERS:
            raise ValueError("Unsupported bot model tier")
        if isinstance(self.tools, str) or isinstance(self.permissions, str):
            raise TypeError("Bot tools and permissions must be collections of names")
        object.__setattr__(self, "tools", tuple(dict.fromkeys(self.tools)))
        object.__setattr__(self, "permissions", frozenset(self.permissions))

    @property
    def is_readonly_role(self) -> bool:
        return self.bot_id not in {"coder", "reviewer"} and not self.tools and not self.permissions

    @property
    def routing_tier(self) -> str:
        return self.model_tier or {"reviewer": "reasoning", "analyst": "fast"}.get(self.bot_id, "workhorse")


class RegistryConflict(ValueError):
    """Registration would replace an existing bot or reinterpret a replay."""


@dataclass(frozen=True, slots=True)
class BotVersion:
    card: BotCard
    based_on: int | None
    evidence: str | None


@dataclass(frozen=True, slots=True)
class BotUsage:
    bot_id: str
    task_id: str | None
    last_used: float
    cooling: str
    pinned: bool


def _usage(row: sqlite3.Row) -> BotUsage:
    return BotUsage(row["bot_id"], row["task_scope"] or None, row["last_used"], row["cooling"], bool(row["pinned"]))


def _decode(row: sqlite3.Row) -> BotCard:
    return BotCard(**json.loads(row["card"]), status=row["status"])


def _encode(card: BotCard) -> str:
    return _json({
        "bot_id": card.bot_id,
        "name": card.name,
        "duty": card.duty,
        "system_prompt": card.system_prompt,
        "tools": card.tools,
        "permissions": sorted(card.permissions),
        "lifecycle": card.lifecycle,
        "version": card.version,
        **({"model_tier": card.model_tier} if card.model_tier is not None else {}),
    })


class BotRegistry:
    """Persistent directory with controller-owned tool requirements."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        tool_permissions: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        self._db = _SQLite(db_path, _SCHEMA + _COLD_SCHEMA)
        self._requirements = {
            tool: frozenset((required,)) if isinstance(required, str) else frozenset(required)
            for tool, required in (tool_permissions or {}).items()
        }
        with self._db.write() as conn:
            conn.execute(
                """
                INSERT INTO bot_versions (task_scope, bot_id, version, card, evidence)
                SELECT task_scope, bot_id, json_extract(card, '$.version'), card, 'initial registration' FROM bot_registry AS r
                WHERE NOT EXISTS (SELECT 1 FROM bot_versions AS v WHERE v.task_scope = r.task_scope AND v.bot_id = r.bot_id)
                """
            )
            conn.execute(
                """
                INSERT INTO bot_usage (task_scope, bot_id, last_used, cooling, pinned)
                SELECT task_scope, bot_id, ?, status, COALESCE(operation_id LIKE 'seed/%', 0) FROM bot_registry AS r
                WHERE NOT EXISTS (SELECT 1 FROM bot_usage AS u WHERE u.task_scope = r.task_scope AND u.bot_id = r.bot_id)
                """,
                (time.time(),),
            )

    def _visible_row(self, conn: sqlite3.Connection, bot_id: str, task_id: str | None) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM bot_registry WHERE task_scope IN ('', ?) AND bot_id = ?",
            (task_id or "", bot_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown bot: {bot_id!r}")
        return row

    def _effective_tools(self, card: BotCard, permissions: frozenset[str]) -> tuple[str, ...]:
        if card.status != "active":
            return ()
        return tuple(
            tool for tool in card.tools if tool in self._requirements and self._requirements[tool] <= permissions
        )

    def ensure_builtin(self, card: BotCard) -> None:
        """Install the factory recipe once. Existing installations use their active version."""
        operation_id = f"seed/{card.bot_id}"
        with self._db.write() as conn:
            installed = conn.execute(
                "SELECT 1 FROM bot_registry WHERE task_scope='' AND bot_id=? AND operation_id=? AND creator_id IS NULL",
                (card.bot_id, operation_id),
            ).fetchone()
            if installed is None:
                self._register_in_tx(conn, card, operation_id=operation_id)

    def registered_by(self, bot_id: str, operation_id: str) -> bool:
        with self._db.connect() as conn:
            return conn.execute("SELECT 1 FROM bot_registry WHERE task_scope='' AND bot_id=? AND operation_id=?",
                                (bot_id, operation_id)).fetchone() is not None

    def register(
        self,
        card: BotCard,
        *,
        creator_id: str | None = None,
        creator_permissions: Iterable[str] | None = None,
        creator_tools: Iterable[str] | None = None,
        operation_id: str | None = None,
        task_id: str | None = None,
        pinned: bool = False,
    ) -> BotCard:
        with self._db.write() as conn:
            return self._register_in_tx(
                conn,
                card,
                creator_id=creator_id,
                creator_permissions=creator_permissions,
                creator_tools=creator_tools,
                operation_id=operation_id,
                task_id=task_id,
                pinned=pinned,
            )

    def _register_in_tx(
        self,
        conn: sqlite3.Connection,
        card: BotCard,
        *,
        creator_id: str | None = None,
        creator_permissions: Iterable[str] | None = None,
        creator_tools: Iterable[str] | None = None,
        operation_id: str | None = None,
        task_id: str | None = None,
        pinned: bool = False,
    ) -> BotCard:
        if task_id == "" or operation_id == "":
            raise ValueError("Task and operation IDs must be nonempty when supplied")
        if creator_id is not None and (task_id is None or card.lifecycle != "ephemeral" or card.status != "active"):
            raise PermissionError("Bots can only create active bots scoped to their task")
        if creator_id is None and (creator_permissions is not None or creator_tools is not None):
            raise ValueError("Delegating permissions or tools requires a creator ID")
        if pinned and (creator_id is not None or card.lifecycle != "persistent"):
            raise PermissionError("Only trusted persistent bots can be pinned")
        encoded = _encode(card)
        scope = task_id or ""
        if creator_id is not None:
            creator = _decode(self._visible_row(conn, creator_id, task_id))
            permissions = creator.permissions
            if creator_permissions is not None:
                permissions = permissions.intersection(creator_permissions)
            tools = frozenset(self._effective_tools(creator, permissions))
            if creator_tools is not None:
                tools = tools.intersection(creator_tools)
            if creator.status != "active" or not card.permissions <= permissions:
                raise PermissionError(f"Bot {creator_id!r} cannot delegate the requested permissions")
            if not set(card.tools) <= tools or self._effective_tools(card, card.permissions) != card.tools:
                raise PermissionError(f"Bot {creator_id!r} cannot delegate the requested tools")

        if operation_id is not None:
            existing = conn.execute(
                "SELECT * FROM bot_registry WHERE task_scope = ? AND operation_id = ?",
                (scope, operation_id),
            ).fetchone()
            if existing is not None:
                initial = conn.execute(
                    "SELECT card FROM bot_versions WHERE task_scope = ? AND bot_id = ? ORDER BY version LIMIT 1",
                    (scope, existing["bot_id"]),
                ).fetchone()
                fingerprint = conn.execute(
                    "SELECT initial_digest FROM bot_registration_fingerprints WHERE task_scope = ? AND bot_id = ?",
                    (scope, existing["bot_id"]),
                ).fetchone()
                expected = fingerprint["initial_digest"] if fingerprint else hashlib.sha256(initial["card"].encode()).hexdigest()
                if (expected, existing["creator_id"]) != (hashlib.sha256(encoded.encode()).hexdigest(), creator_id):
                    raise RegistryConflict(f"Registration operation {operation_id!r} already has different data")
                return _decode(existing)

        collision = conn.execute(
            "SELECT 1 FROM bot_registry WHERE bot_id = ? AND (? = '' OR task_scope IN ('', ?))",
            (card.bot_id, scope, scope),
        ).fetchone()
        if collision is not None:
            raise RegistryConflict(f"Bot {card.bot_id!r} is already registered")
        conn.execute(
            "INSERT INTO bot_registry VALUES (?, ?, ?, ?, ?, ?)",
            (scope, card.bot_id, encoded, card.status, creator_id, operation_id),
        )
        conn.execute(
            "INSERT INTO bot_versions (task_scope, bot_id, version, card, evidence) VALUES (?, ?, ?, ?, ?)",
            (scope, card.bot_id, card.version, encoded, "initial registration"),
        )
        conn.execute("INSERT INTO bot_registration_fingerprints VALUES (?, ?, ?)",
                     (scope, card.bot_id, hashlib.sha256(encoded.encode()).hexdigest()))
        conn.execute(
            "INSERT INTO bot_usage VALUES (?, ?, ?, ?, ?)",
            (scope, card.bot_id, time.time(), card.status,
             pinned or (not scope and creator_id is None and (operation_id or "").startswith("seed/"))),
        )
        return card

    def get(self, bot_id: str, *, task_id: str | None = None) -> BotCard:
        with self._db.connect() as conn:
            return _decode(self._visible_row(conn, bot_id, task_id))

    def scoped_registration_operation(self, task_id: str, bot_id: str) -> str | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT operation_id FROM bot_registry WHERE task_scope = ? AND bot_id = ? AND creator_id IS NOT NULL",
                (task_id, bot_id),
            ).fetchone()
        return row["operation_id"] if row is not None else None

    def list_all(self, *, task_id: str | None = None) -> list[BotCard]:
        with self._db.connect() as conn:
            return [
                _decode(row) for row in conn.execute(
                    "SELECT * FROM bot_registry WHERE task_scope IN ('', ?) ORDER BY bot_id",
                    (task_id or "",),
                )
            ]

    def lookup(self, keyword: str, *, task_id: str | None = None) -> list[dict[str, str | tuple[str, ...]]]:
        terms = keyword.casefold().split()
        hits = []
        for card in self.list_all(task_id=task_id):
            fields = " ".join((card.bot_id, card.name, card.duty, *card.tools)).casefold()
            if card.status == "active" and (not terms or any(term in fields for term in terms)):
                hits.append({"bot_id": card.bot_id, "name": card.name, "duty": card.duty, "tools": card.tools})
        return hits

    def effective_tools(
        self,
        bot_id: str,
        *,
        permissions: Iterable[str] | None = None,
        task_id: str | None = None,
    ) -> tuple[str, ...]:
        card = self.get(bot_id, task_id=task_id)
        grants = card.permissions if permissions is None else card.permissions.intersection(permissions)
        return self._effective_tools(card, grants)

    def set_archived(self, bot_id: str, archived: bool, *, task_id: str | None = None) -> BotCard:
        if not archived:
            return self.revive(bot_id, task_id=task_id)
        status = "archived"
        with self._db.write() as conn:
            prior = conn.execute("SELECT cooling FROM bot_usage WHERE task_scope = ? AND bot_id = ?",
                                 (task_id or "", bot_id)).fetchone()
            if prior is not None and prior["cooling"] in {"cold", "purged"}:
                row = self._visible_row(conn, bot_id, task_id)
                return _decode(row)
            row = conn.execute(
                "UPDATE bot_registry SET status = ? WHERE bot_id = ? AND task_scope = ? RETURNING *",
                (status, bot_id, task_id or ""),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown bot: {bot_id!r}")
            conn.execute(
                "UPDATE bot_usage SET cooling = ?, last_used = ? WHERE task_scope = ? AND bot_id = ?",
                (status, time.time(), task_id or "", bot_id),
            )
            return _decode(row)

    def revive(self, bot_id: str, *, task_id: str | None = None) -> BotCard:
        """Restore an archived role without changing its registered tool and permission envelope."""
        scope = task_id or ""
        with self._db.write() as conn:
            row = conn.execute("SELECT * FROM bot_registry WHERE task_scope = ? AND bot_id = ?", (scope, bot_id)).fetchone()
            if row is None:
                raise KeyError(f"Unknown bot: {bot_id!r}")
            cooling = conn.execute("SELECT cooling FROM bot_usage WHERE task_scope = ? AND bot_id = ?", (scope, bot_id)).fetchone()[0]
            if cooling == "purged":
                raise RegistryConflict(f"Bot {bot_id!r} has expired cold content")
            if not scope and imported_recipe_quarantined(conn, bot_id):
                raise RegistryConflict("Review the imported recipe before activating the bot")
            if cooling == "cold":
                restore_bot(conn, bot_id, row["card"])
            active = conn.execute("UPDATE bot_registry SET status = 'active' WHERE task_scope = ? AND bot_id = ? RETURNING *",
                                  (scope, bot_id)).fetchone()
            conn.execute("UPDATE bot_usage SET cooling = 'active', last_used = ? WHERE task_scope = ? AND bot_id = ?",
                         (time.time(), scope, bot_id))
            return _decode(active)

    def is_builtin(self, bot_id: str) -> bool:
        if bot_id in BUILTIN_BOT_IDS:
            return True
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT operation_id, creator_id FROM bot_registry WHERE task_scope = '' AND bot_id = ?",
                (bot_id,),
            ).fetchone()
        return row is not None and row["operation_id"] == f"seed/{bot_id}" and row["creator_id"] is None

    def delete(self, bot_id: str) -> BotCard:
        """Permanently delete a non-builtin persistent bot and its registry/audit records."""
        with self._db.write() as conn:
            row = conn.execute(
                "SELECT * FROM bot_registry WHERE task_scope = '' AND bot_id = ?",
                (bot_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown bot: {bot_id!r}")
            if bot_id in BUILTIN_BOT_IDS or (row["operation_id"] == f"seed/{bot_id}" and row["creator_id"] is None):
                raise PermissionError(f"内置核心 Bot {bot_id!r} 不允许删除，可使用归档功能隐藏。")
            card = _decode(row)
            # community_receipt_errors has a foreign key to community_bot_installs(bot_id).
            conn.execute("DELETE FROM community_receipt_errors WHERE bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM community_bot_installs WHERE bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM community_bot_sources WHERE bot_id = ?", (bot_id,))
            has_imported = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'imported_bot_recipes' AND type = 'table'"
            ).fetchone()
            if has_imported is not None:
                conn.execute("DELETE FROM imported_bot_recipes WHERE bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM bot_cold_storage WHERE task_scope = '' AND bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM bot_registration_fingerprints WHERE task_scope = '' AND bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM bot_version_requests WHERE task_scope = '' AND bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM bot_version_events WHERE task_scope = '' AND bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM bot_versions WHERE task_scope = '' AND bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM bot_usage WHERE task_scope = '' AND bot_id = ?", (bot_id,))
            conn.execute("DELETE FROM bot_registry WHERE task_scope = '' AND bot_id = ?", (bot_id,))
            return card

    def usage(self, bot_id: str, *, task_id: str | None = None) -> BotUsage:
        with self._db.connect() as conn:
            card = self._visible_row(conn, bot_id, task_id)
            row = conn.execute(
                "SELECT * FROM bot_usage WHERE task_scope = ? AND bot_id = ?", (card["task_scope"], bot_id),
            ).fetchone()
            return _usage(row)

    def record_use(self, bot_id: str, *, task_id: str | None = None) -> None:
        with self._db.write() as conn:
            card = self._visible_row(conn, bot_id, task_id)
            if card["status"] != "active":
                raise RegistryConflict(f"Bot {bot_id!r} is archived")
            conn.execute(
                "UPDATE bot_usage SET cooling = 'active', last_used = ? WHERE task_scope = ? AND bot_id = ?",
                (time.time(), card["task_scope"], bot_id),
            )

    def cool_unreserved(
        self, *, reserved_bot_ids: Iterable[str] = (), now: float | None = None,
    ) -> list[BotUsage]:
        """Update age-based directory status for unreserved persistent bots."""
        cutoff = time.time() if now is None else now
        reserved = frozenset(reserved_bot_ids)
        tiers = ((180 * 86400, "purged"), (90 * 86400, "cold"), (30 * 86400, "archived"), (600, "idle"))
        rank = {state: index for index, state in enumerate([state for _, state in tiers] + ["active"])}
        changed = []
        with self._db.write() as conn:
            rows = conn.execute(
                """
                SELECT u.* FROM bot_usage u JOIN bot_registry r USING (task_scope, bot_id)
                WHERE u.task_scope = '' AND NOT u.pinned AND json_extract(r.card, '$.lifecycle') = 'persistent'
                """
            ).fetchall()
            for row in rows:
                if row["bot_id"] in reserved:
                    continue
                age = cutoff - row["last_used"]
                cooling = next((state for threshold, state in tiers if age >= threshold), "active")
                if rank[cooling] >= rank[row["cooling"]]:
                    continue
                if cooling != "idle":
                    conn.execute("UPDATE bot_registry SET status = 'archived' WHERE task_scope = '' AND bot_id = ?", (row["bot_id"],))
                if cooling in {"cold", "purged"}:
                    pack_bot(conn, row["bot_id"], now=cutoff, purge=cooling == "purged")
                result = conn.execute(
                    "UPDATE bot_usage SET cooling = ? WHERE task_scope = '' AND bot_id = ? RETURNING *",
                    (cooling, row["bot_id"]),
                ).fetchone()
                changed.append(_usage(result))
        return changed

    def purge_scoped_bots(self, task_id: str) -> int:
        """Withdraw ephemeral bots after the controller has closed their task."""
        if not task_id:
            raise ValueError("Ephemeral bot cleanup requires a scoped task")
        with self._db.write() as conn:
            conn.execute(
                """
                UPDATE bot_registry SET status = 'archived'
                WHERE task_scope = ? AND json_extract(card, '$.lifecycle') = 'ephemeral'
                """,
                (task_id,),
            )
            result = conn.execute(
                """
                UPDATE bot_usage SET cooling = 'purged' WHERE task_scope = ? AND cooling != 'purged'
                AND EXISTS (SELECT 1 FROM bot_registry r WHERE r.task_scope = bot_usage.task_scope
                            AND r.bot_id = bot_usage.bot_id AND json_extract(r.card, '$.lifecycle') = 'ephemeral')
                """,
                (task_id,),
            )
            return result.rowcount

    def propose_version(
        self, card: BotCard, *, expected_version: int, task_id: str | None = None, operation_id: str | None = None,
    ) -> BotVersion:
        """Stage a new recipe for evaluation under the current version's authority."""
        scope = task_id or ""
        with self._db.write() as conn:
            current = self._version_base(conn, scope, card.bot_id, expected_version)
            self._check_version_authority(current, card)
            request = hashlib.sha256(_encode(card).encode("utf-8")).hexdigest()
            if operation_id is not None:
                prior = conn.execute(
                    """
                    SELECT v.*, r.request FROM bot_version_requests r JOIN bot_versions v USING (task_scope, bot_id, version)
                    WHERE r.task_scope = ? AND r.bot_id = ? AND r.operation_id = ?
                    """,
                    (scope, card.bot_id, operation_id),
                ).fetchone()
                if prior is not None:
                    if prior["request"] not in {request, _encode(card)}:
                        raise RegistryConflict("Candidate proposal already belongs to a different recipe")
                    return BotVersion(BotCard(**json.loads(prior["card"]), status=current.status), prior["based_on"], prior["evidence"])
            latest = conn.execute(
                "SELECT MAX(version) FROM bot_versions WHERE task_scope = ? AND bot_id = ?", (scope, card.bot_id),
            ).fetchone()[0]
            candidate = replace(card, version=latest + 1, status=current.status)
            conn.execute(
                "INSERT INTO bot_versions (task_scope, bot_id, version, card, based_on) VALUES (?, ?, ?, ?, ?)",
                (scope, current.bot_id, candidate.version, _encode(candidate), current.version),
            )
            if operation_id is not None:
                conn.execute("INSERT INTO bot_version_requests VALUES (?, ?, ?, ?, ?)",
                             (scope, current.bot_id, operation_id, candidate.version, request))
            return BotVersion(candidate, current.version, None)

    def list_versions(self, bot_id: str, *, task_id: str | None = None) -> list[BotVersion]:
        with self._db.connect() as conn:
            current = self._visible_row(conn, bot_id, task_id)
            return [
                BotVersion(BotCard(**json.loads(row["card"]), status=current["status"]), row["based_on"], row["evidence"])
                for row in conn.execute(
                    "SELECT * FROM bot_versions WHERE task_scope = ? AND bot_id = ? ORDER BY version",
                    (current["task_scope"], bot_id),
                )
            ]

    def get_version(
        self, bot_id: str, version: int, *, task_id: str | None = None, include_candidate: bool = False,
    ) -> BotCard:
        with self._db.connect() as conn:
            current = self._visible_row(conn, bot_id, task_id)
            row = conn.execute(
                "SELECT card FROM bot_versions WHERE task_scope = ? AND bot_id = ? AND version = ? AND (? OR evidence IS NOT NULL)",
                (current["task_scope"], bot_id, version, include_candidate),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown evaluated version {version} of bot {bot_id!r}")
            return BotCard(**json.loads(row["card"]), status=current["status"])

    def promote_version(
        self, bot_id: str, version: int, *, expected_version: int, evidence: str, task_id: str | None = None,
    ) -> BotCard:
        return self._select_version(bot_id, version, expected_version, evidence, task_id, "promote")

    def rollback_version(
        self, bot_id: str, version: int, *, expected_version: int, evidence: str, task_id: str | None = None,
    ) -> BotCard:
        return self._select_version(bot_id, version, expected_version, evidence, task_id, "rollback")

    def _select_version(
        self, bot_id: str, version: int, expected_version: int, evidence: str, task_id: str | None, event: str,
    ) -> BotCard:
        if not evidence.strip():
            raise ValueError("Version changes need an evaluation or rollback reference")
        scope = task_id or ""
        with self._db.write() as conn:
            current = self._version_base(conn, scope, bot_id, expected_version)
            row = conn.execute(
                "SELECT * FROM bot_versions WHERE task_scope = ? AND bot_id = ? AND version = ?",
                (scope, bot_id, version),
            ).fetchone()
            if row is None or version == current.version:
                raise RegistryConflict(f"Bot {bot_id!r} has no applicable version {version}")
            if event == "promote" and (row["based_on"] != current.version or row["evidence"] is not None):
                raise RegistryConflict("Only a candidate based on the active recipe can be promoted")
            if event == "rollback" and (row["evidence"] is None or version >= current.version):
                raise RegistryConflict("Rollback requires an earlier evaluated version")
            next_card = BotCard(**json.loads(row["card"]), status=current.status)
            self._check_version_authority(current, next_card)
            if event == "promote":
                conn.execute(
                    "UPDATE bot_versions SET evidence = ? WHERE task_scope = ? AND bot_id = ? AND version = ?",
                    (evidence, scope, bot_id, version),
                )
            conn.execute("UPDATE bot_registry SET card = ? WHERE task_scope = ? AND bot_id = ?", (row["card"], scope, bot_id))
            conn.execute(
                """
                INSERT INTO bot_version_events (task_scope, bot_id, event, previous_version, next_version, evidence)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (scope, bot_id, event, current.version, version, evidence),
            )
            return next_card

    @staticmethod
    def _version_base(conn: sqlite3.Connection, scope: str, bot_id: str, expected_version: int) -> BotCard:
        row = conn.execute("SELECT * FROM bot_registry WHERE task_scope = ? AND bot_id = ?", (scope, bot_id)).fetchone()
        if row is None:
            raise KeyError(f"Unknown bot: {bot_id!r}")
        cooling = conn.execute("SELECT cooling FROM bot_usage WHERE task_scope = ? AND bot_id = ?", (scope, bot_id)).fetchone()[0]
        if cooling in {"cold", "purged"}:
            raise RegistryConflict("Cold recipes must be revived before a version change")
        current = _decode(row)
        if current.version != expected_version:
            raise RegistryConflict(f"Bot {bot_id!r} is already at a different version")
        return current

    @staticmethod
    def _check_version_authority(previous: BotCard, candidate: BotCard) -> None:
        if (
            not candidate.permissions <= previous.permissions
            or not set(candidate.tools) <= set(previous.tools)
            or candidate.lifecycle != previous.lifecycle
        ):
            raise PermissionError("Bot version changes cannot widen privileges or lifecycle")
