from __future__ import annotations

import hashlib
import logging
import math
import os
import secrets
import sqlite3
import time
from dataclasses import asdict, dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Literal

from deepheart.runtime.redaction import redact
from .memory_vectors import MemoryVectorIndex, Scope as VectorScope
from deepheart.runtime.storage.store import _json, _SQLite


_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_grants (
    digest TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    can_write INTEGER NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_entries (
    id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('global', 'space', 'bot')),
    space_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('fact', 'lesson', 'decision', 'rule')),
    value TEXT NOT NULL,
    revision INTEGER NOT NULL,
    supersedes INTEGER,
    current INTEGER NOT NULL DEFAULT 1,
    origin TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    source_task TEXT,
    source_bot TEXT,
    verifier TEXT NOT NULL,
    evidence TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS current_memory_scope_key
    ON memory_entries (scope, space_id, bot_id, key) WHERE current;
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(key, value, tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS memory_fts_insert AFTER INSERT ON memory_entries BEGIN
    INSERT INTO memory_fts(rowid, key, value) VALUES (new.id, new.key, new.value);
END;
CREATE TABLE IF NOT EXISTS memory_candidates (
    id TEXT PRIMARY KEY NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('space', 'bot')),
    space_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('fact', 'lesson', 'decision')),
    value TEXT NOT NULL,
    source_task TEXT NOT NULL,
    source_bot TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('tool', 'harvest')),
    source_ref TEXT NOT NULL,
    observed_current INTEGER,
    confirmed_id INTEGER,
    created_at REAL,
    rejected_at REAL,
    rejected_by TEXT,
    reject_reason TEXT
);
CREATE INDEX IF NOT EXISTS memory_candidates_scope ON memory_candidates (space_id, confirmed_id);
"""
_MAX_TASK_CANDIDATES = 32
_MAX_SPACE_PENDING_CANDIDATES = 200

_VISIBLE = """
    e.current AND (e.scope = 'global' OR (e.space_id = ? AND (e.scope = 'space' OR e.bot_id = ?)))
