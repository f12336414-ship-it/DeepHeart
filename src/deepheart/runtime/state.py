"""Private controller state directories, task locks, and checkpoint thread IDs."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from filelock import FileLock

from .errors import RelayError


def private_state_directory(path: Path) -> None:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise RelayError("The DeepHeart state directory must be private (mode 0700)")


def owned_directory(parent: Path, path: Path) -> bool:
    if path.parent != parent or path.is_symlink() or path.is_junction() or path.resolve() != path:
        return False
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and (os.name != "posix" or (
        info.st_uid == os.getuid() and info.st_mode & 0o077 == 0
    ))


def task_lock(state_dir: Path, task_id: str) -> FileLock:
    if not task_id or task_id != task_id.strip() or len(task_id) > 160 or any(ord(char) < 32 for char in task_id):
        raise RelayError("Task ID must contain 1–160 characters without control characters or surrounding whitespace")
    private_state_directory(state_dir)
    locks = state_dir / "locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    lock_name = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    return FileLock(locks / f"{lock_name}.lock", timeout=0)


def relay_thread(task_id: str) -> str:
    return f"queue:{task_id}"


def assistant_graph_thread(task_id: str, hop: int, lane: int, *, legacy: bool = False) -> str:
    if legacy:
        return f"{task_id}:{hop}:{lane}"
    return json.dumps(["assistance", task_id, hop, lane], ensure_ascii=False)


def fork_graph_thread(task_id: str, hop: int, *, legacy: bool = False) -> str:
    if legacy:
        return f"fork:{task_id}:{hop}"
    return json.dumps(["fork", task_id, hop], ensure_ascii=False)
