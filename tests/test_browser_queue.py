import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.server import BaseHTTPRequestHandler
from threading import Event

import pytest
from langchain_core.messages import ToolMessage

from deepheart.capabilities.browser.browser import BrowserService
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.cli import main
from deepheart.runtime.errors import RelayError
from deepheart.runtime.sandbox import LinuxSandbox, SandboxLimits
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows.runtime_gc import collect_runtime
from deepheart.workflows.worker import CodingWorker

from test_assistance import _Scripted, call
from test_browser import _http, _native_tools


def test_browser_submission_only_authorizes_an_explicit_source(tmp_path, monkeypatch, capsys):
    def unexpected_dns(*args, **kwargs):
        pytest.fail("The front door must enqueue before doing DNS or loading a browser")

    monkeypatch.setattr("deepheart.capabilities.browser.browser.socket.getaddrinfo", unexpected_dns)
    state = tmp_path / "state"
    args = [
        "--state-dir", str(state), "request", "--task-id", "web", "--url", "https://docs.example.invalid/example",
        "--request", "Summarize this authorized page",
    ]
    assert main(args) == 0
    task = json.loads(capsys.readouterr().out)
    assert task["pool"] == "browser" and task["status"] == "queued"
    assert not (state / "web").exists()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == task
    with pytest.raises(TaskConflict):
        LocalChannels(state).submit_browser("https://other.example.invalid/", task["payload"]["request"], task_id="web")


@pytest.mark.skipif(os.name != "posix", reason="unix state-directory permission bits")
def test_browser_default_creates_private_controller_root_and_preserves_rejected_permissions(tmp_path):
    state = tmp_path / "state"
    BrowserService.from_environment(state)
    assert state.stat().st_mode & 0o777 == 0o700
    assert LocalChannels(state).submit_readonly("Queue still works").status == "queued"
    denied = tmp_path / "insecure"
    denied.mkdir(mode=0o755)
    denied.chmod(0o755)
    with pytest.raises(RelayError, match="mode 0700"):
        BrowserService.from_environment(denied)
    assert denied.stat().st_mode & 0o777 == 0o755


