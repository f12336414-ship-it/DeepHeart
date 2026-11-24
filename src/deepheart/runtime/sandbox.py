"""Linux namespaces and cgroup limits for each external process."""

from __future__ import annotations

import hashlib
import math
import os
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import Literal


class ToolBlockedError(RuntimeError):
    """A prerequisite failed before the external action started."""


class ToolExecutionError(RuntimeError):
    """Execution may have happened, or did not produce a trustworthy result."""


@dataclass(frozen=True)
class SandboxLimits:
    memory_bytes: int = 1024**3
    cpu_percent: int = 100
    tasks: int = 128
    output_bytes: int = 2 * 1024**2

    def __post_init__(self) -> None:
        if min(self.memory_bytes, self.cpu_percent, self.tasks, self.output_bytes) < 1:
            raise ValueError("sandbox resource limits must be positive")


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    output: str


@dataclass(frozen=True)
class BrowserMounts:
    driver: Path
    chromium: Path
    gateway: Path
    live: Path | None = None


@dataclass(frozen=True)
class DisplayMounts:
    number: int
    socket: Path
    authority: int
    tk_runtime: Path | None = None
    tk_libraries: Path | None = None
    scratch_root: Path | None = None


def verified_socket(path: Path, label: str) -> Path:
    """Verify via lstat that path and its parent are non-symlink and path is a Unix socket."""
    junction = getattr(path, "is_junction", None)
    parent_junction = getattr(path.parent, "is_junction", None)
    try:
        parent_meta = os.lstat(path.parent)
        meta = os.lstat(path)
    except OSError as exc:
        raise ToolBlockedError(f"{label} is unavailable: {exc}") from exc
    if (
        stat.S_ISLNK(parent_meta.st_mode)
        or (parent_junction is not None and parent_junction())
        or stat.S_ISLNK(meta.st_mode)
        or (junction is not None and junction())
        or not stat.S_ISSOCK(meta.st_mode)
    ):
        raise ToolBlockedError(f"{label} must be a non-symlink Unix domain socket")
    return path


@dataclass(frozen=True)
class PresenterMounts:
    executable: Path
    xkbcomp: Path
    sockets: Path
    parent_socket: Path
    parent_number: int
    child_authority: int
    parent_authority: int | None = None
    libraries: Path | None = None


@dataclass(frozen=True)
class PopplerMounts:
    extractor: Path
    libraries: Path | None = None
    program: Literal["pdftotext", "pdftoppm"] = "pdftotext"


@dataclass(frozen=True)
class AssistantMounts:
    package: Path
    dependencies: tuple[Path, ...]
    tools: Path
    checkpoint: Path


