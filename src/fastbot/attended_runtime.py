"""Ownership and process lifetime for FastBot's temporary interactive browsers."""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from filelock import FileLock, Timeout

from .document_view import _owned_directory
from .engine import private_state_directory

_LEASE_KIND = "fastbot-attended-browser/v2"
_LEASES_DIR = "attended-browser-leases"
_ID = re.compile(r"[0-9a-f]{32}")
BROWSER_STOP_GRACE = 3.0
_DRIVER_CLOSE_SECONDS = 2.0


def _registry_lock(state: Path, *, create: bool = False) -> FileLock:
    base = state / _LEASES_DIR
    if create:
        private_state_directory(state)
        base.mkdir(mode=0o700, exist_ok=True)
    if not _owned_directory(state, base):
        raise ValueError("Attended browser lease directory is not owned")
    path = base / "registry.lock"
    if path.is_symlink() or path.is_junction():
        raise ValueError("Attended browser registry lock is not owned")
    return FileLock(path)


@dataclass(frozen=True, slots=True)
class AttendedRuntime:
    state: Path
    identifier: str

    @property
    def directory(self) -> Path:
        return self.state / f"attended-browser-{self.identifier}"

    @property
    def metadata(self) -> Path:
        return self.state / _LEASES_DIR / self.identifier

    @property
    def marker(self) -> Path:
        return self.metadata / "lease.json"

    @property
    def stop_request(self) -> Path:
        return self.metadata / "stop"

    def _owned_metadata(self) -> bool:
        return (_owned_directory(self.state, self.metadata.parent)
                and _owned_directory(self.metadata.parent, self.metadata))

    def lease(self) -> dict:
        if not self._owned_metadata():
            raise ValueError("Attended browser metadata directory is not owned")
        info = self.marker.lstat()
        if not stat.S_ISREG(info.st_mode) or self.marker.is_symlink() or info.st_size > 512:
            raise ValueError("Attended browser lease is not valid")
        with self.marker.open("rb") as marker:
            lease = json.loads(marker.read(513))
        if (not isinstance(lease, dict) or set(lease) != {"kind", "id", "phase", "expires_at"}
                or lease["kind"] != _LEASE_KIND or lease["id"] != self.identifier
                or lease.get("phase") not in ("allocated", "launching", "closed")
                or type(lease.get("expires_at")) not in (int, float) or not math.isfinite(lease["expires_at"])):
            raise ValueError("Attended browser lease is not valid")
        return lease

    def write_lease(self, expires_at: float, phase: str) -> None:
        with NamedTemporaryFile(mode="w", encoding="ascii", dir=self.metadata, delete=False) as file:
            temporary = Path(file.name)
            try:
                json.dump({"kind": _LEASE_KIND, "id": self.identifier, "expires_at": expires_at, "phase": phase}, file)
                file.flush()
                os.fsync(file.fileno())
            except BaseException:
                file.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            temporary.replace(self.marker)
        finally:
            temporary.unlink(missing_ok=True)

    def _take_lock(self, name: str) -> FileLock:
        # The registry prevents FileLock from recreating a metadata directory removed after a stale scan.
        if not self._owned_metadata() or not self.marker.is_file() or self.marker.is_symlink():
            raise ValueError("Attended browser metadata is not available")
        path = self.metadata / f"{name}.lock"
        if path.is_symlink() or path.is_junction():
            raise ValueError("Attended browser lock is not owned")
        lock = FileLock(path, timeout=0)
        lock.acquire()
        return lock

    def _release_lock(self, name: str, lock: FileLock) -> None:
        with _registry_lock(self.state):
            lock.release()
            if name == "controller" and not os.path.lexists(self.directory):
                with suppress(OSError, Timeout, ValueError):
                    # All acquirers use the registry, so both released lock paths are safe to remove here.
                    if self.lease()["phase"] != "launching":
                        self._take_lock("process").release()
                        for path in self.metadata.iterdir():
                            if path != self.marker:
                                path.unlink()
                        self.marker.unlink()
                        self.metadata.rmdir()

    @contextmanager
    def guard(self, name: str):
        with _registry_lock(self.state):
            lock = self._take_lock(name)
        try:
            yield
        finally:
            self._release_lock(name, lock)

    def remove_closed(self, *, now: float | None = None) -> bool:
        """Called under the controller lock. Keep proof outside the deleted tree for retries."""
        with self.guard("process"):
            lease = self.lease()
            if lease["phase"] == "launching" or (now is not None and lease["expires_at"] > now):
                return False
            existed = _owned_directory(self.state, self.directory)
            if existed:
                shutil.rmtree(self.directory)
            elif os.path.lexists(self.directory):
                raise ValueError("Attended browser runtime is not an owned directory")
            return existed


