from __future__ import annotations

import argparse
import os
import socket
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from typing import Any

from mcp.server.fastmcp import FastMCP

from .memory import CandidateKind, MemoryPrincipal, MemoryStore


def memory_tool_functions(store: MemoryStore, principal: Callable[[], MemoryPrincipal]) -> tuple[Callable, ...]:
    """Use the same identity-bound tools inside the controller and over MCP."""
    def memory_search(query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Find visible memory, with source and verification status on each record."""
        return store.search(principal(), query, limit=limit)

    def memory_get_rules() -> list[dict[str, Any]]:
        """Read the controller-published rules for the current memory session."""
        return store.get_rules(principal())

    def memory_save(
        key: str, text: str, source_ref: str, kind: CandidateKind = "lesson", scope: str = "space",
    ) -> dict[str, str]:
        """Share a short memory with its source, labeled unverified until confirmed."""
        if scope not in {"space", "bot"}:
            raise PermissionError("Memory grants can only propose space or bot memories")
        candidate_id = store.save_candidate(
            principal(), key, text, source_ref=source_ref, kind=kind, scope=scope,
        )
        return {"candidate_id": candidate_id, "status": "unverified"}

    def memory_recent(limit: int = 20) -> list[dict[str, Any]]:
        """Read recent visible entries and their verification status."""
        return store.recent(principal(), limit=limit)

    return memory_search, memory_get_rules, memory_save, memory_recent


def create_memory_server(store: MemoryStore, token: str) -> FastMCP:
    """Bind every MCP tool invocation to the controller-issued session grant."""
    store.principal_for_grant(token)
    server = FastMCP("FastBot memory")
    for function in memory_tool_functions(store, lambda: store.principal_for_grant(token)):
        server.tool()(function)

    return server


def write_grant_file(
    store: MemoryStore, principal: MemoryPrincipal, target: Path, *, lifetime_seconds: float = 900,
) -> Path:
    """Place a fresh grant in the controller's private runtime directory."""
    token = store.issue_grant(principal, lifetime_seconds=lifetime_seconds)
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as file:
            file.write(token)
    except BaseException:
        store.revoke_grant(token)
        raise
    return target


def _read_grant(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "r", encoding="ascii") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid())):
            raise PermissionError("Memory session grant must be a private regular file owned by the controller")
        return file.read(128).strip()


@contextmanager
def memory_stdio_socket(
    store: MemoryStore, principal: MemoryPrincipal, directory: Path, *, timeout: float = 600,
) -> Iterator[Path]:
    """Provide a private Unix socket carrying MCP stdio for one isolated hop."""
    directory = directory.resolve(strict=True)
    if os.name != "posix" or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise PermissionError("Memory socket requires a controller-owned private Unix directory")
    address = directory / "memory.sock"
    grant = write_grant_file(store, principal, directory / "memory.grant", lifetime_seconds=timeout + 10)
    token = _read_grant(grant)
    ended = Event()
    bound = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(address))
            bound = True
            address.chmod(0o600)
            listener.listen(2)
            listener.settimeout(0.1)
            serve = Thread(target=_serve_stdio, args=(listener, store.path, grant, ended), daemon=True)
            serve.start()
            try:
                yield address
            finally:
                ended.set()
                serve.join()
    finally:
        store.revoke_grant(token)
        grant.unlink(missing_ok=True)
        if bound:
            address.unlink(missing_ok=True)


def _serve_stdio(listener: socket.socket, db: Path, grant: Path, ended: Event) -> None:
    from .memory_vectors import EMBEDDING_ENV

    command = [sys.executable, "-I", "-m", "fastbot.memory_mcp", "--db", str(db), "--grant-file", str(grant)]
    environment = {"LANG": "C.UTF-8", "PATH": os.defpath}
    environment.update({key: os.environ[key] for key in EMBEDDING_ENV if key in os.environ})
    while not ended.is_set():
        try:
            client, _ = listener.accept()
        except TimeoutError:
            continue
        with client, subprocess.Popen(
            command, stdin=client, stdout=client, stderr=subprocess.DEVNULL,
            cwd=grant.parent, env=environment,
        ) as child:
            while child.poll() is None:
                if ended.wait(0.1):
                    child.kill()
                    break


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a controller-authorized FastBot memory session over MCP stdio")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--grant-file", required=True, type=Path)
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("Memory database does not exist")
    create_memory_server(MemoryStore(args.db), _read_grant(args.grant_file)).run(transport="stdio")


if __name__ == "__main__":
    main()
