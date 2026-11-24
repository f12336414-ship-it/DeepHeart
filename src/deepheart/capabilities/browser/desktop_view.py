"""A local nested X11 window for one authorized Playwright handoff."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from filelock import FileLock, Timeout

from deepheart.runtime.sandbox import (
    DisplayMounts,
    LinuxSandbox,
    PresenterMounts,
    SandboxLimits,
    ToolBlockedError,
    ToolExecutionError,
    verified_socket,
)

_DISPLAY = re.compile(r":([0-9]{1,5})(?:\.0)?")
_COOKIE = re.compile(rb"[0-9a-fA-F]{32}")
_WORKSPACE = re.compile(r"window-([1-9][0-9]*)-[a-z0-9_]{8}")


def _runtime_root(*, create: bool) -> Path | None:
    if not hasattr(os, "getuid") or not hasattr(os, "memfd_create"):
        return None
    uid = os.getuid()
    root = Path(f"/run/user/{uid}/deepheart-desktops")
    try:
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        status = root.lstat()
    except OSError:
        return None
    if root.is_symlink() or not root.is_dir() or status.st_uid != uid or status.st_mode & 0o077:
        return None
    return root


def collect_desktop_runtime(*, now: float | None = None) -> int:
    """Collect socket rendezvous directories left by stopped controllers."""
    root = _runtime_root(create=False)
    if root is None:
        return 0
    now = time.time() if now is None else now
    removed = 0
    for path in root.iterdir():
        if _WORKSPACE.fullmatch(path.name) is None or path.is_symlink() or not path.is_dir():
            continue
        try:
            deadline = path.stat().st_mtime + 930
            marker = path / "expires"
            if not marker.is_symlink() and marker.is_file() and marker.stat().st_size <= 32:
                deadline = float(marker.read_text("ascii"))
            if now < deadline:
                continue
            with FileLock(path / "owner.lock", timeout=0):
                shutil.rmtree(path)
                removed += 1
        except (OSError, Timeout, ValueError):
            continue
    return removed


@contextmanager
def _anonymous_authority(number: int, cookie: bytes):
    import fcntl

    descriptor = os.memfd_create("deepheart-x11-authority", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        fields = (b"deepheart", str(number).encode("ascii"), b"MIT-MAGIC-COOKIE-1", bytes.fromhex(cookie.decode("ascii")))
        # Xauthority's FamilyLocal record matches the sandbox's UTS hostname.
        record = struct.pack("!H", 256) + b"".join(struct.pack("!H", len(value)) + value for value in fields)
        os.write(descriptor, record)
        fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE)
        yield descriptor
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class TaskDisplay:
    number: int
    socket: Path
    authority: int
    closed: Event
    root: Path

    @property
    def mounts(self) -> DisplayMounts:
        return DisplayMounts(self.number, self.socket, self.authority, scratch_root=self.root)


@dataclass(frozen=True)
class DesktopDisplay:
    bwrap: Path
    executable: Path
    xkbcomp: Path
    xauth: Path
    parent_number: int
    parent_socket: Path
    parent_authority: Path | None
    libraries: Path | None

    @classmethod
    def from_environment(cls, sandbox: LinuxSandbox) -> DesktopDisplay:
        match = _DISPLAY.fullmatch(os.getenv("DISPLAY", ""))
        if match is None:
            raise ToolBlockedError("desktop handoff requires a local X11/XWayland DISPLAY")
        number = int(match[1])
        parent = Path(os.getenv("DEEPHEART_PARENT_X11_SOCKET", f"/tmp/.X11-unix/X{number}"))
        if not parent.is_absolute():
            raise ToolBlockedError("desktop handoff requires the parent X11 Unix socket")
        verified_socket(parent, "the parent X11 Unix socket")
        executable = sandbox._executable(Path(os.getenv("DEEPHEART_XEPHYR_BIN", "/usr/bin/Xephyr")))
        xkbcomp = sandbox._executable(Path(os.getenv("DEEPHEART_XKBCOMP_BIN", "/usr/bin/xkbcomp")))
        xauth = sandbox._executable(Path(os.getenv("DEEPHEART_XAUTH_BIN", "/usr/bin/xauth")))
        if not Path("/usr/share/X11/xkb").is_dir():
            raise ToolBlockedError("desktop handoff requires the installed XKB keymaps (xkb-data)")
        configured_auth = os.getenv("XAUTHORITY")
        authority = Path(configured_auth).expanduser() if configured_auth else Path.home() / ".Xauthority"
        if configured_auth and (not authority.is_absolute() or not authority.is_file()):
            raise ToolBlockedError("XAUTHORITY must identify the parent display's authorization file")
        libraries = os.getenv("DEEPHEART_XEPHYR_LIBRARY_DIR")
        if libraries and (not Path(libraries).is_absolute() or not Path(libraries).is_dir()):
            raise ToolBlockedError("DEEPHEART_XEPHYR_LIBRARY_DIR must identify an absolute trusted library directory")
        return cls(sandbox.bwrap, executable, xkbcomp, xauth, number, parent.resolve(),
                   authority if authority.is_file() else None, Path(libraries).resolve() if libraries else None)

    def _parent_cookie(self) -> bytes | None:
        if self.parent_authority is None:
            return None
        try:
            entries = subprocess.run(
                [str(self.xauth), "-q", "-f", str(self.parent_authority), "list", f":{self.parent_number}"],
                stdin=subprocess.DEVNULL, capture_output=True,
                cwd="/", env={"LANG": "C", "PATH": "/usr/bin:/bin"}, check=True, timeout=3,
            ).stdout.splitlines()
        except (OSError, subprocess.SubprocessError) as exc:
            raise ToolBlockedError("could not prepare the local X11 authorization") from exc
        for entry in entries:
            parts = entry.split()
            if len(parts) == 3 and parts[1] == b"MIT-MAGIC-COOKIE-1" and _COOKIE.fullmatch(parts[2]):
                return parts[2]
        return None

    @contextmanager
    def open(self, task_id: str, deadline: float):
        runtime = _runtime_root(create=True)
        if runtime is None:
            raise ToolBlockedError("desktop handoff requires the controller's private systemd runtime directory")
        collect_desktop_runtime()
        with (TemporaryDirectory(prefix=f"window-{os.getpid()}-", dir=runtime) as directory,
              ExitStack() as authorization):
            root = Path(directory)
            authorization.enter_context(FileLock(root / "owner.lock"))
            (root / "expires").write_text(str(deadline + 20), encoding="ascii")
            sockets = root / "sockets"
            sockets.mkdir(mode=0o700)
            work = root / "empty"
            work.mkdir(mode=0o700)
            child_number = 2 if self.parent_number == 1 else 1
            child_socket = sockets / f"X{child_number}"
            child_auth = authorization.enter_context(
                _anonymous_authority(child_number, secrets.token_hex(16).encode("ascii")),
            )
            parent_auth = None
            parent_cookie = self._parent_cookie()
            if parent_cookie is not None:
                parent_auth = authorization.enter_context(_anonymous_authority(self.parent_number, parent_cookie))
            mounts = PresenterMounts(
                self.executable, self.xkbcomp, sockets, self.parent_socket, self.parent_number,
                child_auth, parent_auth, self.libraries,
            )
            stopping = Event()
            closed = Event()
            supervisor = LinuxSandbox(bwrap=self.bwrap, limits=SandboxLimits(memory_bytes=384 * 1024**2, tasks=32))
            supervisor.cancel_event = stopping
            command = [
                "/opt/deepheart/xephyr", f":{child_number}", "-screen", "1120x780", "-title", f"DeepHeart {task_id[:8]}",
                "-auth", "/run/deepheart-child.auth", "-nolisten", "tcp", "-no-host-grab", "-noreset",
                "-extension", "XTEST", "-extension", "MIT-SHM", "-extension", "GLX",
            ]

            def present():
                try:
                    return supervisor.run(command, work, presenter=mounts, timeout=max(10, deadline - time.time() + 8))
                finally:
                    closed.set()

            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="deepheart-display") as executor:
                process = executor.submit(present)
                try:
                    wait_until = min(time.monotonic() + 10, time.monotonic() + max(0, deadline - time.time()))
                    while not closed.is_set() and time.monotonic() < wait_until:
                        try:
                            verified_socket(child_socket, "the local Xephyr window socket")
                        except ToolBlockedError:
                            pass
                        else:
                            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                                try:
                                    client.settimeout(0.2)
                                    client.connect(str(child_socket))
                                except OSError:
                                    pass
                                else:
                                    break
                        closed.wait(0.05)
                    else:
                        if process.done():
                            result = process.result()
                            raise ToolBlockedError(f"the local Xephyr window failed to open (exit {result.returncode})")
                        raise ToolBlockedError("the local Xephyr window did not open before its deadline")
                    yield TaskDisplay(child_number, child_socket, child_auth, closed, root)
                finally:
                    stopping.set()
                    try:
                        process.result(timeout=8)
                    except (ToolExecutionError, ToolBlockedError):
                        pass