def test_native_queued_browser_releases_pool_resumes_by_version_and_hands_text_to_analyst(tmp_path, capsys):
    bwrap, driver, chromium = _native_tools()
    state = tmp_path / "state"
    channel = LocalChannels(state)
    observed = []

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            observed.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if self.path.startswith("/results"):
                page = "<title>Fixture results</title><p>Verified fixture evidence from the authorized page.</p>"
            elif self.path.startswith("/ordinary"):
                page = "<title>Other fixture</title><p>Independent browsing task.</p>"
            else:
                page = """<title>Fixture form</title><form action="/results" method="GET">
                           <input name="q" type="search"><button>Search</button></form>"""
            self.wfile.write(page.encode())

        def log_message(self, *_):
            pass

    def make_service():
        sandbox = LinuxSandbox(bwrap=bwrap, limits=SandboxLimits(memory_bytes=1536 * 1024**2, tasks=192))
        return BrowserService(state / "web", sandbox, driver, chromium)

    def no_coder():
        pytest.fail("The browser/analysis workflow never needs coding tools")

    channel.queue.submit({}, task_id="occupied-code", pool="code")
    code = channel.queue.claim("code-lease", pool="code")
    channel.submit_readonly("An independent analysis", task_id="occupied-light", priority=2)
    light_slot = channel.queue.claim("light-lease", pool="light")
    with _http(Fixture) as source:
        queued = channel.submit_browser(source + "/form", "Summarize the research", task_id="research", allow_loopback=True)
        browser_worker = CodingWorker(state, "browser-a", no_coder, pool="browser", browser_factory=make_service)
        paused = browser_worker.run_once()
        assert paused.task_id == queued.task_id
        assert paused.status == "paused"
        assert paused.pause_detail["kind"] == "browser_handoff"
        browser = paused.pause_detail["browser"]
        assert browser["status"] == "awaiting_operator"
        retained = tmp_path / "retained-browser.txt"
        assert main([
            "--state-dir", str(state), "web", "export", browser["task_id"], browser["text_artifact"],
            "--output", str(retained),
        ]) == 0
        capsys.readouterr()
        with pytest.raises(ValueError, match="matching queued task"):
            make_service().resume(browser["task_id"], browser["version"], skip_interaction=True)
        with pytest.raises(TaskConflict):
            channel.continue_browser(
                "research", pause_version=paused.pause_version,
                browser_version=browser["version"] + 1, fields={"q": "authorized"},
            )
        other = channel.submit_browser(source + "/ordinary", "A second browser task", task_id="another", allow_loopback=True, priority=2)
        transferred = browser_worker.run_once()
        assert transferred.task_id == other.task_id and transferred.pool == "light"
        assert all(not path.startswith("/results") for path in observed)
        assert main([
            "--state-dir", str(state), "browser-continue", "research", "--pause-version", str(paused.pause_version),
            "--browser-version", str(browser["version"]), "--field", "q=authorized",
        ]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "queued"
        restarted = CodingWorker(state, "browser-b", no_coder, pool="browser", browser_factory=make_service)
        analyzed_input = restarted.run_once()
        assert analyzed_input.pool == "light" and analyzed_input.status == "queued"
        assert analyzed_input.payload["browser_capture"]["url"] == source + "/results?q=authorized"
        assert sum(path.startswith("/results") for path in observed) == 1
        assert channel.queue.control(code).cancel_requested is False
        assert channel.queue.control(light_slot).cancel_requested is False
        profile = state / "web" / "profiles" / browser["task_id"]
        assert profile.is_dir()
        assert browser["task_id"] not in collect_runtime(
            state, retention_seconds=0, now=time.time() + 1,
        ).browser_profiles_removed
        assert profile.is_dir()

        supplied = analyzed_input.payload["snapshot_ids"][0]

        class Reader(_Scripted):
            def _generate(self, messages, *args, **kwargs):
                if self.i:
                    evidence = next(message for message in messages if isinstance(message, ToolMessage))
                    assert "Verified fixture evidence" in str(evidence.content)
                    assert "Independent browsing task" not in str(evidence.content)
                return super()._generate(messages, *args, **kwargs)

        model = Reader(responses=[
            call("read_artifact", "read", artifact_id=supplied),
            call("finish_task", "finish", summary="Verified from the browser snapshot.", artifact_ids=[supplied]),
        ])
        analysis = CodingWorker(state, "analysis", no_coder, lambda: model, pool="light").run_once()
        assert analysis.task_id == "research" and analysis.status == "completed"
        assert analysis.result["summary"] == "Verified from the browser snapshot."
        assert analysis.result["browser"]["task_id"] == browser["task_id"]
        collected = collect_runtime(state, retention_seconds=0, now=time.time() + 1)
        assert browser["task_id"] in collected.browser_profiles_removed
        assert collected.browser_artifacts_removed >= 1
        assert not profile.exists()
        store = make_service().artifacts
        assert store.read(browser["task_id"], browser["text_artifact"]).content == retained.read_bytes()
        assert b"Verified fixture evidence" in store.read(
            browser["task_id"], analysis.result["browser"]["text_artifact"],
        ).content


def test_native_browser_cancel_stops_running_capture_and_frees_slot(tmp_path):
    bwrap, driver, chromium = _native_tools()
    state = tmp_path / "state"
    channel = LocalChannels(state)
    dispatched = Event()
    release = Event()

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            dispatched.set()
            release.wait(12)
            with suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<p>Disposable waiting fixture</p>")

        def log_message(self, *_):
            pass

    def make_service():
        sandbox = LinuxSandbox(bwrap=bwrap, limits=SandboxLimits(memory_bytes=1536 * 1024**2, tasks=192))
        return BrowserService(state / "web", sandbox, driver, chromium)

    with _http(Fixture) as origin:
        channel.submit_browser(origin, "Read the slow source", task_id="slow", allow_loopback=True)
        worker = CodingWorker(state, "browser", lambda: None, pool="browser", browser_factory=make_service)
        with ThreadPoolExecutor() as threads:
            running = threads.submit(worker.run_once)
            try:
                assert dispatched.wait(10)
                channel.submit_browser(origin, "Second job", task_id="next", allow_loopback=True)
                assert channel.queue.claim("other-browser", pool="browser") is None
                assert channel.cancel("slow").cancel_requested
                assert running.result(timeout=8).status == "cancelled"
                assert channel.queue.claim("other-browser", pool="browser").task.task_id == "next"
            finally:
                release.set()
