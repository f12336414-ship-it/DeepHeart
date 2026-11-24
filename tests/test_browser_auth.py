import json
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler
from uuid import uuid4

import pytest

from deepheart.capabilities.browser.browser import AuthorizedOrigin, BrowserService
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.cli import main
from deepheart.runtime.sandbox import LinuxSandbox, SandboxLimits
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows.worker import CodingWorker
from test_browser import _http, _native_tools

_BODY = "private-verification-body-fixture"
_TARGET = "private-redirect-callback-fixture"


def test_legacy_authentication_pause_is_redacted_and_never_resubmitted(tmp_path, monkeypatch):
    channel = LocalChannels(tmp_path)
    task = channel.submit_browser("https://example.invalid/start", "Read the fixture", task_id="old")
    browser_id = task.payload["browser_task_id"]
    service = BrowserService(tmp_path / "web", LinuxSandbox(), tmp_path, tmp_path / "chromium")
    target = AuthorizedOrigin("https://example.invalid/start", "https://example.invalid", "203.0.113.1", False)
    text = service.artifacts.put(browser_id, "research.txt", _BODY)
    legacy = {"reason": "authentication or verification", "title": _BODY, "text_artifact": text,
              "url": f"https://example.invalid/verify?nonce={_TARGET}", "form": None}
    profile = service.state_dir / "profiles" / browser_id
    profile.mkdir(parents=True)
    (profile / "view.png").write_bytes(b"obsolete fixture")
    with service.db.write() as db:
        db.execute("INSERT INTO browser_jobs VALUES (?, ?, 'awaiting_operator', 1, ?)",
                   (browser_id, json.dumps(asdict(target)), json.dumps(legacy)))
        db.execute("INSERT INTO browser_job_owners VALUES (?, ?)", (browser_id, task.task_id))
        service._event(db, browser_id, "awaiting_operator", 1, legacy)
    lease = channel.queue.claim("old-worker", pool="browser")
    paused = channel.queue.pause(lease, {
        "kind": "browser_handoff", "browser": {"task_id": browser_id, "version": 1, **legacy},
    })
    assert paused.pause_detail["kind"] == "browser_authentication"
    assert _BODY not in json.dumps(asdict(channel.status("old")))
    assert _TARGET not in json.dumps(asdict(channel.status("old")))
    with pytest.raises(TaskConflict, match="only be cancelled"):
        channel.continue_browser("old", pause_version=paused.pause_version, browser_version=1, skip_interaction=True)
    with pytest.raises(TaskConflict, match="only be cancelled"):
        channel.resume("old", pause_version=paused.pause_version)
    monkeypatch.setattr(service, "_preflight", lambda: pytest.fail("legacy pause never starts a browser"))
    with pytest.raises(ValueError, match="only be cancelled"):
        service.resume(browser_id, 1, skip_interaction=True, queue_owner="old")
    status = service.status(browser_id)
    assert status["version"] == 2 and status["operator_action"] == "authentication_required"
    assert not profile.exists()
    assert all(_TARGET not in json.dumps(event) and _BODY not in json.dumps(event) for event in service.events(browser_id))
    with pytest.raises(ValueError, match="cannot be exported"):
        service.retain_export(browser_id, text)
    assert service.artifacts.read(browser_id, text).content.decode() == _BODY  # Historical audit data remains.
    assert channel.cancel("old").status == "cancelled"
    assert service.status(browser_id)["status"] == "canceled"
    assert "was cancelled" in service.events(browser_id)[-1]["summary"]


