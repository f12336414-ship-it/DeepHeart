"""Local operator access to one active, versioned Playwright handoff."""

from __future__ import annotations

import base64
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Protocol
from urllib.parse import parse_qs, urlencode


_ACTIONS = frozenset({"view", "fill", "continue", "cancel"})
_FORM_LIMIT = 64 * 1024
_QUERY_FIELDS = frozenset({
    "q", "query", "search", "keyword", "keywords", "term", "filter", "category", "tag", "page", "sort", "lang",
})
_LABELS = {
    "awaiting_operator": "等待操作",
    "running": "处理中",
    "complete": "已交回",
    "canceled": "已取消",
    "expired": "已超时",
    "failed": "会话失败",
    "interrupted": "会话中断",
}


@dataclass(frozen=True, slots=True)
class LiveSnapshot:
    status: str
    version: int
    expires_at: float | None = None
    title: str = ""
    source: str = ""
    png: bytes | None = None
    fields: tuple[str, ...] = ()

    @property
    def actionable(self) -> bool:
        return self.status == "awaiting_operator" and self.expires_at is not None and time.time() < self.expires_at


class _BrowserArtifactsPort(Protocol):
    def read(self, task_id: str, artifact_id: str, *, max_bytes: int | None = None) -> Any: ...


class _BrowserServicePort(Protocol):
    artifacts: _BrowserArtifactsPort

    def status(self, task_id: str) -> dict: ...

    def live_command(self, task_id: str, version: int, action: str, *, fields: dict[str, str] | None = None) -> dict: ...


class LiveViewPort(Protocol):
    def snapshot(self, *, screenshot: bool = False) -> LiveSnapshot: ...

    def command(self, version: int, action: str, fields: dict[str, str]) -> None: ...


class BrowserLiveView:
    def __init__(self, service: _BrowserServicePort, task_id: str):
        self.service = service
        self.task_id = task_id

    def snapshot(self, *, screenshot: bool = False) -> LiveSnapshot:
        state = self.service.status(self.task_id)
        form = state.get("form") or {}
        names = form.get("fields", [])
        artifact_id = state.get("screenshot_artifact")
        fields = tuple(names) if artifact_id and isinstance(names, list) and len(names) <= 16 and all(
            isinstance(name, str) and name.casefold() in _QUERY_FIELDS for name in names
        ) else ()
        png = None
        if screenshot and artifact_id:
            png = self.service.artifacts.read(
                self.task_id, artifact_id, max_bytes=4 * 1024**2,
            ).content
        return LiveSnapshot(
            state["status"], state["version"], state["expires_at"] if state.get("live") else None,
            state.get("title", ""), state.get("url", ""), png, fields,
        )

    def command(self, version: int, action: str, fields: dict[str, str]) -> None:
        state = self.snapshot()
        if not state.actionable or state.version != version:
            raise ValueError("The displayed handoff version is no longer available")
        if action == "fill" and (not fields or not fields.keys() <= set(state.fields)):
            raise ValueError("Only the displayed query fields are accepted")
        self.service.live_command(self.task_id, version, action, fields=fields or None)