"""
Scope = Literal["global", "space", "bot"]
CandidateKind = Literal["fact", "lesson", "decision"]


class MemoryConflict(ValueError):
    """A memory key changed since an update was prepared."""


def _text(value: str, label: str, max_length: int) -> str:
    if not isinstance(value, str) or "\0" in value or not value.strip() or len(value) > max_length:
        raise ValueError(f"{label} must contain between 1 and {max_length} characters")
    return value.strip()


@dataclass(frozen=True, slots=True)
class MemoryPrincipal:
    """An identity constructed from trusted task context by the controller."""

    task_id: str
    bot_id: str
    space_id: str
    can_write: bool = False

    def __post_init__(self) -> None:
        for value in (self.task_id, self.bot_id, self.space_id):
            if _text(value, "Principal ID", 160) != value or any(ord(char) < 32 for char in value):
                raise ValueError("Principal IDs must be normalized and contain no control characters")
        if type(self.can_write) is not bool:
            raise TypeError("Memory write permission must be a boolean")


class MemoryStore:
    """Controller-owned scoped memory and separately verified rule publications."""

    def __init__(self, db_path: str | Path, *, vector_index: MemoryVectorIndex | None = None) -> None:
        self._db = _SQLite(db_path, _SCHEMA)
        with self._db.write() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(memory_candidates)")}
            for column, col_type in (
                ("created_at", "REAL"),
                ("rejected_at", "REAL"),
                ("rejected_by", "TEXT"),
                ("reject_reason", "TEXT"),
            ):
                if column not in columns:
                    conn.execute(f"ALTER TABLE memory_candidates ADD COLUMN {column} {col_type}")
        self._configured_vectors = vector_index

    @property
    def path(self) -> Path:
        return self._db.path

    @cached_property
    def _vector_index(self) -> MemoryVectorIndex | None:
        return self._configured_vectors or MemoryVectorIndex.from_environment(self.path)

    @staticmethod
    def space_for_repo(repo: str | Path) -> str:
        canonical = os.path.normcase(str(Path(repo).resolve()))
        return "repo-" + _digest(canonical)

    def issue_grant(self, principal: MemoryPrincipal, *, lifetime_seconds: float = 900) -> str:
        if not math.isfinite(lifetime_seconds) or lifetime_seconds <= 0:
            raise ValueError("Grant lifetime must be positive and finite")
        token = secrets.token_urlsafe(32)
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO memory_grants VALUES (?, ?, ?, ?, ?, ?)",
                (_digest(token), principal.task_id, principal.bot_id, principal.space_id,
                 principal.can_write, time.time() + lifetime_seconds),
            )
        return token

    def principal_for_grant(self, token: str) -> MemoryPrincipal:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_grants WHERE digest = ? AND expires_at > ?", (_digest(token), time.time()),
            ).fetchone()
        if row is None:
            raise PermissionError("Memory grant is invalid, expired or revoked")
        return MemoryPrincipal(row["task_id"], row["bot_id"], row["space_id"], bool(row["can_write"]))

    def revoke_grant(self, token: str) -> None:
        with self._db.write() as conn:
            conn.execute("DELETE FROM memory_grants WHERE digest = ?", (_digest(token),))

    def collect_expired_grants(self, *, now: float | None = None) -> int:
        with self._db.write() as conn:
            cursor = conn.execute("DELETE FROM memory_grants WHERE expires_at <= ?", (time.time() if now is None else now,))
            return cursor.rowcount

    def search(self, principal: MemoryPrincipal, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        query = _text(query, "Query", 200)
        _limit(limit)
        with self._db.connect() as conn:
            if len(query) >= 3:
                phrase = '"' + query.replace('"', '""') + '"'
                rows = conn.execute(
                    f"""
                    SELECT e.* FROM memory_fts JOIN memory_entries e ON e.id = memory_fts.rowid
                    WHERE memory_fts MATCH ? AND {_VISIBLE} ORDER BY e.id DESC LIMIT ?
                    """,
                    (phrase, principal.space_id, principal.bot_id, limit),
                )
            else:
                rows = conn.execute(
                    f"""
                    SELECT e.* FROM memory_entries e WHERE {_VISIBLE}
                    AND (instr(lower(e.key), lower(?)) > 0 OR instr(lower(e.value), lower(?)) > 0)
                    ORDER BY e.id DESC LIMIT ?
                    """,
                    (principal.space_id, principal.bot_id, query, query, limit),
                )
            records = [_entry(row) for row in rows]
            lexical_ids = {entry["id"] for entry in records}
            seen_candidate_ids: set[int] = set()
            if len(records) < limit:
                exact_hits = _visible_candidates(conn, principal, 1, query=query, exact_key=True)
                if exact_hits:
                    records.extend(exact_hits)
                    seen_candidate_ids.update(entry["id"] for entry in exact_hits)
        if len(query) >= 3 and len(records) < limit:
            records.extend(self._semantic(principal, query, limit - len(records), lexical_ids))
        if len(records) < limit:
            with self._db.connect() as conn:
                records.extend(_visible_candidates(
                    conn, principal, limit - len(records), query=query, exclude_ids=seen_candidate_ids,
                ))
        return records

    def _semantic_rows(self, scope: VectorScope, after: int, limit: int, ceiling: int) -> list[dict[str, str | int]]:
        with self._db.connect() as conn:
            return [dict(row) for row in conn.execute(
                """
                SELECT id, key, value, revision FROM memory_entries
                WHERE scope=? AND space_id=? AND bot_id=? AND current AND id>? AND id<=? ORDER BY id LIMIT ?
                """,
                (*scope, after, ceiling, limit),
            )]

    def _semantic(self, principal: MemoryPrincipal, query: str, limit: int, lexical: set[int]) -> list[dict[str, Any]]:
        scopes: tuple[VectorScope, ...] = (
            ("global", "", ""), ("space", principal.space_id, ""), ("bot", principal.space_id, principal.bot_id),
        )
        try:
            index = self._vector_index
            if index is None:
                return []
            with self._db.connect() as conn:
                ceiling = conn.execute("SELECT coalesce(max(id), 0) FROM memory_entries").fetchone()[0]

            def load_rows(scope: VectorScope, after: int, batch_size: int):
                return self._semantic_rows(scope, after, batch_size, ceiling)

            ranked = index.candidates(scopes, query, min(200, (limit + len(lexical)) * 3), load_rows)
        except Exception as exc:
            logging.getLogger(__name__).debug("Semantic memory search unavailable (%s)", type(exc).__name__)
            return []
        ids = list(dict.fromkeys(identifier for identifier, _ in ranked if identifier not in lexical))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._db.connect() as conn:
            visible = {row["id"]: row for row in conn.execute(
                f"SELECT e.* FROM memory_entries e WHERE {_VISIBLE} AND e.id IN ({placeholders})",
                (principal.space_id, principal.bot_id, *ids),
            )}
        return [_entry(visible[identifier]) for identifier, revision in dict.fromkeys(ranked)
                if identifier in visible and visible[identifier]["revision"] == revision][:limit]

    def recent(self, principal: MemoryPrincipal, *, limit: int = 20) -> list[dict[str, Any]]:
        _limit(limit)
        with self._db.connect() as conn:
            records = [_entry(row) for row in conn.execute(
                f"SELECT e.* FROM memory_entries e WHERE {_VISIBLE} ORDER BY e.id DESC LIMIT ?",
                (principal.space_id, principal.bot_id, limit),
            )]
            records.extend(_visible_candidates(conn, principal, limit - len(records)))
            return records

    def get_rules(self, principal: MemoryPrincipal) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            return [_entry(row) for row in conn.execute(
                f"""
                SELECT e.* FROM memory_entries e WHERE {_VISIBLE} AND e.kind = 'rule'
                ORDER BY CASE e.scope WHEN 'global' THEN 0 WHEN 'space' THEN 1 ELSE 2 END, e.key
                """,
                (principal.space_id, principal.bot_id),
            )]

    def save_candidate(
        self,
        principal: MemoryPrincipal,
        key: str,
        text: str,
        *,
        kind: CandidateKind = "fact",
        scope: Literal["space", "bot"] = "space",
        source_ref: str,
        origin: Literal["tool", "harvest"] = "tool",
    ) -> str:
        if not principal.can_write or scope not in {"space", "bot"}:
            raise PermissionError("Memory grant does not allow writing this scope")
        if kind not in {"fact", "lesson", "decision"} or origin not in {"tool", "harvest"}:
            raise ValueError("Invalid memory proposal kind or origin")
        key = _text(key, "Memory key", 160)
        text = _text(redact(_text(text, "Memory body", 4000)), "Memory body", 4000)
        source_ref = _text(redact(_text(source_ref, "Source reference", 500)), "Source reference", 500)
        owner_bot = principal.bot_id if scope == "bot" else ""
        candidate_id = _digest(_json([asdict(principal), scope, key, text, kind, origin, source_ref]))
        now = time.time()
        with self._db.write() as conn:
            if conn.execute("SELECT 1 FROM memory_candidates WHERE id = ?", (candidate_id,)).fetchone() is None:
                task_count = conn.execute(
                    "SELECT COUNT(*) FROM memory_candidates WHERE source_task = ? AND confirmed_id IS NULL AND rejected_at IS NULL",
                    (principal.task_id,),
                ).fetchone()[0]
                if task_count >= _MAX_TASK_CANDIDATES:
                    raise ValueError(f"Task {principal.task_id!r} reached the pending memory proposal limit")
                space_count = conn.execute(
                    "SELECT COUNT(*) FROM memory_candidates WHERE space_id = ? AND confirmed_id IS NULL AND rejected_at IS NULL",
                    (principal.space_id,),
                ).fetchone()[0]
                if space_count >= _MAX_SPACE_PENDING_CANDIDATES:
                    raise ValueError("Project reached the pending memory proposal limit")
            current = _current(conn, scope, principal.space_id, owner_bot, key)
            conn.execute(
                """
                INSERT INTO memory_candidates (
                    id, scope, space_id, bot_id, key, kind, value, source_task, source_bot, origin, source_ref,
                    observed_current, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING
                """,
                (candidate_id, scope, principal.space_id, owner_bot, key, kind, text, principal.task_id,
                 principal.bot_id, origin, source_ref, current["id"] if current is not None else None, now),
            )
        return candidate_id

    def pending_candidates(self, *, space_id: str, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        """List candidates in a trusted review session."""
        _limit(limit)
        if type(offset) is not int or offset < 0:
            raise ValueError("Memory offset must be a nonnegative integer")
        with self._db.connect() as conn:
            return [dict(row) for row in conn.execute(
                """
                SELECT * FROM memory_candidates
                WHERE space_id = ? AND confirmed_id IS NULL AND rejected_at IS NULL
                ORDER BY rowid LIMIT ? OFFSET ?
                """,
                (_text(space_id, "Space ID", 160), limit, offset),
            )]

    def reject_candidate(self, candidate_id: str, *, reviewer: str, reason: str = "") -> dict[str, Any]:
        """Mark an unconfirmed memory candidate as rejected so it is hidden from search and pending review."""
        reviewer = _text(reviewer, "Reviewer", 160)
        reason_text = reason.strip()[:500] if isinstance(reason, str) else ""
        if "\0" in reason_text:
            raise ValueError("Rejection reason contains null bytes")
        now = time.time()
        with self._db.write() as conn:
            candidate = conn.execute("SELECT * FROM memory_candidates WHERE id = ?", (candidate_id,)).fetchone()
            if candidate is None:
                raise KeyError(f"Unknown memory candidate {candidate_id!r}")
            if candidate["confirmed_id"] is not None:
                raise MemoryConflict(f"Candidate {candidate_id!r} has already been confirmed")
            if candidate["rejected_at"] is not None:
                return dict(candidate)
            row = conn.execute(
                """
                UPDATE memory_candidates
                SET rejected_at = ?, rejected_by = ?, reject_reason = ?
                WHERE id = ? RETURNING *
                """,
                (now, reviewer, reason_text, candidate_id),
            ).fetchone()
            return dict(row)

    def collect_expired_candidates(self, *, older_than: float) -> int:
        """Purge unconfirmed or rejected candidates older than the cutoff timestamp."""
        with self._db.write() as conn:
            cursor = conn.execute(
                """
                DELETE FROM memory_candidates
                WHERE confirmed_id IS NULL AND created_at IS NOT NULL AND created_at <= ?
                """,
                (older_than,),
            )
            return cursor.rowcount

    def record_runtime_evidence(
        self, principal: MemoryPrincipal, key: str, text: str, *, source_ref: str,
    ) -> dict[str, Any]:
        """Publish a bot-private, already verified controller receipt idempotently."""
        candidate = self.save_candidate(principal, key, text, source_ref=source_ref, origin="harvest", scope="bot")
        return self.confirm_candidate(candidate, verifier="deepheart-runtime", evidence=source_ref)

    def confirm_candidate(
        self, candidate_id: str, *, verifier: str, evidence: str, supersedes: int | None = None,
    ) -> dict[str, Any]:
        """Confirm evidence in the controller; replacing a claim requires its exact record ID."""
        verifier, evidence = _text(verifier, "Verifier", 160), _text(evidence, "Evidence reference", 500)
        with self._db.write() as conn:
            candidate = conn.execute("SELECT * FROM memory_candidates WHERE id = ?", (candidate_id,)).fetchone()
            if candidate is None:
                raise KeyError(f"Unknown memory candidate {candidate_id!r}")
            if candidate["confirmed_id"] is not None:
                return _entry(conn.execute("SELECT * FROM memory_entries WHERE id = ?", (candidate["confirmed_id"],)).fetchone())
            scope, space, bot, key = (candidate[col] for col in ("scope", "space_id", "bot_id", "key"))
            current = _current(conn, scope, space, bot, key)
            if current is not None and current["kind"] == candidate["kind"] and current["value"] == candidate["value"]:
                row = current
            else:
                current_id = current["id"] if current is not None else None
                if (
                    (current is not None and current["kind"] != candidate["kind"])
                    or candidate["observed_current"] != current_id
                    or supersedes != current_id
                ):
                    raise MemoryConflict(f"Candidate {candidate_id!r} cannot replace the current entry")
                row = _publish(
                    conn, current, (scope, space, bot, key), candidate["kind"], candidate["value"],
                    (candidate["origin"], candidate["source_ref"], candidate["source_task"], candidate["source_bot"]),
                    verifier, evidence,
                )
            conn.execute("UPDATE memory_candidates SET confirmed_id = ? WHERE id = ?", (row["id"], candidate_id))
            return _entry(row)

    def put_rule(
        self,
        key: str,
        text: str,
        *,
        verifier: str,
        source_ref: str,
        scope: Scope = "global",
        space_id: str = "",
        bot_id: str = "",
        supersedes: int | None = None,
    ) -> dict[str, Any]:
        """Publish an operator-authored rule; this method is never exposed over MCP."""
        key, text = _text(key, "Rule key", 160), _text(text, "Rule body", 8000)
        verifier, source_ref = _text(verifier, "Verifier", 160), _text(source_ref, "Source reference", 500)
        if (scope, bool(space_id), bool(bot_id)) not in {("global", False, False), ("space", True, False), ("bot", True, True)}:
            raise ValueError("Rule scope and owners do not match")
        with self._db.write() as conn:
            current = _current(conn, scope, space_id, bot_id, key)
            if current is not None and current["kind"] == "rule" and current["value"] == text:
                return _entry(current)
            if (current is not None and current["kind"] != "rule") or supersedes != (current["id"] if current else None):
                raise MemoryConflict(f"Rule {key!r} cannot replace the current entry")
            return _entry(_publish(
                conn, current, (scope, space_id, bot_id, key), "rule", text,
                ("operator", source_ref, None, None), verifier, source_ref,
            ))

    def project_rules(self, principal: MemoryPrincipal, target: str | Path) -> dict[str, Path]:
        """Generate fresh copies in a private runtime directory for read-only mounting."""
        heading = "# DeepHeart controller rules\n\n"
        text = heading + "\n\n".join(rule["text"] for rule in self.get_rules(principal)) + "\n"
        target = Path(target)
        target.mkdir(mode=0o700)
        paths = {}
        for filename in ("AGENTS.md", "CLAUDE.md", "USER.md"):
            path = target / filename
            with path.open("x", encoding="utf-8") as output:
                output.write(text)
            paths[filename] = path
        return paths

    def list_spaces(self) -> list[str]:
        """List distinct project space IDs known to memory storage (operator-only)."""
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT space_id FROM memory_entries WHERE space_id != ''
                UNION
                SELECT DISTINCT space_id FROM memory_candidates WHERE space_id != ''
                ORDER BY space_id
                """
            )
            return [row[0] for row in rows]

    def list_rules_all(
        self,
        *,
        scope: Scope | None = None,
        space_id: str | None = None,
        bot_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List current operator-published rules across scopes (never exposed over MCP)."""
        _limit(limit)
        clauses = ["current = 1", "kind = 'rule'"]
        params: list[Any] = []
        if scope is not None:
            clauses.append("scope = ?")
            params.append(scope)
        if space_id is not None:
            clauses.append("space_id = ?")
            params.append(space_id)
        if bot_id is not None:
            clauses.append("bot_id = ?")
            params.append(bot_id)
        params.append(limit)
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memory_entries WHERE {' AND '.join(clauses)} ORDER BY scope, key, id DESC LIMIT ?",
                params,
            )
            return [_operator_entry(row) for row in rows]

    def list_entries_all(
        self,
        *,
        query: str = "",
        scope: Scope | None = None,
        space_id: str | None = None,
        bot_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Search or list current memory entries for operator console (never exposed over MCP)."""
        _limit(limit)
        clauses = ["e.current = 1"]
        params: list[Any] = []
        cleaned = query.strip()
        from_sql = "memory_entries AS e"
        if cleaned:
            cleaned = _text(cleaned, "Query", 200)
            if len(cleaned) >= 3:
                from_sql = "memory_fts JOIN memory_entries AS e ON e.id = memory_fts.rowid"
                clauses.append("memory_fts MATCH ?")
                params.append('"' + cleaned.replace('"', '""') + '"')
            else:
                clauses.append("(instr(lower(e.key), lower(?)) > 0 OR instr(lower(e.value), lower(?)) > 0)")
                params.extend((cleaned, cleaned))
        if scope is not None:
            clauses.append("e.scope = ?")
            params.append(scope)
        if space_id is not None:
            clauses.append("e.space_id = ?")
            params.append(space_id)
        if bot_id is not None:
            clauses.append("e.bot_id = ?")
            params.append(bot_id)
        params.append(limit)
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT e.* FROM {from_sql} WHERE {' AND '.join(clauses)} ORDER BY e.id DESC LIMIT ?",
                params,
            )
            return [_operator_entry(row) for row in rows]


