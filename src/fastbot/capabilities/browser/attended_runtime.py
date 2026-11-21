"""Ownership and process lifetime for FastBot's temporary browsers."""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import signal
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

from fastbot.capabilities.documents.document_view import _owned_directory
from fastbot.workflows.engine import private_state_directory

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

    def controller_active(self) -> bool:
        with _registry_lock(self.state):
            try:
                lock = self._take_lock("controller")
            except Timeout:
                return True
            lock.release()
            return False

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


def browser_supervisor_command(runtime: AttendedRuntime, command: list[str], *, graceful: bool = False,
                               stop_with_controller: bool = False) -> list[str]:
    options = ["--graceful"] if graceful else []
    if stop_with_controller:
        options.append("--stop-with-controller")
    return [sys.executable, "-I", "-m", "fastbot.capabilities.browser.attended_runtime", str(runtime.state), runtime.identifier,
            *options, *command]


@contextmanager
def launch_browser_process(state_dir: Path, expires_at: float, on_cleanup_pending: Callable[[Path], None],
                           prepare: Callable[[AttendedRuntime], tuple[list[str], Path]], *, graceful: bool = False,
                           stop_with_controller: bool = False, stdout: int = subprocess.DEVNULL):
    with attended_runtime(state_dir, expires_at) as runtime:
        root = runtime.directory
        try:
            command, config = prepare(runtime)
            runtime.write_lease(expires_at, "launching")
            try:
                process = subprocess.Popen(
                    browser_supervisor_command(runtime, command, graceful=graceful,
                                               stop_with_controller=stop_with_controller),
                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.DEVNULL,
                    start_new_session=os.name == "posix",
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                )
            except OSError:
                runtime.write_lease(expires_at, "closed")
                raise
            try:
                yield process, config
            finally:
                with suppress(PermissionError):
                    config.unlink(missing_ok=True)
                if process.poll() is None:
                    with suppress(OSError, subprocess.TimeoutExpired):
                        runtime.stop_request.touch()
                        process.wait(timeout=BROWSER_STOP_GRACE + 1 + (_DRIVER_CLOSE_SECONDS if graceful else 0))
        finally:
            # Files may remain briefly locked after the process tree has stopped.
            for _ in range(15):
                with suppress(OSError, Timeout, ValueError):
                    runtime.remove_closed()
                if not os.path.lexists(root):
                    break
                time.sleep(0.2)
            else:
                on_cleanup_pending(root)


def _linux_children() -> tuple[Callable[[float | None], None], Callable[[subprocess.Popen], None]]:
    libc = ctypes.CDLL(None, use_errno=True)
    # PR_SET_CHILD_SUBREAPER. Descendants orphaned by Chromium are adopted here even if they changed sessions.
    if libc.prctl(36, ctypes.c_ulong(1), ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_ulong()) != 0:
        raise OSError(ctypes.get_errno(), "Could not supervise the attended browser's descendants")

    def wait(deadline: float | None = None) -> None:
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG if deadline is not None else 0)
            except ChildProcessError:
                return
            if pid == 0:
                if deadline is not None and time.monotonic() >= deadline:
                    return
                time.sleep(0.05)

    def kill_tree(browser: subprocess.Popen) -> None:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(browser.pid, signal.SIGKILL)

    return wait, kill_tree