def test_native_authentication_redirect_pauses_cli_and_queue_without_persisting_page(tmp_path, monkeypatch, capsys):
    bwrap, driver, chromium = _native_tools()
    monkeypatch.setenv("DEEPHEART_BWRAP_BIN", str(bwrap))
    monkeypatch.setenv("DEEPHEART_PLAYWRIGHT_DIR", str(driver))
    monkeypatch.setenv("DEEPHEART_CHROMIUM_BIN", str(chromium))
    state = tmp_path / "state"
    flags = ["--state-dir", str(state)]
    visits, external = [], []

    class Unrelated(BaseHTTPRequestHandler):
        def do_GET(self):
            external.append(self.path)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_):
            pass

    with _http(Unrelated) as unrelated:
        class Page(BaseHTTPRequestHandler):
            def do_GET(self):
                visits.append(self.path)
                if self.path in {"/manual", "/outside", "/cycle"}:
                    destination = {
                        "/manual": f"/verify?nonce={_TARGET}", "/outside": unrelated + "/must-not-fetch",
                        "/cycle": "/cycle",
                    }[self.path]
                    self.send_response(302)
                    self.send_header("Location", destination)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                text = _BODY + '<form><input autocomplete="one-time-code"></form>' if (
                    self.path.startswith("/verify")
                ) else "<p>Independent page remains available</p>"
                self.wfile.write(text.encode())

            def log_message(self, *_):
                pass

        with _http(Page) as origin:
            assert main([*flags, "web", "start", origin + "/manual", "--allow-loopback", "--live", "20"]) == 0
            direct = json.loads(capsys.readouterr().out)
            expected = {"task_id", "version", "status", "operator_action", "summary"}
            assert set(direct) == expected and direct["status"] == "awaiting_operator"
            assert main([*flags, "web", "resume", direct["task_id"], "--version", str(direct["version"]),
                         "--skip-interaction"]) == 1
            capsys.readouterr()
            assert main([*flags, "web", "cancel", direct["task_id"], "--version", str(direct["version"] - 1)]) == 1
            capsys.readouterr()
            assert main([*flags, "web", "cancel", direct["task_id"], "--version", str(direct["version"])]) == 0
            assert json.loads(capsys.readouterr().out)["status"] == "canceled"

            channel = LocalChannels(state)
            task = channel.submit_browser(origin + "/manual", "Read the fixture", task_id="auth", allow_loopback=True)
            worker = CodingWorker(state, "browser", lambda: pytest.fail("no agent"), pool="browser")
            waiting = worker.run_once()
            auth = waiting.pause_detail["browser"]
            assert waiting.status == "paused" and set(auth) == expected
            events = channel.events(task_id=task.task_id)
            assert events[-1].kind == "browser_authentication" and events[-1].body["browser_version"] == auth["version"]
            assert main([*flags, "browser-continue", task.task_id, "--pause-version", str(waiting.pause_version),
                         "--browser-version", str(auth["version"]), "--skip-interaction"]) == 1
            assert channel.status(task.task_id).status == "paused"
            capsys.readouterr()
            other = channel.submit_browser(origin + "/ordinary", "Another page", task_id="ordinary", allow_loopback=True)
            next_task = worker.run_once()
            assert next_task.task_id == other.task_id and next_task.pool == "light"
            assert main([*flags, "cancel", task.task_id]) == 0
            assert json.loads(capsys.readouterr().out)["status"] == "cancelled"
            service = BrowserService.from_environment(state)
            assert service.status(auth["task_id"])["status"] == "canceled"
            for snapshot in (direct, auth):
                identifier = snapshot["task_id"]
                assert not (state / "web" / "profiles" / identifier).exists()
                assert all("text_artifact" not in event and "screenshot_artifact" not in event
                           for event in service.events(identifier))
            for request in ("outside", "cycle"):
                failed = service.start(origin + f"/{request}", allow_loopback=True)
                assert failed["status"] == "failed"
    assert visits.count(f"/verify?nonce={_TARGET}") == 2
    assert visits.count("/cycle") == 1 and not external
    for db in state.rglob("*.sqlite*"):
        if db.is_file():
            assert _BODY.encode() not in db.read_bytes() and _TARGET.encode() not in db.read_bytes()


