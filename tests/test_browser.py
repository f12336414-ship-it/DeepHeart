import os
import json
import re
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from urllib.parse import parse_qs, urlsplit

import pytest

from deepheart.capabilities.browser.browser import AuthorizedOrigin, BrowserService
from deepheart.runtime.sandbox import LinuxSandbox, SandboxLimits, ToolBlockedError


def test_authorized_origin_is_pinned_and_private_destinations_are_rejected(monkeypatch):
    def dns(host, port, **_):
        address = "8.8.8.8" if host == "docs.example.test" else "192.168.1.42"
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    origin = AuthorizedOrigin.resolve("https://docs.example.test:443/topic?q=test")
    assert origin.origin == "https://docs.example.test"
    assert origin.address == "8.8.8.8"
    with pytest.raises(ValueError, match="non-public"):
        AuthorizedOrigin.resolve("https://internal.example.test")
    with pytest.raises(ValueError, match="HTTPS"):
        AuthorizedOrigin.resolve("http://127.0.0.1:8443")
    with pytest.raises(ValueError, match="credentials"):
        AuthorizedOrigin.resolve("https://user:some-password@docs.example.test")
    assert AuthorizedOrigin.resolve("http://127.0.0.1:8443", allow_loopback=True).local


def test_missing_sandbox_blocks_browser_before_any_network_lookup(tmp_path, monkeypatch):
    service = BrowserService(tmp_path, LinuxSandbox(bwrap=tmp_path / "missing"), tmp_path, tmp_path / "chromium")
    reached = False

    def dns(*_, **__):
        nonlocal reached
        reached = True
        return []

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    with pytest.raises(ToolBlockedError):
        service.start("https://browser.example.test")
    assert not reached


def test_operator_may_authorize_the_versioned_https_get_form():
    form = {"action": "https://docs.example.test/search", "fields": ["q"]}
    assert BrowserService._operator_input({"form": form}, {"q": "report"}) == {
        "form": form, "fields": {"q": "report"},
    }


@contextmanager
def _http(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=1)


def _native_tools():
    names = ("DEEPHEART_TEST_BWRAP_BIN", "DEEPHEART_TEST_PLAYWRIGHT_DIR", "DEEPHEART_TEST_CHROMIUM_BIN")
    configured = [os.getenv(name) for name in names]
    if sys.platform != "linux" or not all(configured):
        pytest.skip(f"native Playwright fixture needs {', '.join(names)}")
    return tuple(map(Path, configured))


