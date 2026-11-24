import json
import os
import selectors
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from queue import Queue

import pytest

from deepheart.capabilities.browser.browser import AuthorizedOrigin, BrowserService
from deepheart.capabilities.browser.desktop_view import _runtime_root, collect_desktop_runtime
from deepheart.runtime.sandbox import LinuxSandbox, SandboxLimits, ToolBlockedError
from test_browser import _http, _native_tools


def test_desktop_requires_local_display_before_resolving_origin(tmp_path, monkeypatch):
    service = BrowserService(tmp_path, LinuxSandbox(), tmp_path, tmp_path / "chromium")
    monkeypatch.setattr(service, "_preflight", lambda: None)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(AuthorizedOrigin, "resolve", lambda *args, **kwargs: pytest.fail("origin resolved before preflight"))
    with pytest.raises(ToolBlockedError, match="local X11"):
        service.start("https://example.invalid/", desktop_seconds=60)


class _Page(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/verification":
            body = b'<p>Private verification placeholder</p><form><input type="password" /></form>'
        else:
            body = b"""
            <title>Local desktop fixture</title>
            <style>body{margin:0;background:#2b6da1;color:white}</style>
            <form><label>Query <input name="q" type="search"></label></form>
            <p id="status">Starting in the original document</p>
            <script>setTimeout(() => document.querySelector('#status').textContent = 'Ready in the original document', 25)</script>
            """
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


@pytest.fixture
def workstation(tmp_path, monkeypatch):
    client = os.getenv("DEEPHEART_TEST_XWININFO_BIN")
    if not client or not os.getenv("DEEPHEART_QA_PARENT_DISPLAY_SOCKET"):
        pytest.skip("requires a private X11 workstation and the native window inspection tool")
    bwrap, driver, chromium = _native_tools()
    monkeypatch.setenv("DEEPHEART_PARENT_X11_SOCKET", os.environ["DEEPHEART_QA_PARENT_DISPLAY_SOCKET"])
    sandbox = LinuxSandbox(bwrap=bwrap, limits=SandboxLimits(memory_bytes=1536 * 1024**2, tasks=192))
    service = BrowserService(tmp_path / "web", sandbox, driver, chromium)

    def windows() -> str:
        return subprocess.run(
            [client, "-root", "-tree"], check=True, capture_output=True, text=True, timeout=5,
        ).stdout

    return service, windows


@pytest.mark.parametrize(("action", "state"), [
    ("continue", "complete"), ("cancel", "canceled"), (None, "expired"),
])
def test_native_desktop_window_uses_live_version_and_closes(workstation, action, state):
    service, windows = workstation
    paused = Queue()
    with _http(_Page) as origin, ThreadPoolExecutor() as workers:
        result = workers.submit(service.start, origin, allow_loopback=True, desktop_seconds=8 if action is None else 30,
                                on_pause=paused.put)
        handoff = paused.get(timeout=20)
        task_id, version = handoff["task_id"], handoff["version"]
        title = f"DeepHeart {task_id[:8]}"
        assert title in windows()
        assert handoff["desktop"] is True
        assert "screenshot_artifact" not in handoff and "text_artifact" not in handoff
        assert not (service.state_dir / "profiles" / task_id).exists()
        if action:
            with pytest.raises(ValueError, match="no longer available"):
                service.live_command(task_id, version - 1, action)
            with pytest.raises(ValueError, match="local window"):
                service.live_command(task_id, version, "fill", fields={"q": "fixture"})
            service.live_command(task_id, version, action)
        outcome = result.result(timeout=25)
    assert outcome["status"] == state
    assert title not in windows()
    if action == "continue":
        artifact = service.artifacts.read(task_id, outcome["text_artifact"])
        assert b"Ready in the original document" in artifact.content
    assert "screenshot_artifact" not in outcome


def test_native_desktop_waits_for_the_operator_without_persisting_verification(workstation):
    service, windows = workstation
    with _http(_Page) as origin:
        outcome = service.start(origin + "/verification", allow_loopback=True, desktop_seconds=15)
    assert outcome["status"] == "awaiting_operator", outcome
    assert outcome["operator_action"] == "authentication_required"
    assert service.events(outcome["task_id"])[-1]["status"] == "awaiting_operator"
    assert all(key not in outcome for key in ("text_artifact", "screenshot_artifact", "title", "url"))
    assert not (service.state_dir / "profiles" / outcome["task_id"]).exists()
    assert "Private verification placeholder" not in json.dumps(outcome)
    assert f"DeepHeart {outcome['task_id'][:8]}" not in windows()
    canceled = service.live_command(outcome["task_id"], outcome["version"], "cancel")
    assert canceled["status"] == "canceled" and "was cancelled" in canceled["summary"]


def test_native_desktop_controller_death_expires_without_named_authorization(workstation):
    service, windows = workstation
    env = {
        **os.environ, "DEEPHEART_BWRAP_BIN": str(service.sandbox.bwrap),
        "DEEPHEART_PLAYWRIGHT_DIR": str(service.driver), "DEEPHEART_CHROMIUM_BIN": str(service.chromium),
    }
    with _http(_Page) as origin:
        process = subprocess.Popen(
            [sys.executable, "-m", "deepheart", "--state-dir", str(service.state_dir.parent), "web", "start",
             origin, "--allow-loopback", "--desktop", "12"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            with selectors.DefaultSelector() as output:
                output.register(process.stdout, selectors.EVENT_READ)
                assert output.select(timeout=20), "desktop CLI did not announce a handoff"
                handoff = json.loads(process.stdout.readline())
            assert handoff["status"] == "awaiting_operator"
            title = f"DeepHeart {handoff['task_id'][:8]}"
            assert title in windows()
            root = _runtime_root(create=False)
            folders = list(root.glob(f"window-{process.pid}-*"))
            assert len(folders) == 1 and not list(folders[0].rglob("*.auth"))
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
        expires = time.monotonic() + 25
        while title in windows() and time.monotonic() < expires:
            time.sleep(0.15)
        assert title not in windows()
        collect_desktop_runtime(now=handoff["expires_at"] + 21)
        assert not folders[0].exists()


def test_verified_socket_rejects_missing_regular_file_and_symlink(tmp_path, monkeypatch):
    import stat as stat_mod

    from deepheart.runtime.sandbox import verified_socket

    missing = tmp_path / "missing.sock"
    with pytest.raises(ToolBlockedError, match="unavailable"):
        verified_socket(missing, "display socket")

    regular = tmp_path / "regular.sock"
    regular.write_text("not a socket", encoding="utf-8")
    with pytest.raises(ToolBlockedError, match="Unix domain socket"):
        verified_socket(regular, "display socket")

    real_lstat = os.lstat

    def fake_lstat(path):
        result = real_lstat(path)
        if os.fspath(path) == os.fspath(regular):
            values = list(result)
            values[0] = stat_mod.S_IFLNK | 0o777
            return os.stat_result(values)
        return result

    monkeypatch.setattr(os, "lstat", fake_lstat)
    with pytest.raises(ToolBlockedError, match="non-symlink"):
        verified_socket(regular, "display socket")