def test_events_redact_all_on_auth_and_gc_and_cancel_cleanup_handoff(tmp_path):
    from uuid import uuid4

    from deepheart.capabilities.browser.browser import BrowserService, _json, collect_browser_runtime
    from deepheart.entrypoints.channels import LocalChannels
    from deepheart.runtime.sandbox import LinuxSandbox
    from deepheart.runtime.state import private_state_directory

    state = tmp_path / "state"
    private_state_directory(state)
    service = BrowserService(state / "web", LinuxSandbox(), tmp_path, tmp_path / "chromium")
    job_id = str(uuid4())
    pin_id = "a" * 64
    service.artifacts.put(job_id, "research.txt", "sensitive text", artifact_id=pin_id)
    with service.db.write() as database:
        database.execute(
            "INSERT INTO browser_jobs VALUES (?, ?, 'awaiting_operator', 1, ?)",
            (job_id, _json({"url": "https://example.invalid/"}), _json({"reason": "authentication or verification", "text_artifact": pin_id, "url": "https://secret.invalid/"})),
        )
        database.execute("INSERT INTO browser_artifact_pins VALUES (?, ?)", (job_id, pin_id))
        database.execute(
            "INSERT INTO browser_events (job_id, value) VALUES (?, ?)",
            (job_id, _json({"status": "awaiting_operator", "version": 1, "timestamp": 1.0, "url": "https://early.invalid/", "text_artifact": pin_id})),
        )
    status = service.status(job_id)
    assert status["operator_action"] == "authentication_required"
    with service.db.connect() as database:
        assert database.execute("SELECT COUNT(*) FROM browser_artifact_pins WHERE job_id=?", (job_id,)).fetchone()[0] == 0
    events = service.events(job_id)
    assert events and all("text_artifact" not in e and "url" not in e for e in events)

    # Owned non-auth awaiting_operator job gets canceled on collect_expired when queue task is terminal.
    owned_job = str(uuid4())
    with service.db.write() as database:
        database.execute("INSERT INTO browser_jobs VALUES (?, ?, 'awaiting_operator', 1, ?)", (owned_job, _json({"url": "https://example.invalid/"}), _json({"url": "https://example.invalid/", "text_artifact": "b" * 64})))
        database.execute("INSERT INTO browser_job_owners VALUES (?, 'q-terminal')", (owned_job,))
        database.execute("INSERT INTO browser_events (job_id, value) VALUES (?, ?)", (owned_job, _json({"status": "awaiting_operator", "version": 1, "timestamp": 1.0})))
    collect_browser_runtime(state, older_than=2.0, queue_terminal=lambda tid: tid == "q-terminal")
    assert service.status(owned_job)["status"] == "canceled"

    # channels.cancel cancels a paused browser_handoff job too.
    channels = LocalChannels(state)
    handoff_job = str(uuid4())
    task = channels.submit_browser("https://example.com/", "Inspect form", task_id="handoff-task")
    with service.db.write() as database:
        database.execute("INSERT INTO browser_jobs VALUES (?, ?, 'awaiting_operator', 2, ?)", (handoff_job, _json({"url": "https://example.com/"}), _json({"reason": "form"})))
        database.execute("INSERT INTO browser_job_owners VALUES (?, ?)", (handoff_job, task.task_id))
    with channels.queue._db.write() as conn:
        conn.execute(
            "UPDATE tasks SET status='paused', pause_detail=? WHERE task_id=?",
            (_json({"kind": "browser_handoff", "browser": {"task_id": handoff_job, "version": 2}}), task.task_id),
        )
        conn.execute(
            "UPDATE tasks SET payload=? WHERE task_id=?",
            (_json({**task.payload, "browser_task_id": handoff_job}), task.task_id),
        )
    cancelled = channels.cancel(task.task_id)
    assert cancelled.status == "cancelled"
    assert service.status(handoff_job)["status"] == "canceled"
