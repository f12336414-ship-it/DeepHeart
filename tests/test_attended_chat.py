import json
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

import pytest

from deepheart.capabilities.browser import attended
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.cli import main
from deepheart.runtime.contracts import DEEPSEEK_RESEARCH_URL
from deepheart.runtime.state import relay_thread
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows.runtime_gc import collect_runtime
from deepheart.workflows.worker import CodingWorker

from test_attended_browser import _unexpected_service


def _pause(state):
    channels = LocalChannels(state)
    options = {"task_id": "chat-check", "attended": True, "chat_check": True}
    submitted = channels.submit_browser(DEEPSEEK_RESEARCH_URL, "Label only", **options)
    assert channels.submit_browser(DEEPSEEK_RESEARCH_URL, "Label only", **options) == submitted
    assert re.fullmatch(r"DEEPHEART-[0-9a-f]{16}", submitted.payload["chat_marker"])
    worker = CodingWorker(state, "browser", _unexpected_service, _unexpected_service,
                          pool="browser", browser_factory=_unexpected_service)
    paused = worker.run_once()
    assert paused.status == "paused" and paused.pause_version == 1
    return channels, worker, paused


def _mock_browser(monkeypatch, tmp_path):
    launches = Queue()

    @contextmanager
    def launch(state, executable, expires_at, control, cleanup_pending):
        config = tmp_path / "launch.json"
        config.write_text("{}", encoding="utf-8")
        launches.put(control)
        yield SimpleNamespace(poll=lambda: None), config

    monkeypatch.setattr(attended, "_launch_chat_browser", launch)
    return launches