# systemd can accept a resource property without an effective kernel controller.
# Check the actual scope before any agent or project executable can start.
_VERIFY_SCOPE = """
import ctypes
import errno
import os
import socket
import sys
from pathlib import Path

def local_socket_filter():
    # Linux network namespaces isolate Internet and abstract Unix sockets.
    # Reject other address families (such as host VM sockets) at creation.
    class Compare(ctypes.Structure):
        _fields_ = [('argument', ctypes.c_uint), ('operator', ctypes.c_int),
                    ('first', ctypes.c_uint64), ('second', ctypes.c_uint64)]
    library = ctypes.CDLL('libseccomp.so.2')
    library.seccomp_init.argtypes = [ctypes.c_uint32]
    library.seccomp_init.restype = ctypes.c_void_p
    library.seccomp_release.argtypes = [ctypes.c_void_p]
    library.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    library.seccomp_rule_add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
                                              ctypes.c_uint, ctypes.POINTER(Compare)]
    library.seccomp_export_bpf.argtypes = [ctypes.c_void_p, ctypes.c_int]
    allow, deny = 0x7fff0000, 0x00050000
    equal, greater_than = 4, 6
    context = library.seccomp_init(allow)
    if not context:
        raise ValueError('seccomp initialization failed')
    try:
        def add(name, error, comparison=None):
            number = library.seccomp_syscall_resolve_name(name)
            count = int(comparison is not None)
            argument = ctypes.byref(comparison) if count else None
            if number < 0 or library.seccomp_rule_add_array(context, deny | error, number, count, argument):
                raise ValueError('seccomp rule could not be applied')
        for name in (b'socket', b'socketpair'):
            for domain in range(socket.AF_INET + 1, socket.AF_INET6):
                add(name, errno.EAFNOSUPPORT, Compare(0, equal, domain, 0))
            add(name, errno.EAFNOSUPPORT, Compare(0, greater_than, socket.AF_INET6, 0))
        # io_uring can create sockets without issuing the socket syscall; disable kernel keyring syscalls too.
        for blocked in (b'io_uring_setup', b'add_key', b'request_key', b'keyctl'):
            add(blocked, errno.EPERM)
        descriptor = os.memfd_create('deepheart-seccomp')
        if library.seccomp_export_bpf(context, descriptor):
            raise ValueError('seccomp program export failed')
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.set_inheritable(descriptor, True)
        return descriptor
    finally:
        library.seccomp_release(context)

unit, memory, percent, tasks, *command = sys.argv[1:]
try:
    cgroup = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
                  if line.startswith('0::/'))
    directory = Path('/sys/fs/cgroup' + cgroup)
    if directory.name != unit:
        raise ValueError('process was not placed in the requested scope')
    if int((directory / 'memory.max').read_text()) > int(memory):
        raise ValueError('memory limit is broader than configured')
    if int((directory / 'memory.swap.max').read_text()) != 0:
        raise ValueError('swap is not disabled for this scope')
    if int((directory / 'pids.max').read_text()) > int(tasks):
        raise ValueError('process limit is broader than configured')
    quota, period = map(int, (directory / 'cpu.max').read_text().split())
    if quota * 100 > period * int(percent):
        raise ValueError('CPU limit is broader than configured')
except (OSError, StopIteration, ValueError) as exc:
    sys.exit(f'cgroup v2 limits unavailable: {exc}')
try:
    command[1:1] = ['--seccomp', str(local_socket_filter())]
except (OSError, ValueError) as exc:
    sys.exit(f'seccomp socket policy unavailable: {exc}')
os.execv(command[0], command)
"""

_START_COMMAND = """
import os
import shutil
import sys

marker, *command = sys.argv[1:]
executable = shutil.which(command[0])
if executable is None:
    sys.exit(f'command is unavailable inside the sandbox: {command[0]}')
os.write(1, (marker + '\\n').encode())
os.execv(executable, command)
"""


