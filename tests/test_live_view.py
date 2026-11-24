import base64
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from queue import Queue
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from deepheart.capabilities.browser import live_view
from deepheart.capabilities.browser.browser import BrowserService
from deepheart.capabilities.browser.live_view import BrowserLiveView, LiveSnapshot, serve_local_view

from test_browser import _http, _native_tools


_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/f9sAAAAASUVORK5CYII=")
_OPERATOR = """
const {chromium} = require(process.argv[1]);
(async () => {
  const url = process.argv[3];
  const allowed = new URL(url).origin;
  const browser = await chromium.launch({executablePath: process.argv[2], headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run', '--no-proxy-server']});
  try {
    const page = await browser.newPage();
    await page.route('**/*', route => {
      const destination = new URL(route.request().url());
      return destination.origin === allowed ? route.continue() : route.abort();
    });
    await page.goto(url);
    await page.waitForFunction(() => document.querySelector('img').naturalWidth > 0);
    await page.locator('input[name="field.q"]').fill('ordinary query');
    const filled = page.waitForResponse(response => response.request().method() === 'POST');
    await page.locator('button[value=fill]').click();
    if ((await filled).status() !== 303) throw new Error('The browser did not accept the query edit');
    await page.waitForFunction(version => document.querySelector('input[name=version]')?.value === String(version),
      Number(process.argv[4]) + 1);
    const handedBack = page.waitForResponse(response => response.request().method() === 'POST');
    await page.locator('button[value=continue]').click();
    if ((await handedBack).status() !== 303) throw new Error('The browser did not accept the handback');
    await page.getByText('已交回', {exact:false}).waitFor();
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def _panel(port):
    ready = Queue()
    thread = threading.Thread(target=serve_local_view, args=(port, lambda url, expiry: ready.put(url)), daemon=True)
    thread.start()
    return ready.get(timeout=5), thread


def _post(opener, url, version, action, *, origin=None, **fields):
    authority = urlsplit(url).netloc
    data = urlencode({"version": version, "action": action, **fields}).encode()
    return opener.open(Request(url, data=data, headers={"Origin": origin or f"http://{authority}"}), timeout=3)


def test_operator_panel_requires_token_origin_version_and_query_fields(tmp_path):
    class Fixture:
        def __init__(self):
            self.version = 2
            self.status_name = "awaiting_operator"
            self.fields = ["q", "username"]
            self.calls = []
            self.artifacts = SimpleNamespace(read=lambda *args, **kwargs: SimpleNamespace(content=_PNG))

        def status(self, task_id):
            return {
                "status": self.status_name, "version": self.version, "live": True, "expires_at": deadline,
                "title": "<script>untrusted title</script>", "url": "https://example.invalid/fixture",
                "screenshot_artifact": "capture", "form": {"fields": self.fields},
            }

        def live_command(self, task_id, version, action, *, fields=None):
            self.calls.append((version, action, fields))
            if action == "fill":
                self.version += 1
            else:
                self.status_name = "canceled"

    deadline = time.time() + 15
    service = Fixture()
    url, thread = _panel(BrowserLiveView(service, "fixture"))
    opener = build_opener(ProxyHandler({}))
    authority = urlsplit(url).netloc
    with pytest.raises(HTTPError) as missing:
        opener.open(f"http://{authority}/", timeout=3)
    assert missing.value.code == 404
    with pytest.raises(HTTPError) as rebinding:
        opener.open(Request(url, headers={"Host": "attacker.invalid"}), timeout=3)
    assert rebinding.value.code == 404
    page = opener.open(url, timeout=3)
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    assert page.headers["Cache-Control"] == "no-store"
    content = page.read()
    assert b"data:image/png;base64," in content
    assert b"&lt;script&gt;untrusted title" in content
    assert b'name="field.q"' not in content and b'name="field.username"' not in content
    with pytest.raises(HTTPError) as sensitive:
        _post(opener, url, 2, "fill", **{"field.username": "fixture"})
    assert sensitive.value.code == 409
    service.fields = ["q"]
    assert b'name="field.q"' in opener.open(url, timeout=3).read()
    with pytest.raises(HTTPError) as cross_origin:
        _post(opener, url, 2, "cancel", origin="https://attacker.invalid")
    assert cross_origin.value.code == 403
    with pytest.raises(HTTPError) as stale:
        _post(opener, url, 1, "cancel")
    assert stale.value.code == 409
    assert service.calls == []
    assert _post(opener, url, 2, "fill", **{"field.q": "ordinary query"}).status == 200
    assert service.calls == [(2, "fill", {"q": "ordinary query"})]
    assert _post(opener, url, 3, "cancel").status == 200
    thread.join(timeout=5)
    assert not thread.is_alive()
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", urlsplit(url).port), timeout=1):
        pytest.fail("The local viewer still listens after the session ended")


@pytest.mark.parametrize(
    ("lifetime", "wall_change"), [(0.8, 0), (0.8, -60), (60, 120)],
    ids=["normal-clock", "wall-rollback", "wall-forward"],
)
def test_operator_listener_expires_without_an_action(monkeypatch, lifetime, wall_change):
    offset = 0
    monkeypatch.setattr(live_view, "time", SimpleNamespace(
        time=lambda: time.time() + offset, monotonic=time.monotonic,
    ))
    deadline = time.time() + lifetime
    port = SimpleNamespace(
        snapshot=lambda **kwargs: LiveSnapshot("awaiting_operator", 2, expires_at=deadline),
        command=lambda *args: pytest.fail("Snapshot-only use must never issue a browser command"),
    )
    url, thread = _panel(port)
    offset = wall_change
    thread.join(timeout=3)
    assert not thread.is_alive()
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", urlsplit(url).port), timeout=1):
        pytest.fail("The local viewer still listens after expiry")


def test_native_operator_panel_renders_and_controls_only_the_synthetic_browser(tmp_path, monkeypatch):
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
            self.wfile.write(b"""<title>Query fixture</title><p id="notice">Initial state</p>
                <form method="get" action="/results"><input type="search" name="q"></form>
                <script>document.querySelector('input').addEventListener('input', e => {
                  document.getElementById('notice').textContent = 'Edited in place: ' + e.target.value;
                  fetch('/blocked-while-paused').catch(() => {});
                });</script>""")

        def log_message(self, *_):
            pass

    with _http(Fixture) as source:
        service = BrowserService.from_environment(tmp_path)
        pauses, result = Queue(), Queue()
        worker = threading.Thread(
            target=lambda: result.put(service.start(source, allow_loopback=True, live_seconds=30, on_pause=pauses.put)),
            daemon=True,
        )
        worker.start()
        initial = pauses.get(timeout=12)
        assert initial["live"] and initial["status"] == "awaiting_operator"
        viewer = subprocess.Popen(
            [sys.executable, "-m", "deepheart", "--state-dir", str(tmp_path), "web", "view", initial["task_id"]],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            ready = Queue()
            threading.Thread(target=lambda: ready.put(viewer.stdout.readline()), daemon=True).start()
            url = json.loads(ready.get(timeout=7))["operator_url"]
            operator = subprocess.run(
                ["/usr/bin/node", "-e", _OPERATOR, str(driver), str(chromium), url, str(initial["version"])],
                env={"PATH": "/usr/bin:/bin", "LD_LIBRARY_PATH": str(chromium.parent)},
                capture_output=True, text=True, timeout=20,
            )
            assert operator.returncode == 0, operator.stderr
            assert viewer.wait(timeout=5) == 0
        finally:
            if viewer.poll() is None:
                viewer.terminate()
            viewer.communicate(timeout=5)
        final = result.get(timeout=10)
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert final["status"] == "complete"
        text = service.artifacts.read(final["task_id"], final["text_artifact"]).content
        assert b"Edited in place: ordinary query" in text
        assert visits.count("/") == 1
        assert "/results" not in visits and "/blocked-while-paused" not in visits
