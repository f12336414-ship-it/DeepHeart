"""Show one authorized PDF snapshot as read-only raster pages on a private desktop."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import struct
import sys
import time
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread, current_thread, main_thread
from uuid import uuid4

from filelock import Timeout

from . import document_viewer
from deepheart.capabilities.browser.desktop_view import DesktopDisplay
from .documents import DocumentSearch
from deepheart.runtime.sandbox import LinuxSandbox, PopplerMounts, SandboxLimits, ToolBlockedError, ToolExecutionError
from deepheart.runtime.state import owned_directory as _owned_directory, private_state_directory, task_lock
from deepheart.runtime.storage.checkpoints import (
    RuntimeStoreProvider,
    SQLiteCheckpointProvider,
    extract_relay_artifact_ids,
    read_relay_checkpoint_values,
)
from deepheart.runtime.storage.store import Artifact, ArtifactLimit, ArtifactStore
from deepheart.scheduling.scheduler import queued_task

_MAX_PDF_BYTES = 64 * 1024**2
_MAX_PAGES = 24
_MAX_DIMENSION = 1440
_MAX_PAGE_BYTES = 8 * 1024**2
_RASTER = re.compile(r"page-([0-9]{1,6})\.png")
_PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
_CLOSE_RECEIPT = re.compile(r"(?m)^deepheart-document-view:(returned|closed|timed_out)$")
_LEGACY_SESSION_NAME = re.compile(r"[0-9a-f]{32}")
_DIRECTORY_SESSION_NAME = re.compile(r"view-[0-9a-f]{32}")
_LEGACY_LEASE = "fastbot-local-pdf-view/v1"
_DIRECTORY_LEASE = "fastbot-local-pdf-view/v2"


@contextmanager
def _view_directory_lock(base: Path, directory: Path):
    import fcntl

    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # An opener racing directory removal must not operate on a stale or replaced path.
        if (not _owned_directory(base, directory)
                or not os.path.samestat(os.fstat(descriptor), directory.stat(follow_symlinks=False))):
            raise ValueError("Document view directory changed while acquiring its lock")
        yield
    finally:
        os.close(descriptor)


def _remove_view_storage(directory: Path, kind: str) -> None:
    if kind == _LEGACY_LEASE:
        shutil.rmtree(directory)
        return
    marker = directory / "lease.json"
    # Keep the lease until the last view file is gone so GC can retry a partial removal.
    for path in directory.iterdir():
        if path == marker:
            continue
        if not path.is_symlink() and not path.is_junction() and path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    marker.unlink(missing_ok=True)
    directory.rmdir()


@contextmanager
def _view_storage(state_dir: Path, task_id: str, expires_at: float):
    private_state_directory(state_dir)
    base = state_dir / "document-views"
    base.mkdir(mode=0o700, exist_ok=True)
    if not _owned_directory(state_dir, base):
        raise PermissionError("Document view storage must be a private directory inside DeepHeart state")
    identifier = uuid4().hex
    directory_locks = os.name == "posix"
    directory = base / (f"view-{identifier}" if directory_locks else identifier)
    kind = _DIRECTORY_LEASE if directory_locks else _LEGACY_LEASE
    with ExitStack() as locks:
        if not directory_locks:
            locks.enter_context(task_lock(state_dir, f"document-view:{identifier}"))
        directory.mkdir(mode=0o700)
        if directory_locks:
            created = directory.stat(follow_symlinks=False)
            try:
                locks.enter_context(_view_directory_lock(base, directory))
            except BaseException:
                with suppress(OSError):
                    if os.path.samestat(created, directory.stat(follow_symlinks=False)):
                        directory.rmdir()
                raise
        try:
            with (directory / "lease.json").open("x", encoding="ascii") as marker:
                json.dump({"kind": kind, "task": hashlib.sha256(task_id.encode()).hexdigest(),
                           "expires_at": expires_at}, marker)
                marker.flush()
                os.fsync(marker.fileno())
            yield directory
        finally:
            if _owned_directory(base, directory):
                _remove_view_storage(directory, kind)


def collect_document_views(state_dir: Path, *, now: float) -> int:
    """Reclaim expired controller-owned view directories after checking the live view lock."""
    if not math.isfinite(now):
        raise ValueError("Document view collection requires a finite clock value")
    base = state_dir / "document-views"
    if not _owned_directory(state_dir, base):
        return 0
    removed = 0
    for directory in base.iterdir():
        if _LEGACY_SESSION_NAME.fullmatch(directory.name):
            kind = _LEGACY_LEASE
        elif os.name == "posix" and _DIRECTORY_SESSION_NAME.fullmatch(directory.name):
            kind = _DIRECTORY_LEASE
        else:
            continue
        marker = directory / "lease.json"
        try:
            # A v2 directory is visible before creation locks it, but the lease is published only after the lock.
            if not _owned_directory(base, directory) or marker.is_symlink() or not marker.is_file():
                continue
            lock = (task_lock(state_dir, f"document-view:{directory.name}") if kind == _LEGACY_LEASE
                    else _view_directory_lock(base, directory))
            with lock:
                if not _owned_directory(base, directory):
                    continue
                if marker.is_symlink() or not marker.is_file():
                    continue
                with marker.open("rb") as file:
                    lease = json.loads(file.read(512))
                if (not isinstance(lease, dict) or lease.get("kind") != kind
                        or not re.fullmatch(r"[0-9a-f]{64}", str(lease.get("task")))):
                    continue
                expires = lease.get("expires_at")
                if type(expires) not in {int, float} or not math.isfinite(expires) or expires > now:
                    continue
                _remove_view_storage(directory, kind)
                removed += 1
        except (OSError, Timeout, ValueError):
            continue
    return removed


def _approved_pdf(state_dir: Path, task_id: str, artifact_id: str, provider: RuntimeStoreProvider | None) -> Artifact:
    root = state_dir.resolve()
    owner = queued_task(state_dir, task_id, stores=provider)
    thread = f"queue:{task_id}" if owner is not None else task_id
    checkpoints = provider.checkpoints if provider is not None else SQLiteCheckpointProvider(root)
    state = read_relay_checkpoint_values(checkpoints, thread)
    allowed = extract_relay_artifact_ids(state) if state is not None else set()
    artifacts = provider.artifacts() if provider is not None else ArtifactStore(root / "relay.sqlite")
    if state and state.get("document_manifest_id"):
        allowed.update(DocumentSearch(artifacts, thread, state["document_manifest_id"], state_dir=state_dir).artifact_ids)
    if owner is not None and owner.payload.get("kind") == "assistance":
        allowed.update(owner.payload.get("snapshot_ids", ()))
        manifest = owner.payload.get("document_manifest_id")
        if manifest:
            allowed.update(DocumentSearch(artifacts, thread, manifest, state_dir=state_dir).artifact_ids)
    if artifact_id not in allowed:
        raise PermissionError("The artifact is outside this task's approved inputs and evidence")
    item = artifacts.read(thread, artifact_id, max_bytes=_MAX_PDF_BYTES)
    if Path(item.filename).suffix.lower() != ".pdf" or not item.content.startswith(b"%PDF-"):
        raise ValueError("The selected immutable artifact is not a PDF")
    return item


def _raster_pages(
    sandbox: LinuxSandbox, source: Path, output: Path, first: int, last: int, timeout: float,
) -> list[str]:
    library_dir = os.getenv("DEEPHEART_POPPLER_LIBDIR")
    poppler = PopplerMounts(Path(os.getenv("DEEPHEART_PDFTOPPM_BIN", "/usr/bin/pdftoppm")),
                            Path(library_dir) if library_dir else None, program="pdftoppm")
    result = sandbox.run([
        "/usr/bin/prlimit", f"--fsize={_MAX_PAGE_BYTES}:{_MAX_PAGE_BYTES}", "--", "/opt/deepheart/pdftoppm",
        "-png", "-hide-annotations", "-forcenum", "-scale-to", str(_MAX_DIMENSION),
        "-f", str(first), "-l", str(last), "/inputs/source.pdf", "/workspace/page",
    ], output, inputs=source, writable=True, poppler=poppler, timeout=timeout)
    if result.returncode == 127:
        raise ToolBlockedError("Poppler runtime libraries are unavailable in the PDF rendering sandbox")
    if result.returncode != 0:
        raise ValueError("Poppler could not render the selected pages from this PDF")
    pages: list[tuple[int, str]] = []
    for path in output.iterdir():
        match = _RASTER.fullmatch(path.name)
        info = path.lstat()
        if not match or not stat.S_ISREG(info.st_mode) or not 24 <= info.st_size <= _MAX_PAGE_BYTES:
            raise ValueError("Unexpected output from the PDF rendering sandbox")
        with path.open("rb") as image:
            header = image.read(24)
        if not header.startswith(_PNG_HEADER) or len(header) != 24:
            raise ValueError("The PDF renderer returned an invalid PNG")
        width, height = struct.unpack(">II", header[16:24])
        number = int(match[1])
        if not (1 <= width <= _MAX_DIMENSION and 1 <= height <= _MAX_DIMENSION and first <= number <= last):
            raise ValueError("The PDF renderer returned an out-of-range page")
        pages.append((number, path.name))
        if len(pages) > _MAX_PAGES:
            raise ValueError("PDF rendering exceeded the selected page limit")
    pages.sort()
    if not pages or [number for number, _ in pages] != list(range(first, first + len(pages))):
        raise ValueError("The PDF does not contain the selected page range")
    return [name for _, name in pages]


def open_view(
    state_dir: Path, task_id: str, artifact_id: str, *, first: int = 1, last: int | None = None,
    timeout: float = 300, cancel: Event | None = None, stores: RuntimeStoreProvider | None = None,
) -> dict:
    if last is None:
        last = min(10_000, first + _MAX_PAGES - 1)
    if not 1 <= first <= last <= 10_000 or last - first + 1 > _MAX_PAGES:
        raise ValueError("Select up to 24 consecutive PDF pages between 1 and 10,000")
    if not math.isfinite(timeout) or not 1 <= timeout <= 3600:
        raise ValueError("Document view timeout must be between 1 and 3600 seconds")
    active = cancel if cancel is not None else Event()
    receipt = {"task_id": task_id, "artifact_id": artifact_id}
    deadline = time.monotonic() + timeout
    state_dir = state_dir.resolve()
    private_state_directory(state_dir)
    pdf = _approved_pdf(state_dir, task_id, artifact_id, stores)
    sandbox = LinuxSandbox(bwrap=Path(os.getenv("DEEPHEART_BWRAP_BIN", "/usr/bin/bwrap")),
                           limits=SandboxLimits(memory_bytes=512 * 1024**2, tasks=32))
    sandbox.cancel_event = active
    try:
        sandbox.preflight()
        desktop = DesktopDisplay.from_environment(sandbox)
        # The extra margin lets the existing systemd scope ceiling reap an
        # orphaned renderer or display client before crash-recovery collects it.
        with _view_storage(state_dir, task_id, time.time() + timeout + 30) as root:
            source, pages, workspace = (root / name for name in ("source", "pages", "viewer"))
            for folder in (source, pages, workspace):
                folder.mkdir(mode=0o700)
            (source / "source.pdf").write_bytes(pdf.content)
            names = _raster_pages(sandbox, source, pages, first, last, max(0.01, min(45, deadline - time.monotonic())))
            receipt.update(first_page=first, last_page=first + len(names) - 1)
            (pages / "viewer.py").write_bytes(Path(document_viewer.__file__).read_bytes())
            status = _present(sandbox, desktop, task_id, pages, workspace, first, names, deadline, active)
    except (ToolBlockedError, ToolExecutionError):
        if active.is_set():
            status = "cancelled"
        elif time.monotonic() >= deadline:
            status = "timed_out"
        else:
            raise
    return {**receipt, "status": status}


def _present(sandbox: LinuxSandbox, desktop: DesktopDisplay, task_id: str, pages: Path, workspace: Path,
             first: int, names: list[str], deadline: float, cancel: Event) -> str:
    remaining = deadline - time.monotonic()
    if cancel.is_set() or remaining <= 0:
        return "cancelled" if cancel.is_set() else "timed_out"
    with desktop.open(task_id, time.time() + remaining) as display:
        libraries = os.getenv("DEEPHEART_TK_LIBRARY_DIR")
        mounts = replace(display.mounts, tk_runtime=Path(os.getenv("DEEPHEART_TK_RUNTIME_DIR", "/usr")),
                         tk_libraries=Path(libraries) if libraries else None)
        stopping, finished = Event(), Event()

        def watch() -> None:
            while not finished.wait(0.05):
                if cancel.is_set() or display.closed.is_set():
                    stopping.set()
                    return

        watcher = Thread(target=watch, daemon=True)
        watcher.start()
        sandbox.cancel_event = stopping
        try:
            remaining = deadline - time.monotonic()
            if cancel.is_set() or remaining <= 0:
                return "cancelled" if cancel.is_set() else "timed_out"
            result = sandbox.run([
                "/usr/bin/python3", "-I", "-S", "/inputs/viewer.py", str(first), str(max(1, int(remaining * 1000))), *names,
            ], workspace, inputs=pages, display=mounts, timeout=remaining)
            if display.closed.is_set():
                return "closed"
            returned = _CLOSE_RECEIPT.search(result.output)
            if result.returncode == 0 and returned:
                return returned[1]
            raise ToolBlockedError("The native PDF view could not open. Check python3-tk and the private display")
        except (ToolBlockedError, ToolExecutionError):
            if cancel.is_set():
                return "cancelled"
            if display.closed.is_set():
                return "closed"
            raise
        finally:
            finished.set()
            watcher.join(timeout=0.2)


def configure(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="document_action", required=True)
    view = commands.add_parser("view", help="open an immutable task PDF in a local isolated window")
    view.add_argument("task_id")
    view.add_argument("artifact_id")
    view.add_argument("--first-page", type=int, default=1)
    view.add_argument("--last-page", type=int)
    view.add_argument("--timeout", type=float, default=300)


def run(args: argparse.Namespace, state_dir: Path, *, stores: RuntimeStoreProvider | None = None) -> int:
    cancel = Event()
    handlers = {}
    if current_thread() is main_thread():
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, lambda *_: cancel.set())
    try:
        result = open_view(state_dir, args.task_id, args.artifact_id, first=args.first_page, last=args.last_page,
                           timeout=args.timeout, cancel=cancel, stores=stores)
    except (ArtifactLimit, KeyError, OSError, ToolBlockedError, ToolExecutionError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
    print(json.dumps(result, ensure_ascii=False))
    return 130 if result["status"] == "cancelled" else 0
