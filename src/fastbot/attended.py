"""One-time local handoff with an attended DeepSeek browser tab."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.resources import files
from pathlib import Path

from filelock import Timeout

from .attended_runtime import BROWSER_STOP_GRACE, AttendedRuntime, attended_runtime, browser_supervisor_command
from .browser import DEEPSEEK_RESEARCH_URL, playwright_package
from .engine import task_lock
from .runtime_stores import RuntimeStoreProvider
from .scheduler import TaskConflict, TaskQueue, attended_pending
from .worker import queue_for, relay_thread

MAX_SELECTION_BYTES = 32 * 1024
_MAX_REQUEST = 6 * MAX_SELECTION_BYTES + 512
_PREFIX = "/fastbot-handoff/v1/"
_EXTENSION_ORIGIN = re.compile(r"chrome-extension://[a-p]{32}")
_LOGIN_URL = DEEPSEEK_RESEARCH_URL + "sign_in"
_STARTUP_SECONDS = 45
_CHAT_WAIT_REASONS = frozenset({
    "chat_page_unavailable", "verification_visible", "composer_missing", "composer_ambiguous",
    "composer_not_editable", "composer_has_draft", "existing_conversation", "composer_ready",
})


def export_extension(output: Path) -> Path:
    source = files("fastbot").joinpath("attended_extension")
    output.mkdir()
    for entry in source.iterdir():
        if entry.is_file():
            (output / entry.name).write_bytes(entry.read_bytes())
    return output.resolve()


def browser_path(executable: Path | None) -> Path:
    if executable is None:
        configured = os.getenv("FASTBOT_ATTENDED_BROWSER") or shutil.which("chromium")
        if not configured:
            raise ValueError("Pass the Chrome for Testing or Chromium executable using --browser-executable")
        executable = Path(configured)
    executable = executable.resolve(strict=True)
    if not executable.is_file():
        raise ValueError("--browser-executable must identify a Chrome for Testing or Chromium executable")
    return executable


def _launch_browser(state_dir: Path, executable: Path, pairing_code: str, expires_at: float,
                    on_cleanup_pending: Callable[[Path], None]):
    def prepare(runtime: AttendedRuntime) -> tuple[list[str], Path]:
        root = runtime.directory
        extension = export_extension(root / "extension")
        manifest_path = extension / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["permissions"].append("webNavigation")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        config = extension / "launch.json"
        config.write_text(json.dumps({"pairing_code": pairing_code, "expires_at": expires_at}), encoding="utf-8")
        return [
            str(executable), f"--user-data-dir={root / 'profile'}", f"--load-extension={extension}",
            f"--disable-extensions-except={extension}", "--no-first-run", "--no-default-browser-check", "about:blank",
        ], config

    return _launch_process(state_dir, expires_at, on_cleanup_pending, prepare)


def _launch_chat_browser(state_dir: Path, executable: Path, expires_at: float, control: dict,
                         on_cleanup_pending: Callable[[Path], None]):
    node = shutil.which("node")
    if node is None:
        raise ValueError("A DeepSeek chat check requires Node.js on PATH")
    driver = playwright_package(Path(os.getenv("FASTBOT_PLAYWRIGHT_DIR", "/opt/fastbot/playwright-core")))

    def prepare(runtime: AttendedRuntime) -> tuple[list[str], Path]:
        root = runtime.directory
        script = root / "attended_chat.cjs"
        script.write_bytes(files("fastbot").joinpath(script.name).read_bytes())
        config = root / "launch.json"
        config.write_text(json.dumps({
            **control, "expires_at": expires_at, "driver": str(driver), "browser": str(executable),
            "profile": str(root / "profile"), "stop": str(runtime.stop_request), "sign_in": _LOGIN_URL,
        }), encoding="utf-8")
        return [node, str(script), str(config)], config

    return _launch_process(state_dir, expires_at, on_cleanup_pending, prepare, graceful=True)


@contextmanager
def _launch_process(state_dir: Path, expires_at: float, on_cleanup_pending: Callable[[Path], None],
                    prepare: Callable[[AttendedRuntime], tuple[list[str], Path]], *, graceful: bool = False):
    with attended_runtime(state_dir, expires_at) as runtime:
        root = runtime.directory
        try:
            command, config = prepare(runtime)
            runtime.write_lease(expires_at, "launching")
            supervisor = (browser_supervisor_command(runtime, command, graceful=True) if graceful
                          else browser_supervisor_command(runtime, command))
            try:
                process = subprocess.Popen(
                    supervisor,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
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
                        process.wait(timeout=BROWSER_STOP_GRACE + (3 if graceful else 1))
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


class _Handoff:
    def __init__(self, state_dir: Path, stores: RuntimeStoreProvider, queue: TaskQueue,
                 task_id: str, version: int, timeout: int, *, automatic: bool = False, login_only: bool = False,
                 chat_marker: str | None = None) -> None:
        self.state_dir, self.stores, self.queue = state_dir, stores, queue
        self.task_id, self.version = task_id, version
        self.expires_at = time.time() + timeout
        self.deadline = time.monotonic() + timeout
        self.pairing_token = secrets.token_urlsafe(32)
        self.selection_token = secrets.token_urlsafe(32)
        self.binding: tuple[str, int] | None = None
        self.automatic = automatic
        self.login_only = login_only
        self.chat_marker = chat_marker
        self.chat_claim_cursor: int | None = None
        self.driver_ready = False
        self.driver_progress: tuple[str, str | None] | None = None
        self.opened = False
        self.received = False

    def active(self) -> bool:
        return time.monotonic() < self.deadline and attended_pending(self.queue.get(self.task_id), self.version)

    def claim_chat(self) -> None:
        if not self.opened or not self.active():
            raise TaskConflict("This chat check requires navigation in the paired browser")
        claim = self.queue.claim_attended_chat(self.task_id, pause_version=self.version)
        self.chat_claim_cursor = claim.cursor

    def accept(self, text: str) -> None:
        with task_lock(self.state_dir, self.task_id):
            if not self.active():
                raise TaskConflict("This handoff is no longer waiting for a receipt")
            chat_check = self.chat_marker is not None
            if chat_check and (self.chat_claim_cursor is None or text != self.chat_marker):
                raise TaskConflict("The reply does not match an attempt claimed in this handoff")
            store = self.stores.artifacts()
            thread = relay_thread(self.task_id)
            with store.stage_intake({thread: self.task_id}) as writer:
                artifact = writer.put(thread, "deepseek-chat-reply.txt" if chat_check else "browser-research.txt", text)
            try:
                if time.monotonic() >= self.deadline:
                    raise TaskConflict("This handoff expired")
                if chat_check:
                    self.queue.confirm_attended_chat(
                        self.task_id, pause_version=self.version, claim_cursor=self.chat_claim_cursor,
                        reply=text, reply_artifact=artifact,
                    )
                else:
                    self.queue.resume(self.task_id, {
                        "kind": "browser_attended_selection", "pause_version": self.version, "text_artifact": artifact,
                    }, pause_version=self.version)
            except TaskConflict:
                store.resolve_intake(thread, self.task_id, keep=False)
                raise
            self.received = True
            with suppress(sqlite3.Error, OSError):
                store.resolve_intake(thread, self.task_id, keep=True)  # GC can finalize a committed intake.


class _HandoffServer(HTTPServer):
    def __init__(self, handoff: _Handoff) -> None:
        self.handoff = handoff
        super().__init__(("127.0.0.1", 0), _HandoffHandler)
        self.timeout = 0.5

    def handle_error(self, request: object, client_address: object) -> None:
        pass


class _HandoffHandler(BaseHTTPRequestHandler):
    server: _HandoffServer
    timeout = 2.0

    def log_message(self, *args: object) -> None:
        pass

    def _reply(self, status: int, result: dict) -> None:
        payload = json.dumps(result).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        handoff = self.server.handoff
        operation = self.path.removeprefix(_PREFIX)
        origin = self.headers.get("Origin", "")
        chat_check = handoff.chat_marker is not None
        pairing = operation == "pair"
        authorization = self.headers.get("Authorization", "")
        token = handoff.pairing_token if chat_check or pairing else handoff.selection_token
        allowed = (
            not origin and operation in {"ready", "opened", "progress", "claim-chat", "confirm-chat"}
            if chat_check else
            _EXTENSION_ORIGIN.fullmatch(origin) and operation in {"pair", "opened", "confirm", "confirm-login"}
        )
        if (
            not self.path.startswith(_PREFIX) or not allowed
            or self.headers.get_all("Host") != [f"127.0.0.1:{self.server.server_port}"]
            or not authorization.isascii() or not secrets.compare_digest(authorization, f"Bearer {token}")
        ):
            self._reply(403, {"error": "Invalid FastBot handoff"})
            return
        try:
            if handoff.received or not handoff.active():
                raise TaskConflict("This handoff is no longer waiting for a receipt")
            payload = self._read_payload()
            if chat_check:
                status = self._drive_chat(operation, payload)
                self._reply(200, {"status": status})
                return
            tab_id = payload.get("tab_id")
            if type(tab_id) is not int or not 0 <= tab_id <= 2**31 - 1:
                raise ValueError("Invalid browser tab")
            if pairing:
                if set(payload) != {"tab_id"} or handoff.binding is not None:
                    raise TaskConflict("This pairing code is already bound or invalid")
                if handoff.automatic:
                    handoff.queue.record_attended_navigation(handoff.task_id, pause_version=handoff.version, status="paired")
                handoff.binding = (origin, tab_id)
                self._reply(200, {
                    "task_id": handoff.task_id, "pause_version": handoff.version,
                    "expires_at": handoff.expires_at, "selection_token": handoff.selection_token,
                    "login_only": handoff.login_only,
                })
                return
            if (
                handoff.binding != (origin, tab_id) or type(payload.get("pause_version")) is not int
                or payload["pause_version"] != handoff.version
            ):
                raise TaskConflict("The browser tab or pause version does not match")
            if operation == "opened":
                if not handoff.automatic or set(payload) != {"tab_id", "pause_version"}:
                    raise ValueError("Unexpected navigation receipt")
                handoff.queue.record_attended_navigation(handoff.task_id, pause_version=handoff.version, status="opened")
                handoff.opened = True
                self._reply(200, {"status": "opened"})
                return
            if operation == "confirm-login":
                if not handoff.login_only or set(payload) != {"tab_id", "pause_version"}:
                    raise ValueError("Unexpected login confirmation")
                if not handoff.opened or not handoff.active():
                    raise TaskConflict("This handoff requires a completed navigation before sign-in confirmation")
                handoff.queue.confirm_attended_login(handoff.task_id, pause_version=handoff.version)
                handoff.received = True
                self._reply(200, {"status": "login_confirmed"})
                return
            if handoff.login_only:
                raise ValueError("This handoff receives only an operator sign-in statement")
            text = payload.get("text")
            if set(payload) != {"tab_id", "pause_version", "text"} or not isinstance(text, str) or not text.strip():
                raise ValueError("Select nonempty text from the bound tab")
            selected = text.encode("utf-8")
            if len(selected) > MAX_SELECTION_BYTES:
                raise ValueError("The selection exceeds 32 KiB")
            handoff.accept(text)
        except (Timeout, TaskConflict):
            self._reply(409, {"error": "This handoff is busy, stale, or bound to a different tab"})
        except (ValueError, RecursionError):
            self._reply(400, {"error": "Invalid or oversized handoff data"})
        except (OSError, sqlite3.Error):
            self._reply(503, {"error": "FastBot could not record the handoff"})
        else:
            self._reply(200, {"status": "handed_back"})

    def _drive_chat(self, operation: str, payload: dict) -> str:
        handoff = self.server.handoff
        extra = {"confirm-chat": {"reply"}, "progress": {"phase"}}
        fields = {"pause_version", *extra.get(operation, ())}
        if operation == "progress" and payload.get("phase") == "waiting_chat" and "reason" in payload:
            fields.add("reason")
        if set(payload) != fields:
            raise ValueError("Unexpected driver receipt")
        if type(payload["pause_version"]) is not int or payload["pause_version"] != handoff.version:
            raise TaskConflict("The pause version does not match")
        if operation == "ready" and not handoff.driver_ready:
            handoff.queue.record_attended_navigation(handoff.task_id, pause_version=handoff.version, status="paired",
                                                      source="playwright")
            handoff.driver_ready = True
            return "ready"
        if not handoff.driver_ready:
            raise TaskConflict("The Playwright browser is not ready")
        if operation == "opened":
            handoff.queue.record_attended_navigation(handoff.task_id, pause_version=handoff.version, status="opened",
                                                      source="playwright")
            handoff.opened = True
            return "opened"
        if operation == "progress" and handoff.opened:
            phase = payload["phase"]
            reason = payload.get("reason")
            if phase == "waiting_chat" and (reason is None or isinstance(reason, str) and reason in _CHAT_WAIT_REASONS):
                handoff.driver_progress = (phase, reason)
                return "recorded"
            if phase == "chat_sent" and handoff.chat_claim_cursor is not None:
                handoff.driver_progress = (phase, None)
                return "recorded"
        if operation == "claim-chat":
            handoff.claim_chat()
            return "claimed"
        if operation == "confirm-chat" and payload["reply"] == handoff.chat_marker:
            if handoff.driver_progress != ("chat_sent", None):
                raise TaskConflict("The Playwright driver has not reported the test message on the new chat")
            handoff.accept(payload["reply"])
            return "confirmed"
        raise ValueError("Unexpected driver receipt")

    def _read_payload(self) -> dict:
        headers = self.headers.get_all("Content-Length", [])
        if (
            self.headers.get("Content-Type") != "application/json" or "Transfer-Encoding" in self.headers
            or len(headers) != 1 or not re.fullmatch(r"[0-9]{1,6}", headers[0])
            or not 1 <= int(headers[0]) <= _MAX_REQUEST
        ):
            raise ValueError("Expected a bounded JSON body")
        data = json.loads(self.rfile.read(int(headers[0])))
        if not isinstance(data, dict):
            raise ValueError("Expected an object")
        return data


def _serve_open_browser(server: _HandoffServer, executable: Path, receipt: dict,
                        on_event: Callable[[dict], None]) -> None:
    handoff = server.handoff
    detail = {key: receipt[key] for key in ("task_id", "pause_version", "expires_at")}
    startup_deadline = min(handoff.deadline, time.monotonic() + _STARTUP_SECONDS)
    def cleanup_pending(directory: Path) -> None:
        on_event({**detail, "status": "cleanup_pending", "directory": str(directory)})

    chat_check = handoff.chat_marker is not None
    if chat_check:
        launch = _launch_chat_browser(handoff.state_dir, executable, handoff.expires_at, {
            "port": server.server_port, "token": handoff.pairing_token, "pause_version": handoff.version,
            "marker": handoff.chat_marker,
        }, cleanup_pending)
    else:
        launch = _launch_browser(handoff.state_dir, executable, receipt["pairing_code"], handoff.expires_at,
                                 cleanup_pending)
    with launch as (process, config):
        on_event({**detail, "status": "starting"})
        reported_pair = reported_open = reported_claim = False
        reported_progress = None
        while not handoff.received and handoff.active():
            server.handle_request()
            if (handoff.binding is not None or handoff.driver_ready) and not reported_pair:
                with suppress(PermissionError):
                    config.unlink(missing_ok=True)
                reported_pair = True
                on_event({**detail, "status": "paired"})
            if handoff.opened and not reported_open:
                reported_open = True
                on_event({**detail, "status": "opened", "url": _LOGIN_URL})
                if chat_check:
                    on_event({**detail, "status": "waiting_login"})
            if handoff.chat_claim_cursor is not None and not reported_claim:
                reported_claim = True
                on_event({**detail, "status": "chat_claimed"})
            if handoff.driver_progress is not None and handoff.driver_progress != reported_progress:
                reported_progress = handoff.driver_progress
                status, reason = reported_progress
                on_event({**detail, "status": status, **({"reason": reason} if reason is not None else {})})
            if handoff.received or not handoff.active():
                break
            exit_code = process.poll()
            if exit_code is not None:
                if chat_check and not handoff.driver_ready:
                    raise ValueError(f"Playwright could not start the temporary browser (exit {exit_code}). "
                                     "Check Node.js, playwright-core and the browser executable")
                raise ValueError(f"The temporary browser closed (exit {exit_code}) before FastBot received the handoff")
            if not handoff.opened and time.monotonic() >= startup_deadline:
                if reported_pair:
                    raise ValueError("The browser paired but did not report a completed DeepSeek sign-in navigation")
                if chat_check:
                    raise ValueError("Playwright did not start the temporary browser. Check Node.js, playwright-core and the browser executable")
                raise ValueError("The extension did not pair. Use Chrome for Testing or Chromium with unpacked extension support")


def serve_handoff(state_dir: Path, stores: RuntimeStoreProvider, task_id: str, version: int,
                  timeout: int, on_event: Callable[[dict], None], *, browser_executable: Path | None = None) -> str:
    if not 1 <= timeout <= 1800:
        raise ValueError("The handoff timeout must be 1–1800 seconds")
    queue = queue_for(state_dir, stores=stores)
    with task_lock(state_dir, f"browser-attended:{task_id}"):
        task = queue.get(task_id)
        if not attended_pending(task, version):
            raise TaskConflict("This task has no attended browser pause at the supplied version")
        login_only = bool(task.payload.get("login_only"))
        chat_marker = None
        if task.payload.get("chat_check"):
            chat_marker = task.payload.get("chat_marker")
            if not isinstance(chat_marker, str) or not re.fullmatch(r"FASTBOT-[0-9a-f]{16}", chat_marker):
                raise TaskConflict("This DeepSeek chat check has no valid marker")
            if browser_executable is None:
                raise TaskConflict("Use --open for a DeepSeek chat check")
            if queue.attended_chat_claim(task_id, pause_version=version) is not None:
                raise TaskConflict("The send attempt was already claimed and its outcome is unknown. Cancel this task before starting another check.")
        if login_only and browser_executable is None:
            raise TaskConflict("Use --open for a login-only handoff so FastBot can record the sign-in navigation")
        handoff = _Handoff(state_dir, stores, queue, task_id, version, timeout, automatic=browser_executable is not None,
                           login_only=login_only, chat_marker=chat_marker)
        with _HandoffServer(handoff) as server:
            receipt = {
                "task_id": task_id, "pause_version": version, "expires_at": handoff.expires_at,
                "pairing_code": f"fastbot-v1:{server.server_port}:{handoff.pairing_token}",
            }
            if browser_executable is None:
                on_event(receipt)
                while not handoff.received and handoff.active():
                    server.handle_request()
            else:
                _serve_open_browser(server, browser_executable, receipt, on_event)
    if (handoff.login_only and queue.login_confirmation(task_id, pause_version=version) is not None
            and queue.attended_opened(task_id, pause_version=version) is not None):
        return "login_confirmed"
    if handoff.received:
        return "chat_confirmed" if handoff.chat_marker is not None else "handed_back"
    return "expired" if time.monotonic() >= handoff.deadline else "ended"