def _page(snapshot: LiveSnapshot, waiting: bool, error: str = "") -> bytes:
    title = escape(snapshot.title or "浏览器会话")
    status = "等待页面更新" if waiting else _LABELS.get(snapshot.status, "会话结束")
    refresh = '<meta http-equiv="refresh" content="1">' if waiting else ""
    if snapshot.png:
        encoded = base64.b64encode(snapshot.png).decode("ascii")
        image = f'<img src="data:image/png;base64,{encoded}" alt="隔离浏览器的页面截图">'
    else:
        image = '<div class="empty">当前暂无截图</div>'
    actions = ""
    if snapshot.actionable and not waiting:
        fields = "".join(
            f'<label>{escape(name)} <input type="text" name="field.{escape(name)}" maxlength="256" autocomplete="off"></label>'
            for name in snapshot.fields
        )
        apply = '<button name="action" value="fill">填写到原页面</button>' if fields else ""
        actions = (
            f'<form method="post" autocomplete="off"><input type="hidden" name="version" value="{snapshot.version}">'
            f'{fields}<div class="actions">{apply}<button name="action" value="view">刷新截图</button>'
            '<button class="primary" name="action" value="continue">交回浏览器</button>'
            '<button name="action" value="cancel">取消会话</button></div></form>'
        )
    message = f'<p role="alert">{escape(error)}</p>' if error else ""
    return (f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">{refresh}
    <title>DeepHeart 浏览器交回</title>
    <style>
    *{{box-sizing:border-box}} body{{margin:0;color:#1d2430;background:#f5f6f8;font:16px system-ui,sans-serif}}
    main{{max-width:1100px;margin:0 auto;padding:24px}} header,form{{background:#fff;padding:16px;border-radius:10px}}
    h1{{font-size:1.4rem;margin:4px 0 8px}} p{{margin:6px 0;overflow-wrap:anywhere}} .meta{{color:#4e5867}}
    figure{{margin:16px 0;border:1px solid #dbe1e8;background:#fff;border-radius:10px;overflow:hidden}}
    img{{display:block;width:100%;height:auto}} .empty{{padding:48px;text-align:center}}
    label{{display:inline-grid;gap:4px;margin:0 12px 12px 0}} input,button{{font:inherit;border:1px solid #8a97a8;border-radius:6px;padding:8px 12px}}
    button{{background:#fff;cursor:pointer}} .primary{{background:#183b6a;color:#fff;border-color:#183b6a}}
    .actions{{display:flex;gap:8px;flex-wrap:wrap}} [role=alert]{{color:#9c2727}}
    </style></head><body><main><header><h1>{title}</h1>
    <p class="meta">{escape(snapshot.source)}</p><p>{status} · 版本 {snapshot.version}</p>{message}</header>
    <figure>{image}</figure>{actions}</main></body></html>""").encode("utf-8")


def serve_local_view(port: LiveViewPort, on_ready: Callable[[str, float], None]) -> None:
    initial = port.snapshot()
    started = time.monotonic()
    wall_now = time.time()
    expires_at = initial.expires_at
    if initial.status != "awaiting_operator" or expires_at is None or not wall_now < expires_at:
        raise ValueError("An active browser handoff is required. Start it with web start --live.")
    # Keep the absolute cutoff and cap the local listener's lifetime at the initial remaining time.
    deadline = started + (expires_at - wall_now)
    path = "/" + secrets.token_urlsafe(32) + "/"
    terminal_at = None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _allowed(self) -> bool:
            return self.headers.get("Host") == authority and self.path.partition("?")[0] == path

        def _send(self, status: int, body: bytes = b"", *, location: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                             "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            if location is not None:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._allowed():
                self._send(404)
                return
            try:
                after = parse_qs(self.path.partition("?")[2], max_num_fields=1).get("after", [""])[0]
            except ValueError:
                self._send(400)
                return
            state = port.snapshot(screenshot=True)
            waiting = state.status == "running" or (state.actionable and after.isdigit() and len(after) <= 10
                                                    and state.version <= int(after))
            self._send(200, _page(state, waiting))

        def do_POST(self):
            if not self._allowed():
                self._send(404)
                return
            if self.headers.get("Origin") != f"http://{authority}":
                self._send(403)
                return
            try:
                if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    raise ValueError("Unexpected input")
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= _FORM_LIMIT:
                    raise ValueError("Unexpected input size")
                data = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True, max_num_fields=18)
                if any(len(values) != 1 for values in data.values()):
                    raise ValueError("Unexpected fields")
                version = int(data.pop("version")[0])
                action = data.pop("action")[0]
                if action not in _ACTIONS or any(not name.startswith("field.") for name in data):
                    raise ValueError("Unexpected action")
                fields = {name[6:]: value[0] for name, value in data.items() if value[0]} if action == "fill" else {}
                port.command(version, action, fields)
            except (KeyError, ValueError):
                state = port.snapshot(screenshot=True)
                self._send(409, _page(state, False, "操作未执行。请确认最新截图和可用字段。"))
                return
            self._send(303, location=path + "?" + urlencode({"after": version}))

    class LocalServer(HTTPServer):
        timeout = 0.25

        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(2)
            return connection, address

    with LocalServer(("127.0.0.1", 0), Handler) as server:
        authority = f"127.0.0.1:{server.server_port}"
        on_ready(f"http://{authority}{path}", expires_at)
        while True:
            now = time.monotonic()
            remaining = min(expires_at - time.time(), deadline - now)
            if terminal_at is not None:
                remaining = min(remaining, terminal_at - now)
            if remaining <= 0:
                break
            server.timeout = min(LocalServer.timeout, remaining)
            server.handle_request()
            if terminal_at is None and port.snapshot().status not in {"running", "awaiting_operator"}:
                terminal_at = time.monotonic() + 3