def _post(control, operation, body=None, *, token=None, origin=None):
    headers = {"Authorization": f"Bearer {token or control['token']}", "Content-Type": "application/json"}
    if origin is not None:
        headers["Origin"] = origin
    conn = HTTPConnection("127.0.0.1", control["port"], timeout=3)
    try:
        conn.request("POST", f"/deepheart-handoff/v1/{operation}",
                     json.dumps({"pause_version": control["pause_version"], **(body or {})}), headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def test_chat_check_only_uses_explicit_attended_mode(tmp_path, capsys):
    base = ["--state-dir", str(tmp_path / "state"), "request", "--request", "Label only"]
    assert main(base + ["--chat-check"]) == 1
    assert "requires --attended-deepseek" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(base + ["--attended-deepseek", "--chat-check", "--login-only"])
    assert main(base + ["--attended-deepseek", "--chat-check"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "queued" and output["payload"]["chat_check"] is True


def test_chat_check_binds_once_to_live_driver_and_completes_with_verified_artifact(tmp_path, monkeypatch):
    state = tmp_path / "state"
    channels, worker, paused = _pause(state)
    launches = _mock_browser(monkeypatch, tmp_path)
    events = []
    store = channels.stores.artifacts()
    resolve = store.resolve_intake

    def interrupted_cleanup(*args, **kwargs):
        if kwargs.get("keep"):
            raise OSError("transient artifact cleanup error")
        return resolve(*args, **kwargs)

    monkeypatch.setattr(store, "resolve_intake", interrupted_cleanup)
    with pytest.raises(TaskConflict, match="Use --open"):
        attended.serve_handoff(state, channels.stores, paused.task_id, 1, 10, events.append)
    with pytest.raises(TaskConflict, match="paired browser tab"):
        channels.queue.resume(paused.task_id, {"kind": "browser_attended_selection", "pause_version": 1,
                                               "text_artifact": "a" * 64}, pause_version=1)
    with pytest.raises(TaskConflict, match="observed reply"):
        channels.queue.confirm_attended_login(paused.task_id, pause_version=1)

    with ThreadPoolExecutor() as executor:
        handoff = executor.submit(attended.serve_handoff, state, channels.stores, paused.task_id, 1, 10,
                                  events.append, browser_executable=tmp_path / "browser")
        driver = launches.get(timeout=4)
        marker = driver["marker"]
        assert marker == paused.payload["chat_marker"]
        assert _post(driver, "opened")[0] == 409
        assert _post(driver, "ready", token="wrong")[0] == 403
        assert _post(driver, "ready", origin="chrome-extension://" + "a" * 32)[0] == 403
        assert _post(driver, "ready", {"pause_version": 2})[0] == 409
        assert _post(driver, "ready")[0] == 200
        assert _post(driver, "claim-chat")[0] == 409
        assert _post(driver, "opened")[0] == 200
        assert _post(driver, "confirm-chat", {"reply": marker})[0] == 409
        assert _post(driver, "progress", {"phase": "waiting_chat", "reason": "arbitrary page text"})[0] == 400
        assert _post(driver, "progress", {"phase": "waiting_chat", "reason": "composer_ready"})[0] == 200
        assert _post(driver, "claim-chat", {"prompt": "replacement"})[0] == 400
        assert _post(driver, "claim-chat") == (200, {"status": "claimed"})
        assert _post(driver, "claim-chat")[0] == 409
        assert _post(driver, "confirm-chat", {"reply": marker})[0] == 409
        assert _post(driver, "progress", {"phase": "chat_sent"})[0] == 200
        assert channels.status(paused.task_id).status == "paused" and worker.run_once() is None
        assert _post(driver, "confirm", {"text": marker})[0] == 403
        assert _post(driver, "confirm-chat", {"reply": marker + " "})[0] == 400
        assert _post(driver, "confirm-chat", {"reply": marker}) == (200, {"status": "confirmed"})
        assert handoff.result(timeout=4) == "chat_confirmed"

    assert [event["status"] for event in events] == [
        "starting", "paired", "opened", "waiting_login", "waiting_chat", "chat_claimed", "chat_sent",
    ]
    assert events[4]["reason"] == "composer_ready"
    task = worker.run_once()
    assert task.status == "completed" and task.pool == "browser"
    assert task.result["source"] == "attended_chat_reply" and task.result["reply"] == marker
    durable = {event.kind: event for event in channels.queue.events(task_id=task.task_id)}
    claim = durable["browser_chat_claimed"]
    reply_event = durable["browser_chat_reply"]
    assert durable["browser_opened"].body["source"] == "playwright"
    assert durable["browser_opened"].cursor < claim.cursor < reply_event.cursor
    assert claim.body == {"source": "playwright", "status": "claimed", "pause_version": 1}
    assert task.result["claim_cursor"] == claim.cursor and task.result["reply_cursor"] == reply_event.cursor
    assert "browser_operator_confirmation" not in durable
    collect_runtime(state, retention_seconds=0)
    artifact = store.read(relay_thread(task.task_id), task.result["reply_artifact"])
    assert artifact.filename == "deepseek-chat-reply.txt" and artifact.content == marker.encode("ascii")


def test_chat_check_can_reopen_before_claim_but_rejects_unknown_send_outcome_after_restart(tmp_path, monkeypatch):
    state = tmp_path / "state"
    channels, _, paused = _pause(state)
    launches = _mock_browser(monkeypatch, tmp_path)

    def serve(executor, channel, timeout):
        return executor.submit(attended.serve_handoff, state, channel.stores, paused.task_id, 1, timeout,
                               lambda _: None, browser_executable=tmp_path / "browser")

    with ThreadPoolExecutor() as executor:
        first = serve(executor, channels, 1)
        original = launches.get(timeout=4)
        assert first.result(timeout=4) == "expired"
        second = serve(executor, LocalChannels(state), 1)
        current = launches.get(timeout=4)
        assert original["marker"] == current["marker"] and original["token"] != current["token"]
        assert _post(current, "ready")[0] == 200
        assert _post(current, "opened")[0] == 200
        assert _post(current, "claim-chat")[0] == 200
        assert second.result(timeout=4) == "expired"
        with pytest.raises(TaskConflict, match="outcome is unknown"):
            serve(executor, LocalChannels(state), 10).result(timeout=4)
    assert channels.status(paused.task_id).status == "paused"
    assert not channels.stores.has_artifacts()


@pytest.mark.parametrize("scenario", [
    "reply", "existing", "echo", "draft", "challenge", "localized-placeholder", "english-placeholder", "shells",
    "official-search", "historical-editor", "existing-draft", "visible-history", "ambiguous", "missing",
])
def test_playwright_chat_check_via_cli(tmp_path, monkeypatch, capsys, scenario):
    driver = os.getenv("DEEPHEART_TEST_PLAYWRIGHT_DIR")
    chrome = os.getenv("DEEPHEART_TEST_CHROMIUM_BIN")
    if not driver or not chrome or not shutil.which("node"):
        pytest.skip("Set DEEPHEART_TEST_PLAYWRIGHT_DIR and DEEPHEART_TEST_CHROMIUM_BIN for the native Playwright fixture")
    fixture = tmp_path / "driver"
    fixture.mkdir()
    (fixture / "package.json").write_text('{"name":"playwright-core"}', encoding="utf-8")
    (fixture / "index.js").write_bytes(Path(__file__).with_name("attended_playwright_fixture.cjs").read_bytes())
    monkeypatch.setenv("DEEPHEART_PLAYWRIGHT_DIR", str(fixture))
    monkeypatch.setenv("DEEPHEART_TEST_CHAT_SCENARIO", scenario)
    state = tmp_path / "state"
    channels, worker, paused = _pause(state)
    result = main(["--state-dir", str(state), "web", "handoff", paused.task_id, "--pause-version", "1", "--open",
                   "--timeout", "8", "--browser-executable", chrome])
    stdout = capsys.readouterr().out
    for status in ("starting", "paired", "opened", "waiting_login", "waiting_chat"):
        assert f'"status": "{status}"' in stdout
    assert "pairing_code" not in stdout and "cleanup_pending" not in stdout
    assert all(content not in stdout for content in ("User draft", "Earlier unrelated message", "Hidden content"))
    stages = [json.loads(line) for line in stdout.splitlines() if '"status": "waiting_chat"' in line]
    reasons = [stage["reason"] for stage in stages]
    assert all(a != b for a, b in zip(reasons, reasons[1:]))
    assert not [path for path in state.glob("attended-browser-*") if path.name != "attended-browser-leases"]
    if scenario in {"reply", "existing", "localized-placeholder", "english-placeholder", "shells", "official-search"}:
        assert result == 0 and '"status": "chat_confirmed"' in stdout
        assert '"status": "chat_sent"' in stdout
        assert reasons[-1] == "composer_ready"
        if scenario == "existing":
            assert "existing_conversation" in reasons
        assert worker.run_once().result["reply"] == paused.payload["chat_marker"]
    else:
        assert result == 1 and '"status": "expired"' in stdout
        assert channels.status(paused.task_id).status == "paused"
        assert not channels.stores.has_artifacts()
        assert ('"status": "chat_claimed"' in stdout) == (scenario == "echo")
        assert reasons[-1] == {
            "echo": "composer_ready", "draft": "composer_has_draft", "existing-draft": "composer_has_draft",
            "challenge": "verification_visible", "historical-editor": "composer_missing", "missing": "composer_missing",
            "visible-history": "existing_conversation", "ambiguous": "composer_ambiguous",
        }[scenario]