def test_native_playwright_handoff_and_read_only_egress(tmp_path):
    bwrap, driver, chromium = _native_tools()
    observed = []
    wrong_origin = []
    interrupted_queries = []
    query_started = threading.Event()
    release_query = threading.Event()

    class Bystander(BaseHTTPRequestHandler):
        def do_GET(self):
            wrong_origin.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass

    with _http(Bystander) as unrelated:
        class Fixture(BaseHTTPRequestHandler):
            def do_POST(self):
                observed.append((self.command, self.path, self.headers.get("Cookie", "")))
                self.send_response(400)
                self.end_headers()

            def do_GET(self):
                cookie = self.headers.get("Cookie", "")
                request = urlsplit(self.path)
                observed.append((self.command, request.path, cookie))
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Set-Cookie", "session=fixture-session; Path=/; Max-Age=600; SameSite=Lax")
                self.end_headers()
                if request.path == "/results":
                    term = parse_qs(request.query).get("q", [""])[0]
                    if term == "interrupted-query":
                        interrupted_queries.append(term)
                        query_started.set()
                        release_query.wait(12)
                    response = f"<title>Result</title><p>Result for {term}. Session: {cookie}.</p>"
                else:
                    response = f"""
<title>Local fixture</title><p>Find the requested evidence.</p>
<form action="/results" method="GET"><label>Query <input name="q" type="search"></label><button>Search</button></form>
<img src="{unrelated}/should-never-load.png">
<script>fetch('/should-never-post', {{method: 'POST', body: 'blocked'}}).catch(() => {{}});</script>
"""
                self.wfile.write(response.encode())

            def log_message(self, *_):
                pass

        sandbox = LinuxSandbox(bwrap=bwrap, limits=SandboxLimits(memory_bytes=1536 * 1024**2, tasks=192))
        first_service = BrowserService(tmp_path, sandbox, driver, chromium)
        with _http(Fixture) as origin:
            first = first_service.start(origin, allow_loopback=True)
            assert first["status"] == "awaiting_operator", first
            assert first["form"] == {"action": f"{origin}/results", "fields": ["q"]}
            assert "Find the requested evidence." in first_service.artifacts.read(
                first["task_id"], first["text_artifact"],
            ).content.decode()
            assert first_service.artifacts.read(first["task_id"], first["screenshot_artifact"]).content.startswith(b"\x89PNG")
            assert all(path != "/results" for _, path, _ in observed)

            restarted = BrowserService(tmp_path, sandbox, driver, chromium)
            with pytest.raises(ValueError, match="ordinary text values"):
                restarted.resume(first["task_id"], first["version"], fields={"password": "disallowed"})
            result = restarted.resume(first["task_id"], first["version"], fields={"q": "report"})
            assert result["status"] == "complete", result
            assert result["url"] == f"{origin}/results?q=report"
            text = restarted.artifacts.read(first["task_id"], result["text_artifact"]).content.decode()
            assert "Result for report. Session: session=fixture-session." in text
            assert [event["status"] for event in restarted.events(first["task_id"])] == [
                "running", "awaiting_operator", "running", "complete",
            ]
            assert restarted.events(first["task_id"], after=restarted.events(first["task_id"])[-1]["seq"]) == []
            with pytest.raises(ValueError, match="no longer available"):
                restarted.resume(first["task_id"], first["version"], fields={"q": "report"})

            another = first_service.start(origin, allow_loopback=True)
            launch = """
import os
import sys
from pathlib import Path
from deepheart.capabilities.browser.browser import BrowserService
from deepheart.runtime.sandbox import LinuxSandbox, SandboxLimits

state, task, version = sys.argv[1:]
service = BrowserService(
    Path(state), LinuxSandbox(bwrap=Path(os.environ['DEEPHEART_TEST_BWRAP_BIN']),
                             limits=SandboxLimits(memory_bytes=1536 * 1024**2, tasks=192)),
    Path(os.environ['DEEPHEART_TEST_PLAYWRIGHT_DIR']), Path(os.environ['DEEPHEART_TEST_CHROMIUM_BIN']),
)
service.resume(task, int(version), fields={'q': 'interrupted-query'})
"""
            controller = subprocess.Popen([sys.executable, "-c", launch, str(tmp_path), another["task_id"], str(another["version"])])
            try:
                assert query_started.wait(12), "the local query must be dispatched before controller death"
                assert restarted.status(another["task_id"])["status"] == "running"
                controller.kill()
                controller.wait(timeout=3)
            finally:
                release_query.set()
                if controller.poll() is None:
                    controller.kill()
                    controller.wait(timeout=3)
            interrupted = restarted.status(another["task_id"])
            assert interrupted["status"] == "interrupted"
            with pytest.raises(ValueError, match="read-only mode"):
                restarted.resume(another["task_id"], interrupted["version"], fields={"q": "interrupted-query"})
            continued = restarted.resume(another["task_id"], interrupted["version"], skip_interaction=True)
            assert continued["status"] == "complete", continued
            assert interrupted_queries == ["interrupted-query"]
    assert not wrong_origin
    assert all(method == "GET" and not path.startswith("/should-never") for method, path, _ in observed)