class LinuxSandbox:
    def __init__(
        self,
        *,
        bwrap: Path = Path("/usr/bin/bwrap"),
        socat: Path = Path("/usr/bin/socat"),
        limits: SandboxLimits = SandboxLimits(),
    ) -> None:
        self.bwrap = bwrap
        self.socat = socat
        self.limits = limits
        self.cancel_event: Event | None = None
        self._checked = False

    def preflight(self, *, model_capability: bool = False) -> None:
        if sys.platform != "linux":
            raise ToolBlockedError("external work requires native Linux with bubblewrap and cgroup v2")
        if os.getuid() == 0:
            raise ToolBlockedError("external work requires an unprivileged Linux controller account")
        for executable in (self.bwrap, Path("/usr/bin/systemd-run"), Path("/usr/bin/systemctl"),
                           Path("/usr/bin/python3")):
            self._executable(executable)
        if model_capability:
            self._executable(self.socat)
        if self._checked:
            return
        if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
            raise ToolBlockedError("cgroup v2 is unavailable")
        with tempfile.TemporaryDirectory(prefix="deepheart-probe-") as directory:
            try:
                result = self._launch(Path(directory), ["/usr/bin/true"], timeout=10)
            except ToolExecutionError as exc:
                raise ToolBlockedError(f"sandbox preflight failed: {exc}") from exc
        if result.returncode:
            raise ToolBlockedError(f"sandbox preflight failed: {result.output.strip()[:1000]}")
        self._checked = True

    @staticmethod
    def _executable(path: Path) -> Path:
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
            raise ToolBlockedError(f"required Linux executable is unavailable: {path}")
        return path.resolve()

    @staticmethod
    def _directory(path: Path) -> Path:
        if path.is_symlink() or not path.is_dir():
            raise ToolBlockedError(f"sandbox mount must be a real directory: {path}")
        return path.resolve()

    @staticmethod
    def _assistant_unit(checkpoint: Path) -> str:
        identifier = checkpoint.name
        if len(identifier) != 64 or any(char not in "0123456789abcdef" for char in identifier):
            raise ToolBlockedError("invalid isolated assistant checkpoint identity")
        bound = hashlib.sha256(os.fsencode(checkpoint.resolve())).hexdigest()
        # A recovered checkpoint must fence the same systemd scope that created it.
        return f"fastbot-assistant-{bound}.scope"

    @staticmethod
    def _systemd_environment() -> dict[str, str]:
        bus = f"/run/user/{os.getuid()}"
        return {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": bus,
                "DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}/bus"}

    def fence_assistant(self, checkpoint: Path, *, legacy: bool = False) -> None:
        """Stop the previous owner of the private checkpoint before resuming it."""
        unit = self._assistant_unit(checkpoint)
        command = ["/usr/bin/systemctl", "--user"]
        options = dict(env=self._systemd_environment(), cwd="/", stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=5, check=False)
        def active_state(scope: str) -> str:
            return subprocess.run([*command, "show", "--property=ActiveState", "--value", scope],
                                  **options).stdout.strip()

        try:
            if legacy:
                previous_unit = f"fastbot-assistant-{checkpoint.name}.scope"
                deadline = time.monotonic() + 3
                while active_state(previous_unit) not in {"inactive", "failed"}:
                    if time.monotonic() >= deadline:
                        raise ToolBlockedError("legacy assistant scope is still active; resume after it exits")
                    time.sleep(0.1)
            subprocess.run([*command, "stop", unit], **options)
            status = active_state(unit)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ToolBlockedError("cannot fence the previous isolated assistant scope") from exc
        if status not in {"inactive", "failed"}:
            raise ToolBlockedError("previous isolated assistant scope did not stop")

    def run(
        self,
        command: Sequence[str],
        workspace: Path,
        *,
        inputs: Path | None = None,
        writable: bool = False,
        session: Path | None = None,
        agent: Path | None = None,
        agent_name: Literal["codex", "claude", "agy"] = "codex",
        capability: Path | None = None,
        output_schema: Path | None = None,
        rules: Path | None = None,
        memory: Path | None = None,
        memory_config: Path | None = None,
        browser: BrowserMounts | None = None,
        presenter: PresenterMounts | None = None,
        display: DisplayMounts | None = None,
        poppler: PopplerMounts | None = None,
        assistant: AssistantMounts | None = None,
        python_packages: tuple[Path, ...] = (),
        prompt: str = "",
        timeout: float = 300,
    ) -> ProcessResult:
        self.preflight(model_capability=capability is not None and assistant is None)
        if agent_name not in {"codex", "claude", "agy"}:
            raise ToolBlockedError("unknown external agent")
        if rules and (not session or rules.is_symlink() or not rules.is_file()):
            raise ToolBlockedError("verified rules must be a regular file and require a private agent session")
        return self._launch(
            self._directory(workspace), command,
            inputs=self._directory(inputs) if inputs else None, writable=writable,
            session=self._directory(session) if session else None,
            agent=self._executable(agent) if agent else None, agent_name=agent_name, capability=capability,
            output_schema=output_schema, rules=rules, memory=memory, memory_config=memory_config,
            browser=browser, presenter=presenter, display=display, poppler=poppler, assistant=assistant,
            python_packages=python_packages,
            prompt=prompt, timeout=timeout,
        )

    def _namespace(
        self, workspace: Path, command: Sequence[str], inputs: Path | None, writable: bool,
        session: Path | None, agent: Path | None, agent_name: str, capability: Path | None,
        output_schema: Path | None, rules: Path | None, memory: Path | None, memory_config: Path | None,
        browser: BrowserMounts | None, presenter: PresenterMounts | None, display: DisplayMounts | None,
        poppler: PopplerMounts | None,
        assistant: AssistantMounts | None,
        python_packages: tuple[Path, ...], empty: Path,
    ) -> list[str]:
        options = [
            str(self.bwrap), "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-net",
            "--unshare-uts", "--unshare-cgroup", "--disable-userns", "--cap-drop", "ALL",
            "--die-with-parent", "--new-session", "--clearenv", "--hostname", "deepheart",
            "--ro-bind", "/usr/lib", "/usr/lib",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/home",
            "--dir", "/etc", "--dir", "/run", "--dir", "/opt/deepheart",
            "--ro-bind", str(empty / "passwd"), "/etc/passwd", "--ro-bind", str(empty / "group"), "/etc/group",
            "--setenv", "HOME", "/home", "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "TMPDIR", "/tmp",
            "--setenv", "GIT_CONFIG_NOSYSTEM", "1", "--setenv", "GIT_TERMINAL_PROMPT", "0",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        ]
        if presenter is None:
            options.extend(("--ro-bind", "/usr/bin", "/usr/bin"))
        else:
            for source, name in ((Path("/usr/bin/python3"), "python3"), (Path("/bin/sh"), "sh"),
                                 (presenter.xkbcomp, "xkbcomp")):
                options.extend(("--ro-bind", str(self._executable(source)), f"/usr/bin/{name}"))
        for system_path in map(Path, ("/bin", "/lib", "/lib64", "/usr/lib64", "/etc/ld.so.cache")):
            if system_path.is_symlink():
                options.extend(("--symlink", os.readlink(system_path), str(system_path)))
            elif system_path.exists():
                options.extend(("--ro-bind", str(system_path), str(system_path)))
        options.extend(("--bind" if writable else "--ro-bind", str(workspace), "/workspace"))
        git_metadata = workspace / ".git"
        if git_metadata.is_symlink():
            raise ToolBlockedError("workspace Git metadata must not be a symbolic link")
        if git_metadata.is_file():
            options.extend(("--ro-bind", str(empty / "file"), "/workspace/.git"))
        elif git_metadata.is_dir():
            options.extend(("--ro-bind", str(empty / "dir"), "/workspace/.git"))
        options.extend(("--ro-bind", str(inputs or (empty / "dir")), "/inputs"))
        if session:
            options.extend(("--bind", str(session), "/session"))
            if agent_name == "codex":
                options.extend(("--setenv", "CODEX_HOME", "/session"))
            elif agent_name == "claude":
                options.extend(("--setenv", "CLAUDE_CONFIG_DIR", "/session"))
            else:
                options.extend(("--setenv", "HOME", "/session"))
            if rules and agent_name == "codex":
                rules_target = session / "AGENTS.md"
                if rules_target.is_symlink() or (rules_target.exists() and not rules_target.is_file()):
                    raise ToolBlockedError("invalid rule target in the private agent session")
                options.extend(("--ro-bind", str(rules.resolve()), "/session/AGENTS.md"))
            elif rules:
                options.extend(("--ro-bind", str(rules.resolve()), "/run/deepheart-rules.md"))
        if agent:
            options.extend(("--ro-bind", str(agent), f"/opt/deepheart/{agent_name}"))
        if capability:
            capability = verified_socket(capability, "the model capability socket")
            options.extend(("--ro-bind", str(capability), "/run/deepheart-model.sock"))
            if assistant is None:
                options.extend(("--ro-bind", str(self.socat.resolve()), "/opt/deepheart/socat"))
        if assistant:
            package = self._directory(assistant.package)
            tools_socket = verified_socket(assistant.tools, "the assistant tools socket")
            options.extend(("--ro-bind", str(package), "/opt/deepheart/runtime/deepheart",
                            "--ro-bind", str(tools_socket), "/run/deepheart-tools.sock",
                            "--bind", str(self._directory(assistant.checkpoint)), "/checkpoint"))
        for index, dependency in enumerate(assistant.dependencies if assistant else python_packages):
            options.extend(("--ro-bind", str(self._directory(dependency)), f"/opt/deepheart/deps/{index}"))
        if output_schema:
            options.extend(("--ro-bind", str(output_schema), "/run/deepheart-output-schema.json"))
        if memory:
            memory = verified_socket(memory, "the memory socket")
            options.extend(("--ro-bind", str(memory), "/run/deepheart-memory.sock"))
        if memory_config:
            assert session is not None
            relative = Path(".gemini/config/mcp_config.json")
            if any((session / part).is_symlink() for part in (*relative.parents, relative)):
                raise ToolBlockedError("agent session memory configuration must not be a symbolic link")
            options.extend(("--ro-bind", str(memory_config), (Path("/session") / relative).as_posix()))
        if browser:
            driver = self._directory(browser.driver)
            chrome = self._executable(browser.chromium)
            gateway = verified_socket(browser.gateway, "the browser gateway socket")
            options.extend(("--dir", "/opt/deepheart/playwright", "--dir", "/opt/deepheart/chromium",
                            "--ro-bind", str(gateway), "/run/deepheart-web.sock",
                            "--ro-bind", str(chrome), f"/opt/deepheart/chromium/{chrome.name}",
                            "--tmpfs", "/browser-state"))
            if display is not None and session is None:
                options.extend(("--tmpfs", "/session"))
            if browser.live:
                live = verified_socket(browser.live, "the live browser socket")
                options.extend(("--ro-bind", str(live), "/run/deepheart-live.sock"))
            for filename in ("package.json", "browsers.json", "index.js", "lib"):
                path = driver / filename
                if path.is_symlink() or not path.exists():
                    raise ToolBlockedError("the Playwright package is missing a required runtime file")
                options.extend(("--ro-bind", str(path), f"/opt/deepheart/playwright/{filename}"))
            support = {"chrome_crashpad_handler", "icudtl.dat", "v8_context_snapshot.bin", "snapshot_blob.bin"}
            for path in chrome.parent.iterdir():
                if (path.name in support or path.suffix in {".so", ".pak"}) and path.is_file() and not path.is_symlink():
                    options.extend(("--ro-bind", str(path), f"/opt/deepheart/chromium/{path.name}"))
            locales = chrome.parent / "locales"
            if locales.is_dir() and not locales.is_symlink():
                options.extend(("--ro-bind", str(locales), "/opt/deepheart/chromium/locales"))
            for path in ("/usr/share/fonts", "/etc/fonts"):
                if Path(path).is_dir():
                    options.extend(("--ro-bind", path, path))
        if display:
            verified_socket(display.socket, "the task display socket")
            options.extend(("--dir", "/tmp/.X11-unix",
                            "--ro-bind", str(display.socket), f"/tmp/.X11-unix/X{display.number}",
                            "--perms", "0600", "--ro-bind-data", str(display.authority), "/run/deepheart-display.auth",
                            "--setenv", "DISPLAY", f":{display.number}",
                            "--setenv", "XAUTHORITY", "/run/deepheart-display.auth"))
            if display.tk_runtime is not None:
                runtime = self._directory(display.tk_runtime)
                scripts = self._directory(runtime / "share/tcltk")
                options.extend(("--ro-bind", str(scripts), "/opt/deepheart/tk/scripts",
                                "--setenv", "TCL_LIBRARY", "/opt/deepheart/tk/scripts/tcl8.6",
                                "--setenv", "TK_LIBRARY", "/opt/deepheart/tk/scripts/tk8.6"))
                library_paths = []
                if runtime != Path("/usr"):
                    libraries = self._directory(runtime / "lib")
                    runtime_python = Path("/usr/bin/python3").resolve().name
                    options.extend(("--ro-bind", str(libraries), "/opt/deepheart/tk/lib",
                                    "--setenv", "DEEPHEART_TK_PYTHON", f"/opt/deepheart/tk/lib/{runtime_python}"))
                    library_paths.extend(("/opt/deepheart/tk/lib", f"/opt/deepheart/tk/lib/{os.uname().machine}-linux-gnu"))
                if display.tk_libraries is not None:
                    libraries = self._directory(display.tk_libraries)
                    options.extend(("--ro-bind", str(libraries), "/opt/deepheart/tk/extra-libs"))
                    library_paths.append("/opt/deepheart/tk/extra-libs")
                if library_paths:
                    options.extend(("--setenv", "LD_LIBRARY_PATH", ":".join(library_paths)))
                for path in ("/usr/share/fonts", "/usr/share/X11/fonts", "/etc/fonts"):
                    if Path(path).is_dir():
                        options.extend(("--ro-bind", path, path))
        if presenter:
            verified_socket(presenter.parent_socket, "the presenter parent X11 socket")
            options.extend(("--bind", str(self._directory(presenter.sockets)), "/tmp/.X11-unix",
                            "--ro-bind", str(presenter.parent_socket), f"/tmp/.X11-unix/X{presenter.parent_number}",
                            "--ro-bind", str(self._executable(presenter.executable)), "/opt/deepheart/xephyr",
                            "--perms", "0600", "--ro-bind-data", str(presenter.child_authority), "/run/deepheart-child.auth",
                            "--ro-bind", "/usr/share/X11/xkb", "/usr/share/X11/xkb",
                            "--setenv", "DISPLAY", f":{presenter.parent_number}"))
            if presenter.parent_authority is not None:
                options.extend(("--perms", "0600", "--ro-bind-data", str(presenter.parent_authority),
                                "/run/deepheart-parent.auth",
                                "--setenv", "XAUTHORITY", "/run/deepheart-parent.auth"))
            if presenter.libraries is not None:
                options.extend(("--ro-bind", str(self._directory(presenter.libraries)), "/opt/deepheart/x11-libs",
                                "--setenv", "LD_LIBRARY_PATH", "/opt/deepheart/x11-libs"))
            for path in ("/usr/share/fonts", "/usr/share/X11/fonts", "/etc/fonts"):
                if Path(path).is_dir():
                    options.extend(("--ro-bind", path, path))
        if poppler:
            if poppler.program not in {"pdftotext", "pdftoppm"}:
                raise ToolBlockedError("unsupported Poppler capability")
            extractor = self._executable(poppler.extractor)
            options.extend(("--ro-bind", str(extractor), f"/opt/deepheart/{poppler.program}"))
            for directory in ("/etc/fonts", "/usr/share/fonts", "/usr/share/poppler"):
                if Path(directory).is_dir():
                    options.extend(("--ro-bind", directory, directory))
            if poppler.libraries:
                libraries = self._directory(poppler.libraries)
                options.extend(("--dir", "/opt/deepheart/poppler-libs", "--setenv", "LD_LIBRARY_PATH", "/opt/deepheart/poppler-libs"))
                for path in libraries.iterdir():
                    if (path.suffix == ".so" or ".so." in path.name) and path.resolve().parent == libraries and path.is_file():
                        options.extend(("--ro-bind", str(path.resolve()), f"/opt/deepheart/poppler-libs/{path.name}"))
        options.extend(("--remount-ro", "/", "--chdir", "/workspace", "--", *command))
        return options

    def _launch(
        self,
        workspace: Path,
        command: Sequence[str],
        *,
        inputs: Path | None = None,
        writable: bool = False,
        session: Path | None = None,
        agent: Path | None = None,
        agent_name: Literal["codex", "claude", "agy"] = "codex",
        capability: Path | None = None,
        output_schema: Path | None = None,
        rules: Path | None = None,
        memory: Path | None = None,
        memory_config: Path | None = None,
        browser: BrowserMounts | None = None,
        presenter: PresenterMounts | None = None,
        display: DisplayMounts | None = None,
        poppler: PopplerMounts | None = None,
        assistant: AssistantMounts | None = None,
        python_packages: tuple[Path, ...] = (),
        prompt: str = "",
        timeout: float,
    ) -> ProcessResult:
        if not command or not math.isfinite(timeout) or timeout <= 0:
            raise ToolBlockedError("sandbox requires a command and a positive timeout")
        if self.cancel_event and self.cancel_event.is_set():
            raise ToolBlockedError("sandbox command canceled before launch")
        launch_id = uuid.uuid4().hex
        unit = self._assistant_unit(assistant.checkpoint) if assistant else f"deepheart-{launch_id}.scope"
        marker = f"deepheart-started-{launch_id}"
        environment = self._systemd_environment()
        limits = self.limits
        memory_limit, quota, tasks = map(str, (limits.memory_bytes, limits.cpu_percent, limits.tasks))
        scratch = presenter.sockets.parent if presenter else display.scratch_root if display else None
        with (tempfile.TemporaryDirectory(prefix="deepheart-mount-", dir=scratch) as directory,
              tempfile.TemporaryFile() as stdin, ExitStack() as capabilities):
            pass_fds: list[int] = []

            def duplicate_authority(fd: int) -> int:
                # Reopen locally for an independent offset each time bwrap copies the sealed data.
                reader = capabilities.enter_context(open(f"/proc/self/fd/{fd}", "rb"))
                pass_fds.append(reader.fileno())
                return reader.fileno()

            if display is not None:
                display = replace(display, authority=duplicate_authority(display.authority))
            if presenter is not None:
                presenter = replace(
                    presenter, child_authority=duplicate_authority(presenter.child_authority),
                    parent_authority=(duplicate_authority(presenter.parent_authority)
                                      if presenter.parent_authority is not None else None),
                )
            empty = Path(directory)
            (empty / "dir").mkdir()
            (empty / "file").touch()
            (empty / "passwd").write_text(f"deepheart:x:{os.getuid()}:{os.getgid()}:DeepHeart:/home:/bin/sh\n")
            (empty / "group").write_text(f"deepheart:x:{os.getgid()}:\n")
            guarded = ["/usr/bin/python3", "-I", "-c", _START_COMMAND, marker, *command]
            namespace = self._namespace(
                workspace, guarded, inputs, writable, session, agent, agent_name, capability, output_schema, rules,
                memory, memory_config, browser, presenter, display, poppler, assistant, python_packages, empty,
            )
            # The scope must expire even if the controller is killed before it
            # can run its own timeout cleanup. Normal cancellation is immediate.
            runtime_ceiling = math.ceil(timeout) + 2
            argv = [
                "/usr/bin/systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
                f"--property=MemoryMax={memory_limit}", "--property=MemorySwapMax=0", f"--property=CPUQuota={quota}%",
                f"--property=TasksMax={tasks}", f"--property=RuntimeMaxSec={runtime_ceiling}s",
                "--property=TimeoutStopSec=1s", "--property=KillMode=control-group", "--property=SendSIGKILL=yes",
                "/usr/bin/python3", "-I", "-c", _VERIFY_SCOPE,
                unit, memory_limit, quota, tasks, *namespace,
            ]
            stdin.write(prompt.encode("utf-8"))
            stdin.seek(0)
            try:
                process = subprocess.Popen(
                    argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    cwd="/", env=environment, start_new_session=True, pass_fds=tuple(pass_fds),
                )
            except OSError as exc:
                raise ToolBlockedError(f"could not start sandbox supervisor: {exc}") from exc
            try:
                result = self._collect(process, timeout)
                before, started, after = result.output.partition(marker + "\n")
                if not started:
                    raise ToolBlockedError(f"sandbox command did not start: {before.strip()[:1000]}")
                return ProcessResult(result.returncode, before + after)
            except BaseException:
                self._stop(process, unit, environment)
                raise
            finally:
                if process.stdout:
                    process.stdout.close()

    def _collect(self, process: subprocess.Popen[bytes], timeout: float) -> ProcessResult:
        assert process.stdout is not None
        deadline = time.monotonic() + timeout
        output = bytearray()
        with selectors.DefaultSelector() as events:
            events.register(process.stdout, selectors.EVENT_READ)
            while True:
                wait_time = self._wait_time(deadline)
                if not events.select(wait_time):
                    continue
                data = os.read(process.stdout.fileno(), 64 * 1024)
                if not data:
                    break
                output.extend(data)
                if len(output) > self.limits.output_bytes:
                    raise ToolExecutionError("sandbox output exceeded its configured limit")
            while process.poll() is None:
                try:
                    process.wait(timeout=self._wait_time(deadline))
                except subprocess.TimeoutExpired:
                    continue
        status = process.returncode
        return ProcessResult(status, output.decode("utf-8", errors="replace"))

    def _wait_time(self, deadline: float) -> float:
        if self.cancel_event and self.cancel_event.is_set():
            raise ToolExecutionError("sandbox command canceled during execution")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ToolExecutionError("sandbox command timed out")
        return min(remaining, 0.1) if self.cancel_event else remaining

    @staticmethod
    def _stop(process: subprocess.Popen[bytes], unit: str, environment: dict[str, str]) -> None:
        try:
            subprocess.run(
                ["/usr/bin/systemctl", "--user", "kill", "--kill-whom=all", "--signal=KILL", unit],
                env=environment, cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