def _windows_children() -> tuple[
    Callable[[float | None], None],
    Callable[[subprocess.Popen], None],
    Callable[[subprocess.Popen], None],
    Callable[[], None],
]:
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    class Accounting(ctypes.Structure):
        _fields_ = [("times", ctypes.c_int64 * 4), ("page_faults", wintypes.DWORD), ("total", wintypes.DWORD),
                    ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]

    class BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [("ReadOperationCount", ctypes.c_uint64), ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64), ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64), ("OtherTransferCount", ctypes.c_uint64)]

    class ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimit),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
    kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    # Join outer accounting job without KILL_ON_JOB_CLOSE so closing it cannot terminate this supervisor.
    if not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error

    child_job = kernel.CreateJobObjectW(None, None)
    if child_job:
        limits = ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        with suppress(OSError):
            kernel.SetInformationJobObject(child_job, 9, ctypes.byref(limits), ctypes.sizeof(limits))

    def attach_child(browser: subprocess.Popen) -> None:
        if child_job and hasattr(browser, "_handle"):
            with suppress(OSError):
                kernel.AssignProcessToJobObject(child_job, wintypes.HANDLE(int(browser._handle)))

    def wait(deadline: float | None = None) -> None:
        try:
            accounting = Accounting()
            while True:
                # JobObjectBasicAccountingInformation. The supervisor itself is the remaining member.
                if not kernel.QueryInformationJobObject(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if accounting.active <= 1:
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    return
                time.sleep(0.1)
        finally:
            kernel.CloseHandle(job)

    def kill_tree(browser: subprocess.Popen) -> None:
        if child_job:
            with suppress(OSError):
                kernel.TerminateJobObject(child_job, 1)
        with suppress(OSError):
            browser.kill()

    def close_child_job() -> None:
        if child_job:
            with suppress(OSError):
                kernel.CloseHandle(child_job)

    return wait, kill_tree, attach_child, close_child_job


def _supervise(runtime: AttendedRuntime, command: list[str], *, graceful: bool = False,
               stop_with_controller: bool = False) -> int:
    with runtime.guard("process"):
        lease = runtime.lease()
        if lease["phase"] != "launching" or not _owned_directory(runtime.state, runtime.directory):
            return 1
        expires = time.monotonic() + max(0, lease["expires_at"] - time.time())

        def should_stop() -> bool:
            return runtime.stop_request.exists() or (
                stop_with_controller and (time.monotonic() >= expires or not runtime.controller_active())
            )

        if should_stop():
            runtime.write_lease(lease["expires_at"], "closed")
            return 0
        wait_for_children = None
        kill_tree = None
        attach_child = None
        close_child_job = None
        with suppress(OSError):
            if sys.platform == "linux":
                wait_for_children, kill_tree = _linux_children()
            elif sys.platform == "win32":
                wait_for_children, kill_tree, attach_child, close_child_job = _windows_children()
        if stop_with_controller and wait_for_children is None:
            runtime.write_lease(lease["expires_at"], "closed")
            return 1
        try:
            browser = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, start_new_session=(os.name == "posix"),
            )
            if attach_child is not None:
                attach_child(browser)
        except OSError:
            if close_child_job is not None:
                close_child_job()
            runtime.write_lease(lease["expires_at"], "closed")
            raise
        try:
            stop_deadline = stop_requested = None
            forced_stop = False
            while browser.poll() is None:
                if stop_deadline is None and should_stop():
                    now = time.monotonic()
                    if stop_requested is None:
                        stop_requested = now
                        if stop_with_controller:
                            runtime.stop_request.touch(exist_ok=True)
                    if not graceful or now >= stop_requested + _DRIVER_CLOSE_SECONDS:
                        with suppress(ProcessLookupError):
                            browser.terminate()
                        stop_deadline = now + BROWSER_STOP_GRACE
                elif stop_deadline is not None and time.monotonic() >= stop_deadline:
                    forced_stop = True
                    if kill_tree is not None:
                        kill_tree(browser)
                    with suppress(ProcessLookupError):
                        browser.kill()
                    browser.wait(timeout=2)
                    break
                time.sleep(0.1)
            if wait_for_children is not None:
                drain_deadline = (time.monotonic() + 5.0) if (forced_stop or stop_deadline is not None) else None
                wait_for_children(drain_deadline)
            runtime.write_lease(lease["expires_at"], "closed")
            return browser.returncode
        finally:
            if close_child_job is not None:
                close_child_job()


if __name__ == "__main__":
    state, identifier, *browser_args = sys.argv[1:]
    options = set()
    while browser_args and browser_args[0] in {"--graceful", "--stop-with-controller"}:
        options.add(browser_args.pop(0))
    if not _ID.fullmatch(identifier) or not browser_args:
        raise SystemExit(1)
    runtime = AttendedRuntime(Path(state), identifier)
    stop_with_controller = "--stop-with-controller" in options
    try:
        code = _supervise(runtime, browser_args, graceful="--graceful" in options, stop_with_controller=stop_with_controller)
    finally:
        if stop_with_controller:
            with suppress(OSError, Timeout, ValueError), runtime.guard("controller"):
                runtime.remove_closed()
    raise SystemExit(code)
