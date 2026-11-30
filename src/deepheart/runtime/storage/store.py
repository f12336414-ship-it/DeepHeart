from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from filelock import FileLock


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def submission_digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


class _SQLite:
    def __init__(self, db_path: str | Path, schema: str) -> None:
        if str(db_path) in {"", ":memory:"}:
            raise ValueError("DeepHeart state requires a durable database path")
        self.path = Path(db_path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        schema_lock = self.path.with_name(self.path.name + ".schema.lock")
        with FileLock(schema_lock, timeout=10), self.connect() as conn:
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(schema)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA synchronous=FULL")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn


_ARTIFACT_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    task_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    content BLOB NOT NULL,
    PRIMARY KEY (task_id, artifact_id)
);
CREATE TABLE IF NOT EXISTS artifact_retention (
    task_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    stored_at REAL NOT NULL,
    PRIMARY KEY (task_id, artifact_id)
);
CREATE TABLE IF NOT EXISTS artifact_intake (
    task_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    lock_id TEXT NOT NULL,
    staged_at REAL NOT NULL,
    created_retention INTEGER NOT NULL DEFAULT 0 CHECK (created_retention IN (0, 1)),
    PRIMARY KEY (task_id, artifact_id)
);
"""

_WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"
}


def _path_component(value: str) -> str:
    if (
        not value
        or value.endswith((" ", "."))
        or any(ord(char) < 32 or char in '/\\:<>"|?*' for char in value)
        or value.split(".")[0].rstrip().upper() in _WINDOWS_DEVICES
    ):
        raise ValueError(f"Invalid artifact path component: {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class Artifact:
    artifact_id: str
    filename: str
    content: bytes


class ArtifactConflict(ValueError):
    """An immutable artifact ID already refers to a different file."""


class ArtifactLimit(ValueError):
    """The selected input artifacts exceed the byte budget."""


class ArtifactWriter(Protocol):
    def put(self, task_id: str, filename: str, content: str | bytes, *, artifact_id: str | None = None) -> str: ...


class _IntakeWriter:
    def __init__(self, conn: sqlite3.Connection, owners: Mapping[str, str]) -> None:
        self._conn = conn
        self._owners = owners

    def put(self, task_id: str, filename: str, content: str | bytes, *, artifact_id: str | None = None) -> str:
        owner = self._owners[task_id]
        artifact_id, inserted, created_retention = ArtifactStore._put(self._conn, task_id, filename, content, artifact_id)
        if inserted:
            self._conn.execute(
                "INSERT INTO artifact_intake (task_id, artifact_id, lock_id, staged_at, created_retention) VALUES (?, ?, ?, ?, ?)",
                (task_id, artifact_id, owner, time.time(), created_retention),
            )
        return artifact_id


class ArtifactStore:
    """Control-plane snapshot storage. Callers supply the task's authorized IDs."""

    def __init__(self, db_path: str | Path) -> None:
        self._db = _SQLite(db_path, _ARTIFACT_SCHEMA)
        with self._db.write() as conn:
            if not any(row["name"] == "created_retention" for row in conn.execute("PRAGMA table_info(artifact_intake)")):
                # Legacy intakes cannot prove whether the digest predated capture.
                conn.execute("ALTER TABLE artifact_intake ADD COLUMN created_retention INTEGER NOT NULL DEFAULT 0")

    def put(
        self,
        task_id: str,
        filename: str,
        content: str | bytes,
        *,
        artifact_id: str | None = None,
    ) -> str:
        with self._db.write() as conn:
            return self._put(conn, task_id, filename, content, artifact_id)[0]

    @staticmethod
    def _put(
        conn: sqlite3.Connection, task_id: str, filename: str, content: str | bytes, artifact_id: str | None,
    ) -> tuple[str, bool, bool]:
        if not task_id:
            raise ValueError("Artifact task ID is required")
        if not isinstance(content, (str, bytes, bytearray)):
            raise TypeError("Artifact content must be str or bytes")
        filename = _path_component(filename)
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        digest = hashlib.sha256(filename.encode("utf-8") + b"\0" + data).hexdigest()
        if artifact_id is None:
            artifact_id = digest
        artifact_id = _path_component(artifact_id)
        identity = (task_id, artifact_id)
        known = conn.execute("SELECT digest FROM artifact_retention WHERE task_id = ? AND artifact_id = ?",
                             identity).fetchone()
        if known is not None and known["digest"] != digest:
            raise ArtifactConflict(f"Artifact {artifact_id!r} already exists in task {task_id!r}")
        stored = conn.execute("SELECT 1 FROM artifacts WHERE task_id = ? AND artifact_id = ?", identity).fetchone()
        if stored is not None:
            if known is None:
                row = conn.execute("SELECT filename, content FROM artifacts WHERE task_id = ? AND artifact_id = ?",
                                   identity).fetchone()
                if (row["filename"], row["content"]) != (filename, data):
                    raise ArtifactConflict(f"Artifact {artifact_id!r} already exists in task {task_id!r}")
            return artifact_id, False, False
        conn.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?)", (*identity, filename, data))
        conn.execute(
            """
            INSERT INTO artifact_retention VALUES (?, ?, ?, ?)
            ON CONFLICT(task_id, artifact_id) DO UPDATE SET stored_at = excluded.stored_at
            """,
            (*identity, digest, time.time()),
        )
        return artifact_id, True, known is None

    @contextmanager
    def stage_intake(self, owners: Mapping[str, str]) -> Iterator[ArtifactWriter]:
        """Capture atomically while holding the listed intake locks and after checking for existing tasks."""
        with self._db.write() as conn:
            for task_id, lock_id in owners.items():
                if conn.execute("SELECT 1 FROM artifact_intake WHERE task_id = ? AND lock_id != ?",
                                (task_id, lock_id)).fetchone():
                    raise ArtifactConflict(f"Artifact intake for {task_id!r} belongs to a different task lock")
                self._resolve_intake(conn, task_id, lock_id, keep=False, older_than=float("inf"))
            yield _IntakeWriter(conn, owners)

    def staged_intakes(self, *, older_than: float) -> tuple[tuple[str, str], ...]:
        with self._db.connect() as conn:
            return tuple((row[0], row[1]) for row in conn.execute(
                "SELECT DISTINCT task_id, lock_id FROM artifact_intake WHERE staged_at <= ? ORDER BY task_id",
                (older_than,),
            ))

    def resolve_intake(self, task_id: str, lock_id: str, *, keep: bool, older_than: float = float("inf")) -> int:
        """Adopt a committed intake or collect staged content under the same task lock."""
        with self._db.write() as conn:
            return self._resolve_intake(conn, task_id, lock_id, keep=keep, older_than=older_than)

    @staticmethod
    def _resolve_intake(conn: sqlite3.Connection, task_id: str, lock_id: str, *, keep: bool, older_than: float) -> int:
        identity = (task_id, lock_id, older_than)
        removed = 0
        if not keep:
            removed = conn.execute(
                """DELETE FROM artifacts WHERE task_id = ? AND artifact_id IN (
                    SELECT artifact_id FROM artifact_intake WHERE task_id = ? AND lock_id = ? AND staged_at <= ?
                )""", (task_id, *identity),
            ).rowcount
            conn.execute(
                """DELETE FROM artifact_retention WHERE task_id = ? AND artifact_id IN (
                    SELECT artifact_id FROM artifact_intake WHERE task_id = ? AND lock_id = ? AND staged_at <= ?
                    AND created_retention = 1
                )""", (task_id, *identity),
            )
        conn.execute("DELETE FROM artifact_intake WHERE task_id = ? AND lock_id = ? AND staged_at <= ?", identity)
        return removed

    def read(self, task_id: str, artifact_id: str, *, max_bytes: int | None = None) -> Artifact:
        return self._read_many(task_id, (artifact_id,), max_bytes=max_bytes)[0]

    def size(self, task_id: str, artifact_id: str) -> int:
        with self._db.connect() as conn:
            row = conn.execute("SELECT length(content) FROM artifacts WHERE task_id = ? AND artifact_id = ?",
                               (task_id, artifact_id)).fetchone()
        if row is None:
            raise KeyError(f"Artifact {artifact_id!r} does not exist in task {task_id!r}")
        return row[0]

    def list_task_artifacts(self, task_id: str) -> list[dict[str, str | int]]:
        """List stored artifact metadata for one task without loading raw bytes."""
        with self._db.connect() as conn:
            return [
                {"artifact_id": row["artifact_id"], "filename": row["filename"], "size_bytes": row["size_bytes"]}
                for row in conn.execute(
                    "SELECT artifact_id, filename, length(content) AS size_bytes FROM artifacts WHERE task_id = ? ORDER BY rowid",
                    (task_id,),
                )
            ]

    def collect_unreferenced(self, task_id: str, live_ids: Iterable[str], *, older_than: float) -> tuple[str, ...]:
        """Collect stamped, expired content for a controller-locked finalized task."""
        live = frozenset(live_ids)
        with self._db.write() as conn:
            rows = conn.execute(
                """
                SELECT artifacts.artifact_id FROM artifacts JOIN artifact_retention USING (task_id, artifact_id)
                LEFT JOIN artifact_intake USING (task_id, artifact_id)
                WHERE task_id = ? AND stored_at <= ? AND artifact_intake.task_id IS NULL ORDER BY artifact_id
                """,
                (task_id, older_than),
            )
            expired = tuple(row[0] for row in rows if row[0] not in live)
            conn.executemany("DELETE FROM artifacts WHERE task_id = ? AND artifact_id = ?", ((task_id, aid) for aid in expired))
        return expired

    def _read_many(
        self, task_id: str, artifact_ids: Iterable[str], *, max_bytes: int | None = None,
    ) -> list[Artifact]:
        artifacts = []
        ids = tuple(dict.fromkeys(artifact_ids))
        with self._db.connect() as conn:
            if max_bytes is not None:
                if max_bytes < 0:
                    raise ValueError("Artifact byte budget must be nonnegative")
                conn.execute("BEGIN")
                total = 0
                for artifact_id in ids:
                    row = conn.execute(
                        "SELECT length(content) FROM artifacts WHERE task_id = ? AND artifact_id = ?",
                        (task_id, artifact_id),
                    ).fetchone()
                    if row is None:
                        raise KeyError(f"Artifact {artifact_id!r} does not exist in task {task_id!r}")
                    total += row[0]
                    if total > max_bytes:
                        raise ArtifactLimit(f"Handoff artifacts exceed {max_bytes} bytes")
            for artifact_id in ids:
                row = conn.execute(
                    "SELECT filename, content FROM artifacts WHERE task_id = ? AND artifact_id = ?",
                    (task_id, artifact_id),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Artifact {artifact_id!r} does not exist in task {task_id!r}")
                artifacts.append(Artifact(artifact_id, row["filename"], row["content"]))
        return artifacts

    def read_only_view(self, task_id: str, artifact_ids: Iterable[str]) -> dict[str, str]:
        """Return a UTF-8 text snapshot for prompt input."""
        return {
            f"/inputs/{artifact.artifact_id}/{artifact.filename}": artifact.content.decode("utf-8")
            for artifact in self._read_many(task_id, artifact_ids)
        }

    def materialize(
        self, task_id: str, artifact_ids: Iterable[str], target: str | Path, *, max_bytes: int | None = None,
    ) -> Path:
        """Prepare a fresh input tree for the runner's read-only mount."""
        artifacts = self._read_many(task_id, artifact_ids, max_bytes=max_bytes)
        target = Path(target)
        target.mkdir(mode=0o700)
        try:
            for artifact in artifacts:
                folder = target / artifact.artifact_id
                folder.mkdir(mode=0o700)
                with (folder / artifact.filename).open("xb") as file:
                    file.write(artifact.content)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        return target


_EFFECT_SCHEMA = """
CREATE TABLE IF NOT EXISTS effects (
    operation_id TEXT PRIMARY KEY NOT NULL,
    request TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ready', 'pending', 'completed')),
    result TEXT,
    CHECK ((status = 'completed') = (result IS NOT NULL))
);
"""


class EffectConflict(ValueError):
    """An operation ID was reused with different data."""


class EffectNotStarted(RuntimeError):
    """A trusted adapter confirmed it failed before performing an operation."""


class IndeterminateEffect(RuntimeError):
    """An operation may already have run and needs reconciliation."""


class EffectStore:
    """Reserve each external operation durably before dispatching it."""

    def __init__(self, db_path: str | Path) -> None:
        self._db = _SQLite(db_path, _EFFECT_SCHEMA)

    def operation_status(self, operation_id: str) -> str | None:
        with self._db.connect() as conn:
            row = conn.execute("SELECT status FROM effects WHERE operation_id = ?", (operation_id,)).fetchone()
        return row[0] if row else None

    def completed_result(self, operation_id: str) -> Any | None:
        """Read a completed receipt without creating or dispatching an effect."""
        with self._db.connect() as conn:
            row = conn.execute("SELECT result FROM effects WHERE operation_id = ? AND status = 'completed'",
                               (operation_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def operations_count(self, prefix: str, *, status: str | None = None) -> int:
        with self._db.connect() as conn:
            return conn.execute(
                "SELECT count(*) FROM effects WHERE operation_id >= ? AND operation_id < ? AND (? IS NULL OR status = ?)",
                (prefix, prefix + "\uffff", status, status),
            ).fetchone()[0]

    def completed_operations(self, prefix: str) -> Iterator[tuple[Any, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT request, result FROM effects WHERE operation_id >= ? AND operation_id < ? AND status = 'completed'",
                (prefix, prefix + "\uffff"),
            )
            for row in rows:
                yield json.loads(row[0]), json.loads(row[1])

    def operation_ids(self, prefix: str) -> tuple[str, ...]:
        with self._db.connect() as conn:
            return tuple(row[0] for row in conn.execute(
                "SELECT operation_id FROM effects WHERE operation_id >= ? AND operation_id < ?", (prefix, prefix + "\uffff"),
            ))

    def read_completed_alias(self, alias_id: str, original_id: str, request: Any, *, bind: bool) -> tuple[bool, Any]:
        """Resolve or atomically bind a legacy receipt without dispatching its action."""
        relation = _json(original_id)
        with self._db.write() as conn:
            alias = conn.execute("SELECT request FROM effects WHERE operation_id = ?", (alias_id,)).fetchone()
            if alias is None and not bind:
                return False, None
            if alias is not None and alias[0] != relation:
                raise EffectConflict("The call ID is already bound to a different legacy receipt")
            source = conn.execute("SELECT request, result, status FROM effects WHERE operation_id = ?", (original_id,)).fetchone()
            if source is None or source["status"] != "completed":
                if alias is not None or (source is not None and source["status"] == "pending"):
                    raise IndeterminateEffect("The original tool result could not be recovered")
                return False, None
            if source["request"] != _json(request):
                raise EffectConflict("The original tool receipt belongs to a different request")
            if alias is None:
                conn.execute("INSERT INTO effects VALUES (?, ?, 'completed', ?)", (alias_id, relation, relation))
            return True, json.loads(source["result"])

    def compact_http_responses(self, prefix: str) -> int:
        """Retain completed HTTP receipt metadata and digests after body retention expires."""
        with self._db.write() as conn:
            ids = [row[0] for row in conn.execute(
                """SELECT operation_id FROM effects WHERE operation_id >= ? AND operation_id < ?
                    AND status = 'completed' AND json_type(result, '$.body') = 'text'""",
                (prefix, prefix + "\uffff"),
            )]
            for operation_id in ids:
                row = conn.execute("SELECT result FROM effects WHERE operation_id = ?", (operation_id,)).fetchone()
                data = json.loads(row[0])
                body = data.pop("body").encode("utf-8")
                data.update(body_sha256=hashlib.sha256(body).hexdigest(), body_bytes=len(body))
                conn.execute("UPDATE effects SET result = ? WHERE operation_id = ?", (_json(data), operation_id))
            return len(ids)

    def execute_on_dispatch(self, operation_id: str, request: Any, action: Callable[[Callable[[], None]], Any]) -> Any:
        """Keep preflight replayable until a trusted transport commits its dispatch marker."""
        if not operation_id:
            raise ValueError("An operation ID is required")
        encoded = _json(request)
        with self._db.write() as conn:
            conn.execute("INSERT OR IGNORE INTO effects(operation_id,request,status) VALUES(?,?,'ready')",
                         (operation_id, encoded))
            row = conn.execute("SELECT request,status,result FROM effects WHERE operation_id=?", (operation_id,)).fetchone()
            if row["request"] != encoded:
                raise EffectConflict(f"Operation {operation_id!r} has different approved input")
            if row["status"] == "completed":
                return json.loads(row["result"])
            if row["status"] == "pending":
                raise IndeterminateEffect(f"Operation {operation_id!r} has an unresolved outcome")

        started = False

        def begin():
            nonlocal started
            with self._db.write() as conn:
                changed = conn.execute("UPDATE effects SET status='pending' WHERE operation_id=? AND status='ready'",
                                       (operation_id,)).rowcount
                if not changed:
                    raise IndeterminateEffect(f"Another worker already dispatched operation {operation_id!r}")
            started = True

        try:
            result = action(begin)
            if not started:
                raise EffectNotStarted("Transport did not begin the approved call")
        except IndeterminateEffect:
            if not started and self.operation_status(operation_id) == "completed":
                return self.completed_result(operation_id)
            raise
        except Exception as exc:
            if started:
                raise IndeterminateEffect(f"Operation {operation_id!r} has an unresolved outcome") from exc
            raise EffectNotStarted(f"Operation {operation_id!r} failed before dispatch") from exc
        return self._save_result(operation_id, result)

    def execute(
        self,
        operation_id: str,
        request: Any,
        action: Callable[[str], Any],
        *,
        reconcile: Callable[[str], Any | None] | None = None,
        resume: Callable[[str], Any | None] | None = None,
        rollback_on: tuple[type[BaseException], ...] = (),
    ) -> Any:
        """Execute a new operation or reconcile it, with opt-in journaled continuation."""
        if not operation_id:
            raise ValueError("An operation ID is required")
        encoded_request = _json(request)
        with self._db.write() as conn:
            row = conn.execute("SELECT * FROM effects WHERE operation_id = ?", (operation_id,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO effects (operation_id, request, status) VALUES (?, ?, 'pending')",
                    (operation_id, encoded_request),
                )
                dispatch = True
            else:
                if row["request"] != encoded_request:
                    raise EffectConflict(f"Operation {operation_id!r} is already reserved for a different request")
                if row["status"] == "completed":
                    return json.loads(row["result"])
                dispatch = row["status"] == "ready"
                if dispatch:
                    conn.execute("UPDATE effects SET status = 'pending' WHERE operation_id = ?", (operation_id,))

        try:
            if dispatch:
                result = action(operation_id)
            else:
                result = reconcile(operation_id) if reconcile is not None else None
                if result is None and resume is not None:
                    result = resume(operation_id)
                if result is None:
                    raise IndeterminateEffect(f"Operation {operation_id!r} has an unresolved outcome")
        except EffectNotStarted as error:
            if not dispatch:
                raise IndeterminateEffect(f"Could not reconcile operation {operation_id!r}") from error
            with self._db.write() as conn:
                conn.execute(
                    "UPDATE effects SET status = 'ready' WHERE operation_id = ? AND status = 'pending'",
                    (operation_id,),
                )
            raise
        except IndeterminateEffect:
            raise
        except Exception as error:
            if dispatch and rollback_on and isinstance(error, rollback_on):
                with self._db.write() as conn:
                    conn.execute(
                        "UPDATE effects SET status = 'ready' WHERE operation_id = ? AND status = 'pending'",
                        (operation_id,),
                    )
                raise
            raise IndeterminateEffect(f"Operation {operation_id!r} has an unresolved outcome: {error}") from error

        return self._save_result(operation_id, result)

    def _save_result(self, operation_id: str, result: Any) -> Any:
        try:
            encoded_result = _json(result)
            with self._db.write() as conn:
                updated = conn.execute(
                    "UPDATE effects SET status = 'completed', result = ? WHERE operation_id = ? AND status = 'pending'",
                    (encoded_result, operation_id),
                )
                if not updated.rowcount:
                    stored = conn.execute("SELECT result FROM effects WHERE operation_id = ?", (operation_id,)).fetchone()
                    if stored["result"] != encoded_result:
                        raise EffectConflict(f"Operation {operation_id!r} has conflicting results")
        except EffectConflict:
            raise
        except Exception as error:
            raise IndeterminateEffect(f"Could not persist the outcome of operation {operation_id!r}") from error
        return json.loads(encoded_result)
