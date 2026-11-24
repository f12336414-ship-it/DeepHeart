import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue

import pytest
from langchain_core.messages import ToolMessage

from deepheart.capabilities.browser import attended
from deepheart.capabilities.browser.attended import serve_handoff
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.cli import main
from deepheart.runtime.contracts import DEEPSEEK_RESEARCH_URL
from deepheart.runtime.state import relay_thread
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows.runtime_gc import collect_runtime
from deepheart.workflows.worker import CodingWorker

from test_assistance import _Scripted, call


def _unexpected_service():
    pytest.fail("An attended handoff never initializes the automated browser or coding sandbox")


def _pause(state, task_id, *, login_only=False):
    channel = LocalChannels(state)
    channel.submit_browser(DEEPSEEK_RESEARCH_URL, "Analyze the selection", task_id=task_id, attended=True,
                           login_only=login_only)
    worker = CodingWorker(state, "browser", _unexpected_service, pool="browser", browser_factory=_unexpected_service)
    task = worker.run_once()
    assert task.status == "paused" and task.pause_detail["kind"] == "browser_attended"
    return channel, worker, task


def _post(code, operation, body, *, token=None, origin="chrome-extension://" + "a" * 32):
    _, port, pairing = code.split(":")
    connection = HTTPConnection("127.0.0.1", int(port), timeout=3)
    try:
        connection.request("POST", f"/deepheart-handoff/v1/{operation}", json.dumps(body), headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {token or pairing}", "Origin": origin,
        })
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required to run the extension fixture")
def test_cross_process_extension_selection_reaches_light_worker(tmp_path, capsys):
    state = tmp_path / "state"
    extension = tmp_path / "unpacked"
    assert main(["--state-dir", str(state), "web", "handoff-extension", "--output", str(extension)]) == 0
    assert Path(json.loads(capsys.readouterr().out)["output"]) == extension
    assert (extension / "review.html").is_file()
    assert main([
        "--state-dir", str(state), "request", "--attended-deepseek", "--task-id", "research", "--request", "Analyze the selection",
    ]) == 0
    submitted = json.loads(capsys.readouterr().out)
    assert submitted["pool"] == "browser" and submitted["status"] == "queued"
    channel, browser, paused = _pause(state, "research")
    competing = channel.submit_browser(DEEPSEEK_RESEARCH_URL, "Other request", attended=True)
    assert browser.run_once().task_id == competing.task_id
    assert not (state / "web").exists()
    assert main(["--state-dir", str(state), "resume", "research", "--pause-version", "1"]) == 1
    with subprocess.Popen([
        sys.executable, "-m", "deepheart", "--state-dir", str(state), "web", "handoff", "research",
        "--pause-version", str(paused.pause_version), "--timeout", "20",
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as server:
        try:
            pairing = json.loads(server.stdout.readline())["pairing_code"]
            subprocess.run([
                "node", str(Path(__file__).with_name("attended_extension_fixture.cjs")), str(extension),
            ], input=pairing, encoding="utf-8", check=True, timeout=12)
            stdout, stderr = server.communicate(timeout=5)
            assert not stderr
            assert json.loads(stdout)["status"] == "handed_back"
            assert server.returncode == 0
        finally:
            if server.poll() is None:
                server.kill()

    transferred = browser.run_once()
    assert transferred.status == "queued" and transferred.pool == "light"
    metadata = transferred.payload["browser_capture"]
    assert metadata["url"] == DEEPSEEK_RESEARCH_URL
    assert metadata["source"] == "operator_selected_text"
    supplied = transferred.payload["snapshot_ids"][0]
    assert metadata["text_artifact"] == supplied
    selected = "新对话 <b>原文</b>\n选择的文字"
    artifact = channel.stores.artifacts().read(relay_thread("research"), supplied)
    assert artifact.content.decode("utf-8") == selected

    class Reader(_Scripted):
        def _generate(self, messages, *args, **kwargs):
            if self.i:
                evidence = next(message for message in messages if isinstance(message, ToolMessage))
                assert json.loads(evidence.content)["text"] == selected
            return super()._generate(messages, *args, **kwargs)

    model = Reader(responses=[
        call("read_artifact", "read", artifact_id=supplied),
        call("finish_task", "finish", summary="Fixture text analyzed.", artifact_ids=[supplied]),
    ])
    completed = CodingWorker(state, "light", _unexpected_service, lambda: model, pool="light").run_once()
    assert completed.status == "completed"
    assert completed.result["summary"] == "Fixture text analyzed."
    assert completed.result["browser"] == metadata


def test_handoff_requires_live_version_token_tab_and_extension_origin(tmp_path):
    state = tmp_path / "state"
    channel, _, task = _pause(state, "checks")
    with pytest.raises(TaskConflict):
        serve_handoff(state, channel.stores, task.task_id, task.pause_version + 1, 2, lambda _: None)
    ready = Queue()
    with ThreadPoolExecutor() as executor:
        session = executor.submit(serve_handoff, state, channel.stores, task.task_id, task.pause_version, 10, ready.put)
        code = ready.get(timeout=3)["pairing_code"]
        assert _post(code, "pair", {"tab_id": 7}, origin=DEEPSEEK_RESEARCH_URL)[0] == 403
        assert _post(code, "pair", {"tab_id": 7}, token="wrong")[0] == 403
        status, receipt = _post(code, "pair", {"tab_id": 7})
        assert status == 200
        selection_token = receipt["selection_token"]
        body = {"tab_id": 7, "pause_version": task.pause_version, "text": "fixture"}
        assert _post(code, "opened", {"tab_id": 7, "pause_version": task.pause_version}, token=selection_token)[0] == 400
        assert _post(code, "confirm", body)[0] == 403
        assert _post(code, "confirm", body, token=selection_token, origin="chrome-extension://" + "b" * 32)[0] == 409
        assert _post(code, "confirm", {**body, "tab_id": 8}, token=selection_token)[0] == 409
        assert _post(code, "confirm", {**body, "pause_version": task.pause_version + 1}, token=selection_token)[0] == 409
        assert _post(code, "confirm", {**body, "text": "字" * 12_000}, token=selection_token)[0] == 400
        assert channel.cancel(task.task_id).status == "cancelled"
        assert session.result(timeout=3) == "ended"
        with pytest.raises(OSError):
            _post(code, "confirm", body, token=selection_token)
    assert not channel.stores.has_artifacts()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required to run the extension fixture")
@pytest.mark.parametrize("login_only", [False, True])
def test_cli_open_bootstraps_and_reports_bound_sign_in(tmp_path, monkeypatch, capsys, login_only):
    state = tmp_path / "state"
    base = ["--state-dir", str(state)]
    executable = tmp_path / "chrome-fixture"
    executable.touch()
    if login_only:
        assert main(base + ["request", "--attended-deepseek", "--login-only", "--task-id", "research",
                            "--request", "Analyze the selection"]) == 0
        assert json.loads(capsys.readouterr().out)["payload"]["login_only"] is True
    channel, browser, paused = _pause(state, "research", login_only=login_only)
    if login_only:
        assert main(base + ["web", "confirm-login", "research", "--pause-version", str(paused.pause_version)]) == 1
        assert "report opened" in capsys.readouterr().err
        assert channel.status("research") == paused
        assert channel.queue.login_confirmation("research", pause_version=paused.pause_version) is None
    native_popen = subprocess.Popen
    launches = []

    def start_fixture(argv, **kwargs):
        assert argv[1:4] == ["-I", "-m", "deepheart.capabilities.browser.attended_runtime"]
        assert Path(argv[6]) == executable
        profile = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--user-data-dir=")))
        extension = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--load-extension=")))
        assert profile.parent == extension.parent
        assert extension.parent.parent == state
        assert not profile.exists()
        assert (extension / "launch.json").is_file()
        assert "deepheart-v1:" not in " ".join(argv)
        assert not any("debugging" in arg for arg in argv)
        fixture = Path(__file__).with_name("attended_extension_fixture.cjs")
        launches.append(extension.parent)
        return native_popen([*argv[:6], "node", str(fixture), str(extension),
                             "--login-only" if login_only else "--automatic"], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", start_fixture)
    assert main([
        "--state-dir", str(state), "web", "handoff", "research", "--pause-version", str(paused.pause_version),
        "--timeout", "10", "--open", "--browser-executable", str(executable),
    ], stores=channel.stores) == 0
    output = capsys.readouterr()
    assert not output.err
    events = [json.loads(line) for line in output.out.splitlines()[:3]]
    assert [event["status"] for event in events] == ["starting", "paired", "opened"]
    assert events[-1]["url"] == "https://chat.deepseek.com/sign_in"
    assert "pairing_code" not in output.out and "deepheart-v1" not in output.out
    assert len(launches) == 1 and not launches[0].exists()
    assert main(base + ["events", "--task-id", "research"]) == 0
    durable = {event["kind"]: event for event in json.loads(capsys.readouterr().out)["events"]}
    assert durable["browser_opened"]["body"] == {"source": "browser_extension", "status": "opened", "pause_version": 1}
    assert durable["browser_paired"]["cursor"] < durable["browser_opened"]["cursor"]
    advanced = browser.run_once()
    if login_only:
        assert advanced.status == "completed" and advanced.pool == "browser"
        assert advanced.result["source"] == "operator_confirmation"
        assert advanced.result["opened_cursor"] < advanced.result["confirmation_cursor"]
        assert not channel.stores.has_artifacts()
        assert main(base + ["status", "research"]) == 0
        status = json.loads(capsys.readouterr().out)
        assert status["browser_opened"] == durable["browser_opened"]
        assert status["browser_login_confirmation"] == durable["browser_operator_confirmation"]
    else:
        assert advanced.pool == "light" and advanced.payload["snapshot_ids"]
        assert "browser_operator_confirmation" not in durable


def test_same_pause_accepts_separate_operator_statement_without_resuming_research(tmp_path, capsys):
    state = tmp_path / "state"
    base = ["--state-dir", str(state)]
    channel, worker, paused = _pause(state, "existing")
    command = base + ["web", "confirm-login", "existing", "--pause-version"]
    assert main(command + [str(paused.pause_version + 1)]) == 1
    assert "pause version" in capsys.readouterr().err
    assert main(command + [str(paused.pause_version)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["kind"] == "browser_operator_confirmation"
    assert receipt["body"] == {"source": "operator_confirmation", "operator_signed_in": True, "pause_version": 1}
    assert main(command + [str(paused.pause_version)]) == 0
    assert json.loads(capsys.readouterr().out) == receipt
    assert main(base + ["status", "existing"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["browser_login_confirmation"] == receipt and status["status"] == "paused"
    assert "browser_opened" not in status
    assert main(base + ["events", "--task-id", "existing"]) == 0
    events = json.loads(capsys.readouterr().out)["events"]
    assert [event for event in events if event["kind"] == receipt["kind"]] == [receipt]
    assert channel.status("existing") == paused
    assert worker.run_once() is None
    assert not channel.stores.has_artifacts()


def test_expiry_reopens_same_pause_with_a_new_code(tmp_path):
    state = tmp_path / "state"
    channel, _, task = _pause(state, "expires")
    ready = Queue()
    with ThreadPoolExecutor() as executor:
        session = executor.submit(serve_handoff, state, channel.stores, task.task_id, task.pause_version, 1, ready.put)
        code = ready.get(timeout=3)["pairing_code"]
        _, receipt = _post(code, "pair", {"tab_id": 7})
        assert session.result(timeout=3) == "expired"
        with pytest.raises(OSError):
            _post(code, "confirm", {"tab_id": 7, "pause_version": task.pause_version, "text": "late"},
                  token=receipt["selection_token"])
        resumed = executor.submit(serve_handoff, state, channel.stores, task.task_id, task.pause_version, 1, ready.put)
        new_code = ready.get(timeout=3)["pairing_code"]
        assert new_code != code
        assert _post(new_code, "pair", {"tab_id": 7}, token=code.split(":")[2])[0] == 403
        assert resumed.result(timeout=3) == "expired"
    assert channel.status(task.task_id) == task


def test_uncommitted_selection_can_be_collected_from_an_existing_pause(tmp_path):
    state = tmp_path / "state"
    channel, _, task = _pause(state, "interrupted")
    store = channel.stores.artifacts()
    thread = relay_thread(task.task_id)
    with store.stage_intake({thread: task.task_id}) as writer:
        orphan = writer.put(thread, "browser-research.txt", "interrupted before queue acceptance")
    collect_runtime(state, retention_seconds=0)
    with pytest.raises(KeyError):
        store.read(thread, orphan)
    assert channel.status(task.task_id).status == "paused"
