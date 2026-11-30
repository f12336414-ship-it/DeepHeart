"""Playwright research sessions with bounded egress and operator handoff."""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import socketserver
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from filelock import FileLock, Timeout

from .desktop_view import DesktopDisplay
from deepheart.runtime.contracts import (
    AUTHENTICATION_REQUIRED,
    DEEPSEEK_RESEARCH_URL,
    _AUTHENTICATION_NOTICE,
    _LEGACY_AUTHENTICATION,
    authentication_needed,
    authentication_snapshot,
)
from deepheart.runtime.sandbox import BrowserMounts, LinuxSandbox, SandboxLimits, ToolBlockedError, ToolExecutionError
from deepheart.runtime.state import private_state_directory
from deepheart.runtime.storage.store import Artifact, ArtifactStore, _json, _SQLite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS browser_jobs (
    id TEXT PRIMARY KEY, target TEXT NOT NULL, state TEXT NOT NULL,
    version INTEGER NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS browser_events (
    seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL, value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS browser_events_by_job ON browser_events (job_id, seq);
CREATE TABLE IF NOT EXISTS browser_live_commands (
    job_id TEXT PRIMARY KEY, version INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS browser_job_owners (
    job_id TEXT PRIMARY KEY, task_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS browser_artifact_pins (
    job_id TEXT NOT NULL, artifact_id TEXT NOT NULL,
    PRIMARY KEY (job_id, artifact_id)
);
"""
_MAX_BODY = 4 * 1024**2
_MAX_WORKER_PAUSE_BODY = 256 * 1024
_MAX_WORKER_TEXT_BYTES = 128 * 1024
_RESPONSE_HEADERS = {"content-type", "content-encoding", "content-security-policy", "location", "set-cookie"}
_TERMINAL_BROWSER_STATES = frozenset({"complete", "failed", "canceled", "expired"})
_CSDN_RUN_SECONDS = 40


def playwright_package(directory: Path) -> Path:
    metadata = directory / "package.json"
    if not directory.is_absolute() or not metadata.is_file():
        raise ToolBlockedError("DEEPHEART_PLAYWRIGHT_DIR must point to an installed playwright-core package")
    if json.loads(metadata.read_text(encoding="utf-8")).get("name") != "playwright-core":
        raise ToolBlockedError("DEEPHEART_PLAYWRIGHT_DIR must identify the official playwright-core package")
    return directory


def browser_path(executable: Path | None) -> Path:
    if executable is None:
        configured = os.getenv("DEEPHEART_ATTENDED_BROWSER") or os.getenv("DEEPHEART_CHROMIUM_BIN") or shutil.which("chromium")
        if not configured:
            raise ValueError("Pass the Chrome for Testing or Chromium executable using --browser-executable")
        executable = Path(configured)
    executable = executable.resolve(strict=True)
    if not executable.is_file():
        raise ValueError("--browser-executable must identify a Chrome for Testing or Chromium executable")
    return executable


def _run_site_reader(state_dir: Path, executable: Path | None, script_name: str, arguments: dict,
                     seconds: int, *, cancelled: Callable[[], bool] | None = None) -> dict:
    """Run a fixed Playwright reader in its own temporary, supervised Chromium profile."""
    from .attended_runtime import AttendedRuntime, launch_browser_process

    node = shutil.which("node")
    if node is None:
        raise ValueError("The browser reader requires Node.js on PATH")
    package = playwright_package(Path(os.getenv("DEEPHEART_PLAYWRIGHT_DIR", "/opt/deepheart/playwright-core")))
    executable = browser_path(executable)

    def prepare(runtime: AttendedRuntime) -> tuple[list[str], Path]:
        root = runtime.directory
        script = root / script_name
        script.write_bytes(files(__package__).joinpath(script_name).read_bytes())
        config = root / "launch.json"
        artifacts = root / "artifacts"
        artifacts.mkdir()
        config.write_text(_json({
            **arguments, "browser": str(executable), "driver": str(package), "profile": str(root / "profile"),
            "artifacts": str(artifacts), "stop": str(runtime.stop_request),
        }), encoding="utf-8")
        return [node, str(script), str(config)], config

    expires_at = time.time() + seconds
    deadline = time.monotonic() + seconds
    pending = []
    with launch_browser_process(state_dir, expires_at, pending.append, prepare, graceful=True,
                                stop_with_controller=True, stdout=subprocess.PIPE) as (process, _):
        while True:
            if cancelled and cancelled():
                result = {"status": "cancelled", "error": "本次读取已取消。"}
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result = {"status": "expired", "error": "浏览器读取超时。"}
                break
            try:
                output, _ = process.communicate(timeout=min(1, remaining) if cancelled else remaining)
            except subprocess.TimeoutExpired:
                continue
            try:
                result = json.loads(output)
            except ValueError:
                result = None
            if process.returncode != 0 or not isinstance(result, dict):
                result = {"status": "unavailable", "error": "浏览器进程没有返回读取结果。"}
            break
    if pending:
        result["cleanup_pending"] = str(pending[0])
    return result


def search_csdn(state_dir: Path, query: str, executable: Path | None) -> dict:
    query = query.strip()
    if not 1 <= len(query) <= 256 or any(ord(character) < 32 for character in query):
        raise ValueError("Use a single CSDN search query of 1–256 characters")
    result = _run_site_reader(state_dir, executable, "csdn_search.cjs", {"query": query}, _CSDN_RUN_SECONDS)
    if result["status"] == "expired":
        result.update(query=query, error="CSDN search timed out")
    elif result.get("query") != query:
        result.update(status="unavailable", query=query, error="The CSDN browser driver exited without a result")
    return result


def verified_xiaohongshu_card(result: dict) -> dict | None:
    """Keep the visible card and its normal official navigation parameters."""
    if not isinstance(result, dict):
        return None
    title = result.get("title")
    url = result.get("url")
    if (not isinstance(title, str) or not title.strip()
            or len(title) > 500 or not isinstance(url, str) or len(url) > 4096
            or any(ord(char) < 32 for char in title + url)):
        return None
    try:
        target = urlsplit(url)
    except ValueError:
        return None
    if target.scheme != "https" or target.netloc != "www.xiaohongshu.com" or not re.fullmatch(
        r"/(?:explore|discovery/item)/[a-fA-F0-9]{24}/?", target.path
    ):
        return None
    query = urlencode([(key, value) for key, value in parse_qsl(target.query)
                       if key in ("xsec_token", "xsec_source")])
    return {"title": title.strip(), "url": urlunsplit((*target[:3], query, ""))}


def verified_xiaohongshu_note(result: dict) -> dict:
    card = verified_xiaohongshu_card(result)
    if not card or result.get("status") != "completed" or result.get("detail_status") != "opened":
        raise ValueError("未在官方详情页核对同一笔记的标题和链接。")
    return {"status": "completed", "detail_status": "opened", **card}


def verified_xiaohongshu_cards(result: dict, limit: int) -> list[dict]:
    entries = result.get("cards")
    if result.get("status") != "completed" or not isinstance(entries, list) or not 1 <= len(entries) <= limit:
        raise ValueError("小红书推荐页没有返回可核验的可见卡片。")
    cards = []
    seen = set()
    for entry in entries:
        card = verified_xiaohongshu_card(entry)
        if not card:
            raise ValueError("小红书推荐卡片缺少有效的标题或官方链接。")
        note_id = urlsplit(card["url"]).path.rstrip("/").rsplit("/", 1)[-1].lower()
        if note_id not in seen:
            seen.add(note_id)
            cards.append(card)
    return cards


def read_xiaohongshu_note(state_dir: Path, executable: Path | None = None, *, headed: bool = False,
                          login_timeout: int | None = None, cancelled: Callable[[], bool] | None = None,
                          feed_limit: int | None = None) -> dict:
    login_timeout = (240 if headed else 0) if login_timeout is None else login_timeout
    if not 0 <= login_timeout <= 600 or (login_timeout and not headed):
        raise ValueError("手动授权等待时间必须在可见窗口的 0 至 600 秒内。")
    if feed_limit is not None and (type(feed_limit) is not int or not 1 <= feed_limit <= 5):
        raise ValueError("每次可列出 1 至 5 张可见推荐卡片。")
    result = _run_site_reader(state_dir, executable, "xiaohongshu_feed.cjs",
                              {"headed": headed, "login_timeout": login_timeout, "feed_limit": feed_limit},
                              45 + login_timeout, cancelled=cancelled)
    if result.get("status") == "completed":
        if feed_limit is not None:
            return {"status": "completed", "cards": verified_xiaohongshu_cards(result, feed_limit)}
        return verified_xiaohongshu_note(result)
    if card := verified_xiaohongshu_card(result.pop("observed_card", None)):
        result["observed_card"] = card
    return result


@dataclass(frozen=True)
class AuthorizedOrigin:
    url: str
    origin: str
    address: str
    local: bool

    @classmethod
    def resolve(cls, url: str, *, allow_loopback: bool = False) -> AuthorizedOrigin:
        normalized, origin, host, port, local = cls._validated_url(url, allow_loopback=allow_loopback)
        if local:
            address = host
        else:
            addresses = {answer[4][0] for answer in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
            if not addresses or any(not ipaddress.ip_address(address).is_global or ipaddress.ip_address(address).is_multicast
                                    for address in addresses):
                raise ValueError("browser research rejects non-public network destinations")
            address = min(addresses, key=lambda value: (ipaddress.ip_address(value).version, value))
        return cls(normalized, origin, address, local)

    @classmethod
    def normalize(cls, url: str, *, allow_loopback: bool = False) -> str:
        return cls._validated_url(url, allow_loopback=allow_loopback)[0]

    @staticmethod
    def _validated_url(url: str, *, allow_loopback: bool) -> tuple[str, str, str, int, bool]:
        if not url or len(url) > 2048 or any(ord(char) <= 32 or char == "\\" for char in url):
            raise ValueError("use a valid HTTPS URL for browser research")
        parts = urlsplit(url)
        if not parts.hostname or parts.username is not None or parts.password is not None or parts.fragment:
            raise ValueError("the browser URL requires a host and cannot contain credentials or a fragment")
        if parts.port == 0:
            raise ValueError("the browser URL needs a usable port")
        host = parts.hostname.encode("idna").decode("ascii")
        local = allow_loopback and host in {"127.0.0.1", "::1"} and parts.scheme == "http" and parts.port is not None
        if not local and parts.scheme != "https":
            raise ValueError("browser research uses HTTPS; explicit HTTP loopback is available for local fixtures")
        if not local and not re.fullmatch(r"[a-z0-9.-]+", host):
            raise ValueError("use a public HTTPS host")
        port = parts.port or (80 if local else 443)
        authority = f"[{host}]" if ":" in host else host
        if parts.port is not None and parts.port != (80 if parts.scheme == "http" else 443):
            authority += f":{parts.port}"
        normalized = urlunsplit((parts.scheme, authority, parts.path or "/", parts.query, ""))
        return normalized, f"{parts.scheme}://{authority}", host, port, local


class _UnixGateway(socketserver.TCPServer):
    address_family = getattr(socket, "AF_UNIX", socket.AF_UNSPEC)

    def handle_error(self, request: object, client_address: object) -> None:
        pass


class _OriginGateway(_UnixGateway):
    def __init__(
        self, socket_path: Path, target: AuthorizedOrigin, egress_closed: threading.Event | None = None,
    ) -> None:
        self.target = target
        self.remaining = 64
        self.remaining_bytes = 24 * 1024**2
        self.egress_closed = egress_closed if egress_closed is not None else threading.Event()
        super().__init__(str(socket_path), _OriginHandler)

class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int | None, address: str) -> None:
        super().__init__(host, port, timeout=7)
        self.address = address

    def connect(self) -> None:
        raw = socket.create_connection((self.address, self.port), self.timeout)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


class _OriginHandler(BaseHTTPRequestHandler):
    server: _OriginGateway
    timeout = 8

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if self.server.egress_closed.is_set():
            self.send_error(403, "browser origin egress is closed while paused")
            return
        if not self.path.startswith("/") or self.path.startswith("//") or len(self.path) > 5000:
            self.send_error(403, "browser path outside the task's authorized origin")
            return
        if self.server.remaining < 1 or self.server.remaining_bytes < 1:
            self.send_error(429, "browser request budget exhausted")
            return
        self.server.remaining -= 1
        target = self.server.target
        origin = urlsplit(target.origin)
        connection = (http.client.HTTPConnection(target.address, origin.port, timeout=7) if target.local
                      else _PinnedHTTPSConnection(origin.hostname, origin.port, target.address))
        headers = {"Accept-Encoding": "identity", "Connection": "close", "User-Agent": "DeepHeart research"}
        cookie = self.headers.get("Cookie", "")
        if cookie and len(cookie) <= 4096 and all(32 <= ord(char) < 127 for char in cookie):
            headers["Cookie"] = cookie
        try:
            connection.request(self.command, self.path, headers=headers)
            upstream = connection.getresponse()
            data = upstream.read(min(_MAX_BODY, self.server.remaining_bytes) + 1)
            if len(data) > min(_MAX_BODY, self.server.remaining_bytes):
                self.send_error(413, "browser response exceeds its configured limit")
                return
            self.server.remaining_bytes -= len(data)
            self.send_response(upstream.status)
            for name, value in upstream.getheaders():
                if name.lower() in _RESPONSE_HEADERS:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            self.send_error(502, "the authorized browser origin is unavailable")
        finally:
            connection.close()


@contextmanager
def _socket_gateway(prefix: str, gateway_factory: Callable[[Path], _UnixGateway], *, scratch: Path | str = "/tmp"):
    with tempfile.TemporaryDirectory(prefix=prefix, dir=scratch) as directory:
        address = Path(directory) / "browser.sock"
        with gateway_factory(address) as gateway:
            gateway.timeout = 0.1
            stop = threading.Event()

            def serve() -> None:
                while not stop.is_set():
                    gateway.handle_request()

            server = threading.Thread(target=serve, daemon=True)
            server.start()
            try:
                yield address
            finally:
                stop.set()
                server.join(timeout=0.2)


@dataclass(frozen=True)
class _LiveControl:
    deadline: float
    publish: Callable[[dict], int]
    take: Callable[[int], dict | None]
    desktop: DesktopDisplay | None = None
    egress_closed: threading.Event = field(default_factory=threading.Event)


class _LiveGateway(_UnixGateway):
    def __init__(self, socket_path: Path, control: _LiveControl) -> None:
        self.control = control
        super().__init__(str(socket_path), _LiveHandler)


def _validate_worker_payload(data: Any, *, allow_terminal: bool) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("Browser payload must be a JSON object")
    allowed_keys = {"status", "url", "title", "text", "reason", "form", "desktop", "operator_action", "error"}
    if not set(data) <= allowed_keys:
        raise ValueError("Browser payload contains unsupported fields")
    status = data.get("status")
    allowed_statuses = (
        {"awaiting_operator", "complete", "canceled", "expired", "failed"}
        if allow_terminal else {"awaiting_operator"}
    )
    if status not in allowed_statuses:
        raise ValueError("Unsupported browser status")
    cleaned: dict[str, Any] = {"status": status}
    if "desktop" in data:
        if type(data["desktop"]) is not bool:
            raise ValueError("Invalid browser desktop flag")
        cleaned["desktop"] = data["desktop"]
    if "operator_action" in data:
        if data["operator_action"] != AUTHENTICATION_REQUIRED or not allow_terminal:
            raise ValueError("Unsupported browser operator action")
        cleaned["operator_action"] = AUTHENTICATION_REQUIRED
        return cleaned
    if status == "failed":
        error = data.get("error")
        if not isinstance(error, str) or not error or len(error) > 2000:
            raise ValueError("Browser failure requires a bounded error message")
        cleaned["error"] = error
        if "url" in data:
            if not isinstance(data["url"], str) or len(data["url"]) > 4096:
                raise ValueError("Invalid browser URL")
            cleaned["url"] = data["url"]
        return cleaned
    for key, limit in (("url", 4096), ("title", 1024)):
        if key not in data or not isinstance(data[key], str) or len(data[key]) > limit:
            raise ValueError(f"Invalid browser {key}")
        cleaned[key] = data[key]
    text = data.get("text")
    if not isinstance(text, str) or len(text.encode("utf-8")) > _MAX_WORKER_TEXT_BYTES:
        raise ValueError("Browser extracted text must be a bounded string")
    cleaned["text"] = text
    if "reason" in data:
        reason = data["reason"]
        if reason is not None and (not isinstance(reason, str) or len(reason) > 1024):
            raise ValueError("Invalid browser pause reason")
        cleaned["reason"] = reason
    if "form" in data:
        form = data["form"]
        if form is not None:
            if (
                not isinstance(form, dict)
                or set(form) != {"action", "fields"}
                or not isinstance(form["action"], str)
                or len(form["action"]) > 4096
                or not isinstance(form["fields"], list)
                or len(form["fields"]) > 32
                or any(not isinstance(f, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,48}", f) for f in form["fields"])
            ):
                raise ValueError("Invalid browser form descriptor")
            form = {"action": form["action"], "fields": list(form["fields"])}
        cleaned["form"] = form
    return cleaned


class _LiveHandler(BaseHTTPRequestHandler):
    server: _LiveGateway
    timeout = 5

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.path != "/pause" or not 1 <= length <= _MAX_WORKER_PAUSE_BODY:
                raise ValueError
            body = _validate_worker_payload(json.loads(self.rfile.read(length)), allow_terminal=False)
        except (ValueError, TypeError, RecursionError):
            self.send_error(400, "invalid browser session event")
            return
        self.server.control.egress_closed.set()
        self._respond({"version": self.server.control.publish(body)})

    def do_GET(self) -> None:
        command = re.fullmatch(r"/command/(\d{1,9})", self.path)
        if command is None:
            self.send_error(404, "invalid browser command cursor")
            return
        self._respond(self.server.control.take(int(command[1])))

    def _respond(self, value: object) -> None:
        encoded = _json(value).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class BrowserJobNotFound(ValueError):
    pass


class BrowserService:
    """Read-only research and explicitly authorized continuation of a paused session."""

    def __init__(self, state_dir: Path, sandbox: LinuxSandbox, driver: Path, chromium: Path) -> None:
        state_dir.mkdir(mode=0o700, exist_ok=True, parents=True)
        metadata = state_dir.lstat()
        if (state_dir.is_symlink() or (os.name == "posix"
                and (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077))):
            raise ToolBlockedError("browser state must be private to the local controller account")
        self.state_dir = state_dir.resolve()
        self.sandbox = sandbox
        self.driver = driver
        self.chromium = chromium
        self.db = _SQLite(self.state_dir / "browser.sqlite", _SCHEMA)
        self.artifacts = ArtifactStore(self.state_dir / "browser-artifacts.sqlite")

    @classmethod
    def from_environment(cls, state_dir: Path) -> BrowserService:
        state_dir = state_dir.resolve()
        private_state_directory(state_dir)
        return cls(
            state_dir / "web",
            LinuxSandbox(bwrap=Path(os.getenv("DEEPHEART_BWRAP_BIN", "/usr/bin/bwrap")),
                         limits=SandboxLimits(memory_bytes=1536 * 1024**2, tasks=192)),
            Path(os.getenv("DEEPHEART_PLAYWRIGHT_DIR", "/opt/deepheart/playwright-core")),
            Path(os.getenv("DEEPHEART_CHROMIUM_BIN", "/usr/lib/chromium/chromium")),
        )

    def _preflight(self) -> None:
        self.sandbox.preflight()
        self.sandbox._executable(Path("/usr/bin/node"))
        self.sandbox._executable(self.chromium)
        playwright_package(self.driver)

    def start(
        self, url: str, *, allow_loopback: bool = False, live_seconds: int | None = None,
        desktop_seconds: int | None = None,
        on_pause: Callable[[dict], None] | None = None,
        task_id: str | None = None,
        queue_owner: str | None = None,
    ) -> dict:
        if live_seconds is not None and desktop_seconds is not None:
            raise ValueError("choose either a live view or a desktop window")
        if desktop_seconds is not None and queue_owner is not None:
            raise ValueError("a desktop window must be explicitly opened at this workstation")
        duration = desktop_seconds if desktop_seconds is not None else live_seconds
        if duration is not None and not 1 <= duration <= 900:
            raise ValueError("live handoff must be bounded to 1–900 seconds")
        task_id = str(uuid.uuid4()) if task_id is None else task_id
        profile = self.state_dir / "profiles" / task_id
        with self._lock(task_id):
            with self.db.write() as database:
                prior = database.execute("SELECT * FROM browser_jobs WHERE id=?", (task_id,)).fetchone()
                if prior is not None:
                    checked = AuthorizedOrigin.normalize(url, allow_loopback=allow_loopback)
                    if json.loads(prior["target"])["url"] != checked or self._owner(database, task_id) != queue_owner:
                        raise ValueError("Browser task ID already belongs to another source")
                    row = self._mark_interrupted(database, prior)
                    return {"task_id": task_id, "status": row["state"], "version": row["version"],
                            **json.loads(row["result"])}
            self._preflight()
            desktop = DesktopDisplay.from_environment(self.sandbox) if desktop_seconds is not None else None
            target = AuthorizedOrigin.resolve(url, allow_loopback=allow_loopback)
            if desktop is None:
                profile.mkdir(parents=True, mode=0o700, exist_ok=True)
            with self.db.write() as database:
                database.execute("INSERT INTO browser_jobs VALUES (?, ?, 'running', 1, ?)",
                                 (task_id, _json(asdict(target)), "{}"))
                if queue_owner is not None:
                    database.execute("INSERT INTO browser_job_owners VALUES (?, ?)", (task_id, queue_owner))
                self._event(database, task_id, "running", 1, {})
            live = None
            if duration is not None:
                deadline = time.time() + duration
                live = _LiveControl(
                    deadline,
                    lambda value: self._publish_live(task_id, profile, deadline, value, on_pause),
                    lambda version: self._take_live_command(task_id, version, deadline),
                    desktop,
                )
            return self._execute(task_id, target, profile, {}, live)

    def resume(self, task_id: str, version: int, *, fields: dict[str, str] | None = None,
               skip_interaction: bool = False, queue_owner: str | None = None) -> dict:
        if bool(fields) == skip_interaction:
            raise ValueError("choose either an explicit form submission or a read-only continuation")
        with self._lock(task_id):
            with self.db.connect() as database:
                if self._owner(database, task_id) != queue_owner:
                    raise ValueError("Use the matching queued task to resume this browser")
                current = self._row(database, task_id)
                if authentication_needed(json.loads(current["result"])):
                    raise ValueError("Authentication or verification requires the operator. This task can only be cancelled.")
            self._preflight()
            with self.db.write() as database:
                job = self._mark_interrupted(database, self._row(database, task_id))
                if job["version"] != version or job["state"] not in {"awaiting_operator", "interrupted"}:
                    raise ValueError("the browser handoff version is no longer available")
                if job["state"] == "interrupted" and not skip_interaction:
                    raise ValueError("an interrupted form action can only continue in read-only mode")
                target = AuthorizedOrigin(**json.loads(job["target"]))
                paused = json.loads(job["result"])
                if paused.get("live"):
                    raise ValueError("this browser still has an active page; use the versioned live handoff")
                action = {"skip": True} if skip_interaction else self._operator_input(paused, fields or {})
                attempt = version + 1
                database.execute("UPDATE browser_jobs SET state='running', version=? WHERE id=?", (attempt, task_id))
                self._event(database, task_id, "running", attempt, {"operator_action": "skip" if skip_interaction else "form"})
            profile = self.state_dir / "profiles" / task_id
            return self._execute(task_id, target, profile, action | {"paused_url": paused.get("url", target.url)})

    def live_command(self, task_id: str, version: int, action: str, *, fields: dict[str, str] | None = None) -> dict:
        if action not in {"view", "fill", "continue", "cancel"} or bool(fields) != (action == "fill"):
            raise ValueError("invalid live browser command")
        current = self.status(task_id)
        if current.get("operator_action") == AUTHENTICATION_REQUIRED:
            if action == "cancel":
                return self.cancel(task_id, version)
            raise ValueError("Authentication or verification requires the operator. This task can only be cancelled.")
        with self.db.write() as database:
            job = self._row(database, task_id)
            paused = json.loads(job["result"])
            if (job["state"] != "awaiting_operator" or job["version"] != version or not paused.get("live")
                    or paused["expires_at"] <= time.time()):
                raise ValueError("the live browser handoff version is no longer available")
            if paused.get("desktop") and action == "fill":
                raise ValueError("Use the local window to edit ordinary fields in a desktop handoff")
            if database.execute("SELECT 1 FROM browser_live_commands WHERE job_id=?", (task_id,)).fetchone():
                raise ValueError("a command is already pending for this live browser handoff")
            payload = {"action": action}
            if fields:
                payload.update(self._operator_input(paused, fields))
            database.execute("INSERT INTO browser_live_commands VALUES (?, ?, ?)", (task_id, version, _json(payload)))
        return {"task_id": task_id, "version": version, "status": "queued", "action": action}

    def cancel(self, task_id: str, version: int, *, queue_owner: str | None = None) -> dict:
        current = self.status(task_id)
        if current.get("live"):
            return self.live_command(task_id, version, "cancel")
        with self._lock(task_id), self.db.write() as database:
            if self._owner(database, task_id) != queue_owner:
                raise ValueError("Use the matching queued task to cancel this browser")
            row = self._row(database, task_id)
            if row["version"] != version or row["state"] not in {"awaiting_operator", "interrupted", "canceled"}:
                raise ValueError("the browser handoff version is no longer available")
            row = self._cancel_row(database, row)
            self._remove_profile(self.state_dir / "profiles" / task_id)
        outcome = {"task_id": task_id, "status": row["state"], "version": version, **json.loads(row["result"])}
        return authentication_snapshot(outcome) if authentication_needed(outcome) else outcome

    def _cancel_row(self, database, row):
        if row["state"] == "canceled":
            return row
        task_id = row["id"]
        result = json.loads(row["result"])
        outcome = {"operator_action": AUTHENTICATION_REQUIRED} if (
            result.get("operator_action") == AUTHENTICATION_REQUIRED
        ) else {}
        database.execute("DELETE FROM browser_live_commands WHERE job_id=?", (task_id,))
        database.execute("UPDATE browser_jobs SET state='canceled', result=? WHERE id=?", (_json(outcome), task_id))
        self._event(database, task_id, "canceled", row["version"], outcome)
        return self._row(database, task_id)

    def _take_live_command(self, task_id: str, version: int, deadline: float) -> dict | None:
        if deadline <= time.time():
            return None
        with self.db.write() as database:
            row = database.execute("SELECT payload FROM browser_live_commands WHERE job_id=? AND version=?",
                                   (task_id, version)).fetchone()
            if row is None:
                return None
            payload = json.loads(row["payload"])
            database.execute("DELETE FROM browser_live_commands WHERE job_id=?", (task_id,))
            database.execute("UPDATE browser_jobs SET state='running' WHERE id=?", (task_id,))
            self._event(database, task_id, "running", version, {"operator_action": payload["action"]})
            return payload

    def _publish_live(self, task_id: str, profile: Path, deadline: float, snapshot: dict,
                      on_pause: Callable[[dict], None] | None) -> int:
        if snapshot.get("desktop"):
            data = {"desktop": True, "url": snapshot["url"]}
        else:
            _, data = self._save_artifacts(task_id, profile, snapshot)
        data.update(live=True, expires_at=deadline)
        with self.db.write() as database:
            job = self._row(database, task_id)
            if job["state"] != "running":
                raise ValueError("invalid live browser pause state")
            generation = job["version"] + 1
            database.execute("UPDATE browser_jobs SET state='awaiting_operator', version=?, result=? WHERE id=?",
                             (generation, _json(data), task_id))
            self._event(database, task_id, "awaiting_operator", generation, data)
        if on_pause:
            on_pause({"task_id": task_id, "status": "awaiting_operator", "version": generation, **data})
        return generation

    @staticmethod
    def _operator_input(paused: dict, fields: dict[str, str]) -> dict:
        form = paused.get("form")
        if not form or not isinstance(form.get("fields"), list):
            raise ValueError("this handoff does not offer an ordinary GET form for operator continuation")
        if not set(fields) <= set(form["fields"]) or any(not isinstance(value, str) or len(value) > 256
                or any(ord(character) < 32 for character in value) for value in fields.values()):
            raise ValueError("only the names and ordinary text values from the paused form are accepted")
        return {"fields": fields, "form": form}

    def status(self, task_id: str) -> dict:
        with self.db.connect() as database:
            row = self._row(database, task_id)
        result = json.loads(row["result"])
        if (row["state"] == "running" or (row["state"] == "awaiting_operator" and result.get("live"))
                or result.get("reason") == _LEGACY_AUTHENTICATION):
            try:
                with self._lock(task_id), self.db.write() as database:
                    row = self._mark_interrupted(database, self._row(database, task_id))
            except Timeout:
                pass
        outcome = {"task_id": task_id, "status": row["state"], "version": row["version"], **json.loads(row["result"])}
        return authentication_snapshot(outcome) if authentication_needed(outcome) else outcome

    def events(self, task_id: str, *, after: int = 0) -> list[dict]:
        current = self.status(task_id)
        redact_all = authentication_needed(current)
        with self.db.connect() as database:
            events = [{"seq": row["seq"], **json.loads(row["value"])} for row in database.execute(
                "SELECT seq, value FROM browser_events WHERE job_id=? AND seq>? ORDER BY seq LIMIT 100", (task_id, after),
            )]
        return [
            {"seq": event["seq"], **authentication_snapshot(event)} if redact_all or authentication_needed(event) else event
            for event in events
        ]

    def retain_export(self, task_id: str, artifact_id: str) -> Artifact:
        if authentication_needed(self.status(task_id)):
            raise ValueError("Browser evidence cannot be exported from an authentication or verification pause")

        def read_and_pin() -> Artifact:
            artifact = self.artifacts.read(task_id, artifact_id)
            with self.db.write() as database:
                database.execute("INSERT OR IGNORE INTO browser_artifact_pins VALUES (?, ?)", (task_id, artifact_id))
            return artifact

        try:
            with self._lock(task_id):
                return read_and_pin()
        except Timeout:
            if self.status(task_id)["status"] in _TERMINAL_BROWSER_STATES:
                raise
            # Active browser tasks are already excluded from collection.
            return read_and_pin()

    def collect_expired(self, *, older_than: float, queue_terminal: Callable[[str], bool]) -> tuple[tuple[str, ...], int]:
        with self.db.connect() as database:
            jobs = database.execute(
                """SELECT j.id, o.task_id FROM browser_jobs AS j
                   LEFT JOIN browser_job_owners AS o ON o.job_id = j.id
                   WHERE j.state IN ('complete','failed','canceled','expired')
                      OR (o.task_id IS NOT NULL AND j.state IN ('awaiting_operator','interrupted'))""",
            ).fetchall()
        profiles = self.state_dir / "profiles"
        removed = []
        pruned = 0
        for job in jobs:
            job_id = job["id"]
            owner = job["task_id"]
            if owner is not None and not queue_terminal(owner):
                continue
            try:
                with self._lock(job_id):
                    if owner is not None and not queue_terminal(owner):
                        continue
                    with self.db.write() as database:
                        current = self._row(database, job_id)
                        if owner is not None and current["state"] in {"awaiting_operator", "interrupted"}:
                            current = self._cancel_row(database, current)
                        if current["state"] not in _TERMINAL_BROWSER_STATES:
                            continue
                        latest = database.execute(
                            "SELECT value FROM browser_events WHERE job_id=? ORDER BY seq DESC LIMIT 1", (job_id,),
                        ).fetchone()
                        if latest is None or json.loads(latest["value"])["timestamp"] > older_than:
                            continue
                        keep = {
                            row["artifact_id"] for row in database.execute(
                                "SELECT artifact_id FROM browser_artifact_pins WHERE job_id=?", (job_id,),
                            )
                        }
                    outcome = json.loads(current["result"])
                    keep.update(outcome[key] for key in ("text_artifact", "screenshot_artifact") if key in outcome)
                    if self._remove_profile(profiles / job_id):
                        removed.append(job_id)
                    pruned += len(self.artifacts.collect_unreferenced(job_id, keep, older_than=older_than))
            except Timeout:
                continue
        return tuple(removed), pruned

    def _remove_profile(self, profile: Path) -> bool:
        profiles = self.state_dir / "profiles"
        if (profile.parent != profiles or not profile.is_dir() or profiles.is_symlink() or profiles.is_junction()
                or profile.is_symlink() or profile.is_junction() or profile.resolve() != profile):
            return False
        shutil.rmtree(profile)
        return True

    def _lock(self, task_id: str) -> FileLock:
        if str(uuid.UUID(task_id)) != task_id:
            raise ValueError("invalid browser task ID")
        directory = self.state_dir / "locks"
        directory.mkdir(mode=0o700, exist_ok=True)
        return FileLock(directory / f"{task_id}.lock", timeout=0)

    def _mark_interrupted(self, database, row):
        result = json.loads(row["result"])
        if result.get("reason") == _LEGACY_AUTHENTICATION and row["state"] in {"awaiting_operator", "interrupted"}:
            task_id, version = row["id"], row["version"] + 1
            self._remove_profile(self.state_dir / "profiles" / task_id)
            outcome = authentication_snapshot({})
            database.execute("DELETE FROM browser_live_commands WHERE job_id=?", (task_id,))
            database.execute("DELETE FROM browser_artifact_pins WHERE job_id=?", (task_id,))
            database.execute("UPDATE browser_jobs SET state='awaiting_operator', version=?, result=? WHERE id=?",
                             (version, _json(outcome), task_id))
            self._event(database, task_id, "awaiting_operator", version, outcome)
            return self._row(database, task_id)
        if row["state"] != "running" and not (row["state"] == "awaiting_operator" and result.get("live")):
            return row
        task_id = row["id"]
        result.pop("form", None)
        result.pop("live", None)
        result.pop("expires_at", None)
        result["error"] = "Browser execution stopped before recording an outcome. Read-only continuation is available."
        database.execute("DELETE FROM browser_live_commands WHERE job_id=?", (task_id,))
        database.execute("UPDATE browser_jobs SET state='interrupted', result=? WHERE id=?", (_json(result), task_id))
        self._event(database, task_id, "interrupted", row["version"], result)
        return self._row(database, task_id)

    @staticmethod
    def _row(database, task_id: str):
        row = database.execute("SELECT * FROM browser_jobs WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise BrowserJobNotFound("unknown browser task")
        return row

    @staticmethod
    def _owner(database, job_id: str) -> str | None:
        row = database.execute("SELECT task_id FROM browser_job_owners WHERE job_id=?", (job_id,)).fetchone()
        return row["task_id"] if row is not None else None

    @staticmethod
    def _event(database, task_id: str, state: str, version: int, result: dict) -> None:
        payload = {"status": state, "version": version, "timestamp": time.time(), **result}
        database.execute("INSERT INTO browser_events (job_id, value) VALUES (?, ?)", (task_id, _json(payload)))

    @staticmethod
    def _read_profile_png(profile: Path, limit: int) -> bytes | None:
        supports_no_follow = hasattr(os, "O_NOFOLLOW") and os.supports_dir_fd
        if supports_no_follow:
            try:
                dir_fd = os.open(profile, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW)
            except OSError:
                return None
            try:
                try:
                    fd = os.open("view.png", os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
                except OSError:
                    return None
                try:
                    meta = os.fstat(fd)
                    if not stat.S_ISREG(meta.st_mode) or meta.st_size > limit:
                        return None
                    chunks: list[bytes] = []
                    total = 0
                    while total <= limit:
                        chunk = os.read(fd, min(65536, limit + 1 - total))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    return b"".join(chunks) if total <= limit else None
                finally:
                    os.close(fd)
            finally:
                try:
                    os.unlink("view.png", dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
                finally:
                    os.close(dir_fd)
        screenshot = profile / "view.png"
        try:
            parent_meta = os.lstat(profile)
            meta = os.lstat(screenshot)
        except OSError:
            return None
        if (
            stat.S_ISLNK(parent_meta.st_mode)
            or profile.is_junction()
            or not stat.S_ISDIR(parent_meta.st_mode)
            or stat.S_ISLNK(meta.st_mode)
            or screenshot.is_junction()
            or not stat.S_ISREG(meta.st_mode)
            or meta.st_size > limit
        ):
            screenshot.unlink(missing_ok=True)
            return None
        try:
            with screenshot.open("rb") as handle:
                data = handle.read(limit + 1)
            return data if len(data) <= limit else None
        finally:
            screenshot.unlink(missing_ok=True)

    def _save_artifacts(self, task_id: str, profile: Path, snapshot: dict) -> tuple[str, dict]:
        outcome = snapshot.copy()
        state = outcome.pop("status")
        summary = outcome.pop("text")
        outcome["text_artifact"] = self.artifacts.put(task_id, "research.txt", summary)
        if not outcome.get("desktop"):
            contents = self._read_profile_png(profile, _MAX_BODY)
            if contents is not None and contents.startswith(b"\x89PNG\r\n\x1a\n"):
                outcome["screenshot_artifact"] = self.artifacts.put(task_id, "view.png", contents)
        return state, outcome

    def _execute(self, task_id: str, target: AuthorizedOrigin, profile: Path, action: dict,
                 live: _LiveControl | None = None) -> dict:
        try:
            result = self._playwright(target, profile, action, live)
            if result.get("operator_action") == AUTHENTICATION_REQUIRED:
                state, outcome = "awaiting_operator", authentication_snapshot({})
            elif live and live.desktop and result.get("status") == "failed":
                state, outcome = "failed", {"url": target.url, "error": result["error"]}
            elif live and live.desktop and result.get("status") in {"canceled", "expired"}:
                state, outcome = result["status"], {"url": target.url, "desktop": True}
            else:
                state, outcome = self._save_artifacts(task_id, profile, result)
                if state not in {"complete", "awaiting_operator", "canceled", "expired"}:
                    raise ToolExecutionError("unexpected browser result")
        except ToolBlockedError as exc:
            state, outcome = "failed", {"error": str(exc)}
        except (ToolExecutionError, OSError, ValueError, KeyError) as exc:
            state = "interrupted" if action.get("fields") else "failed"
            outcome = {"url": action.get("paused_url", target.url), "error": str(exc)}
        authentication = outcome.get("operator_action") == AUTHENTICATION_REQUIRED
        with self.db.write() as database:
            owned = self._owner(database, task_id) is not None
            if authentication or state in {"failed", "canceled", "expired"} or (state == "complete" and not owned):
                self._remove_profile(profile)
            version = self._row(database, task_id)["version"] + int(authentication)
            database.execute("DELETE FROM browser_live_commands WHERE job_id=?", (task_id,))
            if authentication:
                database.execute("DELETE FROM browser_artifact_pins WHERE job_id=?", (task_id,))
            database.execute("UPDATE browser_jobs SET state=?, version=?, result=? WHERE id=?",
                             (state, version, _json(outcome), task_id))
            self._event(database, task_id, state, version, outcome)
        return self.status(task_id)

    def _playwright(self, target: AuthorizedOrigin, profile: Path, action: dict, live: _LiveControl | None) -> dict:
        with ExitStack() as capabilities:
            display = capabilities.enter_context(live.desktop.open(profile.name, live.deadline)) if live and live.desktop else None
            scratch = display.root if display is not None else "/tmp"
            path = capabilities.enter_context(tempfile.TemporaryDirectory(prefix="deepheart-playwright-", dir=scratch))
            gateway = capabilities.enter_context(_socket_gateway(
                "deepheart-web-",
                lambda socket: _OriginGateway(socket, target, live.egress_closed if live else None),
                scratch=scratch,
            ))
            workspace = Path(path)
            shutil.copyfile(Path(__file__).with_name("browser_worker.cjs"), workspace / "worker.cjs")
            payload = {"url": target.url, "origin": target.origin,
                       "chromium": f"/opt/deepheart/chromium/{self.chromium.resolve().name}", **action}
            legacy = profile / "profile"
            if display is None and legacy.is_dir() and not legacy.is_symlink() and not (profile / "storage.json").is_file():
                payload["legacy_profile"] = True
            live_socket = None
            timeout = 45
            if live:
                live_socket = capabilities.enter_context(_socket_gateway(
                    "deepheart-live-", lambda socket: _LiveGateway(socket, live), scratch=scratch,
                ))
                payload["live_until"] = live.deadline
                timeout += max(0, live.deadline - time.time())
                if display is not None:
                    from .live_view import _QUERY_FIELDS

                    payload["desktop_fields"] = sorted(_QUERY_FIELDS)
            result = self.sandbox.run(["/usr/bin/node", "/workspace/worker.cjs"], workspace,
                                      session=profile if display is None else None,
                                      browser=BrowserMounts(self.driver, self.chromium, gateway, live_socket),
                                      **({"display": display.mounts} if display is not None else {}),
                                      prompt=_json(payload), timeout=timeout)
            if result.returncode and display is not None and display.closed.is_set():
                return {"status": "canceled", "title": "", "text": "", "url": target.url, "desktop": True}
        if result.returncode:
            raise ToolExecutionError("Playwright did not complete the bounded browser operation")
        for line in reversed(result.output.splitlines()):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict) and "status" in value:
                return _validate_worker_payload(value, allow_terminal=True)
        raise ToolExecutionError("Playwright returned no browser result")


def configure(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="web_command", required=True)
    csdn = commands.add_parser("search-csdn", help="search public CSDN articles and read back a result title")
    csdn.add_argument("query")
    csdn.add_argument("--browser-executable", type=Path, help="Chrome for Testing or Chromium executable")
    start = commands.add_parser("start", help="research one authorized origin")
    start.add_argument("url")
    start.add_argument("--allow-loopback", action="store_true", help="allow this exact HTTP loopback origin for a local fixture")
    presentation = start.add_mutually_exclusive_group()
    presentation.add_argument("--live", type=int, nargs="?", const=120, metavar="SECONDS",
                              help="keep the original page open for local operator handoff")
    presentation.add_argument("--desktop", type=int, nargs="?", const=120, metavar="SECONDS",
                              help="open an isolated local X11 window for the original page")
    status = commands.add_parser("status", help="inspect the browser result or handoff")
    status.add_argument("task_id")
    resume = commands.add_parser("resume", help="authorize continuation of one specific browser handoff")
    resume.add_argument("task_id")
    resume.add_argument("--version", type=int, required=True)
    action = resume.add_mutually_exclusive_group(required=True)
    action.add_argument("--skip-interaction", action="store_true")
    action.add_argument("--field", action="append", default=[], metavar="NAME=VALUE")
    cancel = commands.add_parser("cancel", help="cancel one specific browser handoff")
    cancel.add_argument("task_id")
    cancel.add_argument("--version", type=int, required=True)
    live = commands.add_parser("live", help="control the original browser page from a second local terminal")
    live.add_argument("task_id")
    live.add_argument("--version", type=int, required=True)
    live_action = live.add_mutually_exclusive_group(required=True)
    live_action.add_argument("--view", dest="action", action="store_const", const="view")
    live_action.add_argument("--field", action="append", default=[], metavar="NAME=VALUE")
    live_action.add_argument("--continue", dest="action", action="store_const", const="continue")
    live_action.add_argument("--cancel", dest="action", action="store_const", const="cancel")
    view = commands.add_parser("view", help="open a temporary local operator panel for an active live handoff")
    view.add_argument("task_id")
    events = commands.add_parser("events", help="read browser events after a subscription cursor")
    events.add_argument("task_id")
    events.add_argument("--after", type=int, default=0)
    export = commands.add_parser("export", help="export a read-only text or screenshot artifact to a new file")
    export.add_argument("task_id")
    export.add_argument("artifact_id")
    export.add_argument("--output", type=Path, required=True)
    handoff = commands.add_parser("handoff", help="pair a local browser with a paused DeepSeek research task")
    handoff.add_argument("task_id")
    handoff.add_argument("--pause-version", type=int, required=True)
    handoff.add_argument("--timeout", type=int, default=600, metavar="SECONDS")
    handoff.add_argument("--open", action="store_true", help="open and bind a temporary browser at DeepSeek sign-in")
    handoff.add_argument("--browser-executable", type=Path, help="Chrome for Testing or Chromium executable used with --open")
    login = commands.add_parser("confirm-login", help="record your own DeepSeek sign-in confirmation for a paused task")
    login.add_argument("task_id")
    login.add_argument("--pause-version", type=int, required=True)
    extension = commands.add_parser("handoff-extension", help="export the unpacked Chrome/Edge handoff extension")
    extension.add_argument("--output", type=Path, required=True)


def _fields(values: list[str]) -> dict[str, str]:
    pairs = [field.partition("=") for field in values]
    if any(not name or not separator for name, separator, _ in pairs) or len({name for name, _, _ in pairs}) != len(pairs):
        raise ValueError("form fields must be distinct NAME=VALUE entries")
    return {name: value for name, _, value in pairs}


def run(args: argparse.Namespace, state_dir: Path) -> int:
    if args.web_command == "search-csdn":
        result = search_csdn(state_dir, args.query, args.browser_executable)
        print(json.dumps(result), flush=True)
        return int(result["status"] != "completed")
    service = BrowserService.from_environment(state_dir)
    if args.web_command == "view":
        from .live_view import BrowserLiveView, serve_local_view

        serve_local_view(
            BrowserLiveView(service, args.task_id),
            lambda url, expires_at: print(_json({"operator_url": url, "expires_at": expires_at}), flush=True),
        )
        return 0
    if args.web_command == "start":
        result = service.start(args.url, allow_loopback=args.allow_loopback, live_seconds=args.live,
                               desktop_seconds=args.desktop,
                               on_pause=lambda value: print(_json(value), flush=True))
    elif args.web_command == "resume":
        result = service.resume(args.task_id, args.version, fields=_fields(args.field),
                                skip_interaction=args.skip_interaction)
    elif args.web_command == "cancel":
        result = service.cancel(args.task_id, args.version)
    elif args.web_command == "live":
        result = service.live_command(args.task_id, args.version, args.action or "fill", fields=_fields(args.field))
    elif args.web_command == "status":
        result = service.status(args.task_id)
    elif args.web_command == "events":
        result = {"events": service.events(args.task_id, after=args.after)}
    else:
        artifact = service.retain_export(args.task_id, args.artifact_id)
        with args.output.open("xb") as output:
            output.write(artifact.content)
        result = {"artifact_id": artifact.artifact_id, "output": str(args.output.resolve())}
    stream = args.web_command == "start" and (args.live is not None or args.desktop is not None)
    print(json.dumps(result, ensure_ascii=False, indent=None if stream else 2), flush=True)
    return int(args.web_command in {"start", "resume"} and result.get("status") in {"failed", "interrupted", "expired"})


def collect_browser_runtime(
    state_dir: Path, *, older_than: float, queue_terminal: Callable[[str], bool],
) -> tuple[tuple[str, ...], int]:
    web = state_dir / "web"
    if web.is_symlink() or web.is_junction() or not (web / "browser.sqlite").is_file():
        return (), 0
    return BrowserService.from_environment(state_dir).collect_expired(older_than=older_than, queue_terminal=queue_terminal)
