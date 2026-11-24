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
from threading import Event, Lock, Thread
from typing import Any

from mcp.server.fastmcp import FastMCP

from .memory import CandidateKind, MemoryPrincipal, MemoryStore

_MAX_MCP_CALLS = 64
_MAX_MEMORY_SAVES = 16
_MAX_MCP_LINE = 64 * 1024


def memory_tool_functions(
    store: MemoryStore,
    principal: Callable[[], MemoryPrincipal],
    *,
    enforce_caps: bool = False,
) -> tuple[Callable, ...]:
    """Use the same identity-bound tools inside the controller and over MCP."""
    gate = Lock()
    calls = 0
    saves = 0

    def take_call(*, is_save: bool = False) -> None:
        nonlocal calls, saves
        if not enforce_caps:
            return
        with gate:
            if calls >= _MAX_MCP_CALLS:
                raise PermissionError("Memory session tool call limit reached")
            if is_save and saves >= _MAX_MEMORY_SAVES:
                raise PermissionError("Memory session save limit reached")
            calls += 1
            if is_save:
                saves += 1

    def memory_search(query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Find visible memory, with source and verification status on each record."""
        take_call()
        return store.search(principal(), query, limit=limit)

    def memory_get_rules() -> list[dict[str, Any]]:
        """Read the controller-published rules for the current memory session."""
        take_call()
        return store.get_rules(principal())

    def memory_save(
        key: str, text: str, source_ref: str, kind: CandidateKind = "lesson", scope: str = "space",
    ) -> dict[str, str]:
        """Share a short memory with its source, labeled unverified until confirmed."""
        if scope not in {"space", "bot"}:
            raise PermissionError("Memory grants can only propose space or bot memories")
        take_call(is_save=True)
        candidate_id = store.save_candidate(
            principal(), key, text, source_ref=source_ref, kind=kind, scope=scope,
        )
        return {"candidate_id": candidate_id, "status": "unverified"}

    def memory_recent(limit: int = 20) -> list[dict[str, Any]]:
        """Read recent visible entries and their verification status."""
        take_call()
        return store.recent(principal(), limit=limit)

    return memory_search, memory_get_rules, memory_save, memory_recent


def create_memory_server(store: MemoryStore, token: str) -> FastMCP:
    """Bind every MCP tool invocation to the controller-issued session grant."""
    store.principal_for_grant(token)
    server = FastMCP("DeepHeart memory")
    for function in memory_tool_functions(store, lambda: store.principal_for_grant(token), enforce_caps=True):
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

    command = [sys.executable, "-I", "-m", "deepheart.memory.memory_mcp", "--db", str(db), "--grant-file", str(grant)]
    environment = {"LANG": "C.UTF-8", "PATH": os.defpath}
    environment.update({key: os.environ[key] for key in EMBEDDING_ENV if key in os.environ})
    while not ended.is_set():
        try:
            client, _ = listener.accept()
        except TimeoutError:
            continue
        with client, subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=grant.parent, env=environment,
        ) as child:
            assert child.stdin is not None and child.stdout is not None
            client.settimeout(0.2)
            done = Event()

            def forward_in() -> None:
                pending = bytearray()
                try:
                    while not ended.is_set() and not done.is_set():
                        try:
                            chunk = client.recv(4096)
                        except TimeoutError:
                            continue
                        except OSError:
                            break
                        if not chunk:
                            break
                        pending.extend(chunk)
                        while b"\n" in pending:
                            idx = pending.index(b"\n")
                            line = bytes(pending[:idx + 1])
                            del pending[:idx + 1]
                            if len(line) > _MAX_MCP_LINE:
                                child.kill()
                                return
                            child.stdin.write(line)
                            child.stdin.flush()
                        if len(pending) > _MAX_MCP_LINE:
                            child.kill()
                            return
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        child.stdin.close()
                    except OSError:
                        pass

            def forward_out() -> None:
                try:
                    fd = child.stdout.fileno()
                    while not ended.is_set():
                        chunk = os.read(fd, 8192)
                        if not chunk:
                            break
                        client.sendall(chunk)
                except OSError:
                    pass
                finally:
                    done.set()

            reader = Thread(target=forward_in, daemon=True)
            writer = Thread(target=forward_out, daemon=True)
            reader.start()
            writer.start()
            while child.poll() is None:
                if ended.wait(0.1):
                    child.kill()
                    break
            done.set()
            reader.join(timeout=0.5)
            writer.join(timeout=0.5)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a controller-authorized DeepHeart memory session over MCP stdio")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--grant-file", required=True, type=Path)
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("Memory database does not exist")
    create_memory_server(MemoryStore(args.db), _read_grant(args.grant_file)).run(transport="stdio")


if __name__ == "__main__":
    main()
