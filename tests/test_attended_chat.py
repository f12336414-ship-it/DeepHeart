import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

import pytest

from fastbot import attended
from fastbot.browser import DEEPSEEK_RESEARCH_URL
from fastbot.channels import LocalChannels
from fastbot.cli import main
from fastbot.runtime_gc import collect_runtime
from fastbot.scheduler import TaskConflict
from fastbot.worker import CodingWorker, relay_thread

from test_attended_browser import _post, _unexpected_service


def _pause(state):
    channels = LocalChannels(state)
    options = {"task_id": "chat-check", "attended": True, "chat_check": True}
    submitted = channels.submit_browser(DEEPSEEK_RESEARCH_URL, "Label only", **options)
    assert channels.submit_browser(DEEPSEEK_RESEARCH_URL, "Label only", **options) == submitted
    assert re.fullmatch(r"FASTBOT-[0-9a-f]{16}", submitted.payload["chat_marker"])
    worker = CodingWorker(state, "browser", _unexpected_service, _unexpected_service,
                          pool="browser", browser_factory=_unexpected_service)
    paused = worker.run_once()
    assert paused.status == "paused" and paused.pause_version == 1
    return channels, worker, paused


def _mock_browser(monkeypatch, tmp_path):
    launches = Queue()

    @contextmanager
    def launch(state, executable, code, expires_at, cleanup_pending, *, chat_check):
        assert chat_check is True
        config = tmp_path / "launch.json"
        config.write_text("{}", encoding="utf-8")
        launches.put(code)
        yield SimpleNamespace(poll=lambda: None), config

    monkeypatch.setattr(attended, "_launch_browser", launch)
    return launches


def _pair(launches, tab_id=7):
    code = launches.get(timeout=4)
    status, paired = _post(code, "pair", {"tab_id": tab_id})
    assert status == 200
    assert paired["chat_check"] is True and paired["login_only"] is False
    token = paired["selection_token"]
    binding = {"tab_id": tab_id, "pause_version": paired["pause_version"]}
    return code, paired["chat_marker"], token, binding


def test_chat_check_only_uses_explicit_attended_mode(tmp_path, capsys):
    base = ["--state-dir", str(tmp_path / "state"), "request", "--request", "Label only"]
    assert main(base + ["--chat-check"]) == 1
    assert "requires --attended-deepseek" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(base + ["--attended-deepseek", "--chat-check", "--login-only"])
    assert main(base + ["--attended-deepseek", "--chat-check"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "queued" and output["payload"]["chat_check"] is True


def test_chat_check_binds_once_to_live_tab_and_completes_with_verified_artifact(tmp_path, monkeypatch):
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
        attended.serve_handoff(state, channels.stores, paused.task_id, paused.pause_version, 10, events.append)
    with pytest.raises(TaskConflict, match="paired browser tab"):
        channels.queue.resume(paused.task_id, {"kind": "browser_attended_selection", "pause_version": 1,
                                               "text_artifact": "a" * 64}, pause_version=1)
    with pytest.raises(TaskConflict, match="observed reply"):
        channels.queue.confirm_attended_login(paused.task_id, pause_version=1)

    with ThreadPoolExecutor() as executor:
        handoff = executor.submit(attended.serve_handoff, state, channels.stores, paused.task_id, 1, 10,
                                  events.append, browser_executable=tmp_path / "browser")
        code, marker, token, binding = _pair(launches)
        assert marker == paused.payload["chat_marker"]
        assert _post(code, "claim-chat", binding, token=token)[0] == 409
        assert _post(code, "opened", binding, token=token)[0] == 200
        reply = {**binding, "reply": marker}
        assert _post(code, "confirm-chat", reply, token=token)[0] == 409
        assert _post(code, "claim-chat", {**binding, "tab_id": 8}, token=token)[0] == 409
        assert _post(code, "claim-chat", {**binding, "pause_version": 2}, token=token)[0] == 409
        assert _post(code, "claim-chat", binding, token=token, origin="chrome-extension://" + "b" * 32)[0] == 409
        assert _post(code, "claim-chat", {**binding, "prompt": "replacement"}, token=token)[0] == 400
        assert _post(code, "claim-chat", binding, token=token) == (200, {"status": "claimed"})
        assert _post(code, "claim-chat", binding, token=token)[0] == 409
        assert channels.status(paused.task_id).status == "paused" and worker.run_once() is None
        assert _post(code, "confirm", {**binding, "text": marker}, token=token)[0] == 400
        assert _post(code, "confirm-chat", {**reply, "reply": marker + " "}, token=token)[0] == 400
        assert _post(code, "confirm-chat", reply, token=token) == (200, {"status": "confirmed"})
        assert handoff.result(timeout=4) == "chat_confirmed"

    assert [event["status"] for event in events] == ["starting", "paired", "opened", "chat_claimed"]
    task = worker.run_once()
    assert task.status == "completed" and task.pool == "browser"
    assert task.result["source"] == "attended_chat_reply" and task.result["reply"] == marker
    durable = {event.kind: event for event in channels.queue.events(task_id=task.task_id)}
    claim = durable["browser_chat_claimed"]
    reply_event = durable["browser_chat_reply"]
    assert durable["browser_opened"].cursor < claim.cursor < reply_event.cursor
    assert claim.body == {"source": "browser_extension", "status": "claimed", "pause_version": 1}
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
        original_code, marker, _, _ = _pair(launches)
        assert first.result(timeout=4) == "expired"
        second = serve(executor, LocalChannels(state), 1)
        code, same_marker, token, binding = _pair(launches)
        assert same_marker == marker and original_code != code
        assert _post(code, "opened", binding, token=token)[0] == 200
        assert _post(code, "claim-chat", binding, token=token)[0] == 200
        assert second.result(timeout=4) == "expired"
        with pytest.raises(TaskConflict, match="outcome is unknown"):
            serve(executor, LocalChannels(state), 10).result(timeout=4)
    assert channels.status(paused.task_id).status == "paused"
    assert not channels.stores.has_artifacts()


@pytest.mark.parametrize("chat_check", [False, True])
def test_chat_permissions_exist_only_in_explicit_temporary_launch(tmp_path, monkeypatch, chat_check):
    manual = attended.export_extension(tmp_path / "manual-extension")
    base_manifest = json.loads((manual / "manifest.json").read_text(encoding="utf-8"))
    assert base_manifest["host_permissions"] == ["http://127.0.0.1/*"]
    assert "alarms" not in base_manifest["permissions"]

    def inspect_launch(command, **kwargs):
        directory = Path(next(value.removeprefix("--load-extension=") for value in command
                              if value.startswith("--load-extension=")))
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        assert set(manifest["host_permissions"]) == (
            {"http://127.0.0.1/*", "https://chat.deepseek.com/*"} if chat_check else {"http://127.0.0.1/*"}
        )
        assert ("alarms" in manifest["permissions"]) is chat_check
        raise OSError("simulated launch failure")

    monkeypatch.setattr(attended.subprocess, "Popen", inspect_launch)
    with pytest.raises(OSError, match="simulated launch failure"):
        with attended._launch_browser(tmp_path / "state", tmp_path / "browser", "fixture", 10,
                                      pytest.fail, chat_check=chat_check):
            pytest.fail("The simulated launch should fail")