@contextmanager
def attended_runtime(state: Path, expires_at: float):
    with _registry_lock(state, create=True):
        while True:
            runtime = AttendedRuntime(state, uuid4().hex)
            if not os.path.lexists(runtime.metadata) and not os.path.lexists(runtime.directory):
                break
        runtime.metadata.mkdir(mode=0o700)
        try:
            runtime.directory.mkdir(mode=0o700)
            runtime.write_lease(expires_at, "allocated")
        except BaseException:
            with suppress(OSError):
                runtime.directory.rmdir()  # Launch has not begun, and the directory must still be empty.
            with suppress(OSError):
                runtime.metadata.rmdir()
            raise
        lock = runtime._take_lock("controller")
    try:
        yield runtime
    finally:
        runtime._release_lock("controller", lock)


def collect_attended_runtime(state: Path, *, now: float) -> int:
    if not math.isfinite(now):
        raise ValueError("Attended browser collection requires a finite clock value")
    base = state / _LEASES_DIR
    if not _owned_directory(state, base):
        return 0
    removed = 0
    for metadata in base.iterdir():
        if not _ID.fullmatch(metadata.name):
            continue
        runtime = AttendedRuntime(state, metadata.name)
        try:
            with runtime.guard("controller"):
                removed += runtime.remove_closed(now=now)
        except (OSError, Timeout, ValueError):
            continue
    return removed


def browser_supervisor_command(runtime: AttendedRuntime, command: list[str], *, graceful: bool = False) -> list[str]:
    return [sys.executable, "-I", "-m", "fastbot.attended_runtime", str(runtime.state), runtime.identifier,
            *(["--graceful"] if graceful else []), *command]


def _linux_children() -> Callable[[], None]:
    libc = ctypes.CDLL(None, use_errno=True)
    # PR_SET_CHILD_SUBREAPER. Descendants orphaned by Chromium are adopted here even if they changed sessions.
    if libc.prctl(36, ctypes.c_ulong(1), ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_ulong()) != 0:
        raise OSError(ctypes.get_errno(), "Could not supervise the attended browser's descendants")

    def wait() -> None:
        while True:
            try:
                os.wait()
            except ChildProcessError:
                return

    return wait


def _windows_children() -> Callable[[], None]:
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    class Accounting(ctypes.Structure):
        _fields_ = [("times", ctypes.c_int64 * 4), ("page_faults", wintypes.DWORD), ("total", wintypes.DWORD),
                    ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]

    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    # Join before creating Chromium so every descendant inherits the job. No breakaway flags are set.
    if not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error

    def wait() -> None:
        try:
            accounting = Accounting()
            while True:
                # JobObjectBasicAccountingInformation. The supervisor itself is the remaining member.
                if not kernel.QueryInformationJobObject(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if accounting.active == 1:
                    return
                time.sleep(0.1)
        finally:
            kernel.CloseHandle(job)

    return wait


def _supervise(runtime: AttendedRuntime, command: list[str], *, graceful: bool = False) -> int:
    with runtime.guard("process"):
        lease = runtime.lease()
        if lease["phase"] != "launching" or not _owned_directory(runtime.state, runtime.directory):
            return 1
        if runtime.stop_request.exists():
            runtime.write_lease(lease["expires_at"], "closed")
            return 0
        wait_for_children = None
        with suppress(OSError):
            if sys.platform == "linux":
                wait_for_children = _linux_children()
            elif sys.platform == "win32":
                wait_for_children = _windows_children()
        try:
            browser = subprocess.Popen(command, stdin=subprocess.DEVNULL)
        except OSError:
            runtime.write_lease(lease["expires_at"], "closed")
            raise
        stop_deadline = stop_requested = None
        while browser.poll() is None:
            if stop_deadline is None and runtime.stop_request.exists():
                now = time.monotonic()
                if stop_requested is None:
                    stop_requested = now
                if not graceful or now >= stop_requested + _DRIVER_CLOSE_SECONDS:
                    with suppress(ProcessLookupError):
                        browser.terminate()
                    stop_deadline = now + BROWSER_STOP_GRACE
            elif stop_deadline is not None and time.monotonic() >= stop_deadline:
                with suppress(ProcessLookupError):
                    browser.kill()
                browser.wait()
                break
            time.sleep(0.1)
        if wait_for_children is not None:
            wait_for_children()
            runtime.write_lease(lease["expires_at"], "closed")
        return browser.returncode


if __name__ == "__main__":
    state, identifier, *browser_args = sys.argv[1:]
    graceful = bool(browser_args and browser_args[0] == "--graceful")
    if graceful:
        browser_args.pop(0)
    if not _ID.fullmatch(identifier) or not browser_args:
        raise SystemExit(1)
    raise SystemExit(_supervise(AttendedRuntime(Path(state), identifier), browser_args, graceful=graceful))