def _current(conn: sqlite3.Connection, scope: str, space: str, bot: str, key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM memory_entries WHERE scope = ? AND space_id = ? AND bot_id = ? AND key = ? AND current",
        (scope, space, bot, key),
    ).fetchone()


def _publish(
    conn: sqlite3.Connection,
    current: sqlite3.Row | None,
    identity: tuple[str, str, str, str],
    kind: str,
    text: str,
    source: tuple[str, str, str | None, str | None],
    verifier: str,
    evidence: str,
) -> sqlite3.Row:
    previous_id = current["id"] if current is not None else None
    revision = current["revision"] + 1 if current is not None else 1
    if previous_id is not None:
        conn.execute("UPDATE memory_entries SET current = 0 WHERE id = ?", (previous_id,))
    return conn.execute(
        """
        INSERT INTO memory_entries (
            scope, space_id, bot_id, key, kind, value, revision, supersedes, origin, source_ref, source_task,
            source_bot, verifier, evidence
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *
        """,
        (*identity, kind, text, revision, previous_id, *source, verifier, evidence),
    ).fetchone()


def _entry(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"], "scope": row["scope"], "key": row["key"], "kind": row["kind"], "text": row["value"],
        "revision": row["revision"], "supersedes": row["supersedes"], "verified": True,
        "source": {"origin": row["origin"], "reference": row["source_ref"], "task_id": row["source_task"],
                   "bot_id": row["source_bot"]},
        "verification": {"by": row["verifier"], "reference": row["evidence"]},
    }