def test_native_live_handoff_keeps_the_in_memory_page_and_releases_it_afterward(tmp_path, monkeypatch):
    bwrap, driver, chromium = _native_tools()
    monkeypatch.setenv("DEEPHEART_BWRAP_BIN", str(bwrap))
    monkeypatch.setenv("DEEPHEART_PLAYWRIGHT_DIR", str(driver))
    monkeypatch.setenv("DEEPHEART_CHROMIUM_BIN", str(chromium))
    visits = []

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            visits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"""
<title>Live fixture</title>
<p id="nonce"></p><p id="indicator"></p>
<form method="get" action="/results"><label>Query <input name="q" type="search"></label></form>
<script>
const nonce = crypto.randomUUID();
document.getElementById('nonce').textContent = 'Page nonce: ' + nonce;
document.querySelector('input').addEventListener('input', (e) => {
    document.querySelector('#indicator').textContent = 'Edited in place: ' + e.target.value;
    fetch('/should-not-send?value=' + encodeURIComponent(e.target.value)).catch(() => {});
});
</script>
""")

        def log_message(self, *_):
            pass

    def launch(origin, interval):
        service = BrowserService.from_environment(tmp_path)
        pauses, terminal = Queue(), Queue()

        def run():
            terminal.put(service.start(origin, allow_loopback=True, live_seconds=interval, on_pause=pauses.put))

        operator = threading.Thread(target=run, daemon=True)
        operator.start()
        return service, pauses, terminal, operator

    def cli_action(snapshot, flag, *values):
        action = subprocess.run([sys.executable, "-m", "deepheart", "--state-dir", str(tmp_path), "web", "live",
                                 snapshot["task_id"], "--version", str(snapshot["version"]), flag, *values],
                                capture_output=True, text=True, check=True, timeout=12)
        return json.loads(action.stdout)

    def text(service, snapshot):
        return service.artifacts.read(snapshot["task_id"], snapshot["text_artifact"]).content.decode()

    with _http(Fixture) as origin:
        service, pauses, terminal, session = launch(origin, 25)
        initial = pauses.get(timeout=10)
        assert initial["status"] == "awaiting_operator" and initial["live"]
        nonce = re.search(r"Page nonce: ([a-f0-9-]+)", text(service, initial))[1]
        assert cli_action(initial, "--view")["status"] == "queued"
        viewed = pauses.get(timeout=12)
        assert viewed["version"] == initial["version"] + 1
        assert viewed["screenshot_artifact"] and nonce in text(service, viewed)
        with pytest.raises(ValueError, match="version is no longer available"):
            service.live_command(initial["task_id"], initial["version"], "cancel")
        assert cli_action(viewed, "--field", "q=operator-edit")["status"] == "queued"
        edited = pauses.get(timeout=12)
        assert nonce in text(service, edited) and "Edited in place: operator-edit" in text(service, edited)
        assert cli_action(edited, "--continue")["status"] == "queued"
        complete = terminal.get(timeout=12)
        session.join(timeout=3)
        assert not session.is_alive() and complete["status"] == "complete"
        assert nonce in text(service, complete) and "Edited in place: operator-edit" in text(service, complete)
        assert visits.count("/") == 1 and "/results" not in visits
        assert not any(path.startswith("/should-not-send") for path in visits)

        _, pauses, terminal, session = launch(origin, 15)
        paused = pauses.get(timeout=10)
        assert cli_action(paused, "--cancel")["status"] == "queued"
        assert terminal.get(timeout=12)["status"] == "canceled"
        session.join(timeout=3)
        assert not session.is_alive()
        with pytest.raises(ValueError, match="version is no longer available"):
            service.live_command(paused["task_id"], paused["version"], "view")

        _, pauses, terminal, session = launch(origin, 3)
        expired = pauses.get(timeout=10)
        assert terminal.get(timeout=12)["status"] == "expired"
        session.join(timeout=3)
        assert not session.is_alive()
        with pytest.raises(ValueError, match="version is no longer available"):
            service.live_command(expired["task_id"], expired["version"], "view")


def test_validate_worker_payload_and_egress_closed_gateway(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from deepheart.capabilities.browser.browser import AuthorizedOrigin, _MAX_WORKER_TEXT_BYTES, _OriginGateway, _socket_gateway, _validate_worker_payload

    with pytest.raises(ValueError, match="unsupported fields"):
        _validate_worker_payload({"status": "complete", "url": "https://a.invalid", "title": "t", "text": "x", "extra": 1}, allow_terminal=True)
    with pytest.raises(ValueError, match="Unsupported browser status"):
        _validate_worker_payload({"status": "bogus"}, allow_terminal=True)
    with pytest.raises(ValueError, match="bounded string"):
        _validate_worker_payload({"status": "complete", "url": "https://a.invalid", "title": "t", "text": "x" * (_MAX_WORKER_TEXT_BYTES + 1)}, allow_terminal=True)
    with pytest.raises(ValueError, match="form descriptor"):
        _validate_worker_payload({"status": "awaiting_operator", "url": "https://a.invalid", "title": "t", "text": "ok", "form": {"action": "https://a.invalid", "fields": ["bad;field"]}}, allow_terminal=False)
    with pytest.raises(ValueError, match="operator action"):
        _validate_worker_payload({"status": "awaiting_operator", "operator_action": "authentication_required"}, allow_terminal=False)

    if sys.platform != "win32":
        import socket as socket_mod

        class OriginHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler) as server:
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                target = AuthorizedOrigin.resolve(f"http://127.0.0.1:{server.server_port}/", allow_loopback=True)
                closed = threading.Event()
                closed.set()
                with _socket_gateway("egress-test-", lambda sock: _OriginGateway(sock, target, closed), scratch=tmp_path) as sock_path:
                    with socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM) as conn:
                        conn.connect(str(sock_path))
                        conn.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
                        reply = conn.recv(1024)
                    assert b"403" in reply
            finally:
                server.shutdown()
                t.join(timeout=1)