def _operator_entry(row: sqlite3.Row) -> dict[str, Any]:
    return {**_entry(row), "space_id": row["space_id"], "bot_id": row["bot_id"]}


def _visible_candidates(
    conn: sqlite3.Connection,
    principal: MemoryPrincipal,
    limit: int,
    *,
    query: str | None = None,
    exact_key: bool = False,
    exclude_ids: set[int] | frozenset[int] = frozenset(),
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    params: list[Any] = [principal.space_id, principal.bot_id]
    clauses = [
        "c.confirmed_id IS NULL AND c.rejected_at IS NULL",
        "c.space_id = ? AND (c.scope = 'space' OR c.bot_id = ?)",
    ]
    if query is not None:
        if exact_key:
            clauses.append("lower(c.key) = lower(?)")
            params.append(query)
        else:
            clauses.append("(instr(lower(c.key), lower(?)) > 0 OR instr(lower(c.value), lower(?)) > 0)")
            params.extend((query, query))
    if exclude_ids:
        ordered_ids = sorted(exclude_ids)
        placeholders = ",".join("?" for _ in ordered_ids)
        clauses.append(f"c.id NOT IN ({placeholders})")
        params.extend(ordered_ids)
    clauses.append(f"NOT EXISTS (SELECT 1 FROM memory_entries AS e WHERE e.key = c.key AND {_VISIBLE})")
    params.extend((principal.space_id, principal.bot_id, limit))
    rows = conn.execute(
        f"SELECT c.* FROM memory_candidates AS c WHERE {' AND '.join(clauses)} ORDER BY c.rowid DESC LIMIT ?",
        params,
    )
    return [{
        "id": row["id"], "scope": row["scope"], "key": row["key"], "kind": row["kind"], "text": row["value"],
        "verified": False,
        "source": {"origin": row["origin"], "reference": row["source_ref"], "task_id": row["source_task"],
                   "bot_id": row["source_bot"]},
    } for row in rows]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Memory limit must be between 1 and 100")
