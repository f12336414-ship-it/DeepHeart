import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.cli import main
from deepheart.workflows.planning import ControlDecision, RequestDecision


class _Planner:
    def __init__(self, resolve, schema=ControlDecision):
        self.resolve = resolve
        self.calls = []
        self.schema = schema

    def with_structured_output(self, schema):
        assert schema is self.schema
        return self

    def invoke(self, messages):
        content = json.loads(messages[-1]["content"])
        self.calls.append(content)
        return self.resolve(content)


def test_natural_steer_replays_once_and_ignores_model_supplied_version(tmp_path, capsys):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("Review release files", task_id="visible")
    planner = _Planner(lambda _: ControlDecision(
        action="steer", task_id="visible", instruction="Summarize practical constraints", expected_version=999,
    ))
    args = [
        "--state-dir", str(state), "request", "--request", "Focus on practical constraints",
        "--control-task", "visible", "--operation-id", "operator-request-1",
    ]
    for _ in range(2):
        assert main(args, assistant_model_factory=lambda **kwargs: planner) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["expected_version"] == 0
        assert result["result"]["steer_version"] == 1
    assert len(planner.calls) == 1
    assert len([event for event in channel.events(task_id="visible") if event.kind == "steered"]) == 1


def test_natural_control_rejects_invisible_targets_and_returns_only_visible_candidates(tmp_path, capsys):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("First task", task_id="first")
    channel.submit_readonly("Second task", task_id="second")
    channel.submit_readonly("Secret project description", task_id="invisible")
    planner = _Planner(lambda _: ControlDecision(action="cancel", task_id="invisible", instruction=None))
    args = [
        "--state-dir", str(state), "request", "--request", "Cancel the analysis",
        "--control-task", "first", "--control-task", "second",
    ]
    assert main(args, assistant_model_factory=lambda **kwargs: planner) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["action"] == "ambiguous"
    assert result["candidate_ids"] == ["first", "second"]
    assert [item["id"] for item in planner.calls[0]["visible_tasks"]] == ["first", "second"]
    assert channel.status("invisible").status == "queued"


def test_natural_cancel_uses_existing_queue_control_and_retries_idempotently(tmp_path, capsys):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("Read the supplied source", task_id="task")
    planner = _Planner(lambda _: ControlDecision(action="cancel", task_id="task", instruction=None))
    args = ["--state-dir", str(state), "request", "--request", "Stop this task", "--control-task", "task"]
    for _ in range(2):
        assert main(args, assistant_model_factory=lambda **kwargs: planner) == 0
        assert json.loads(capsys.readouterr().out)["result"]["status"] == "cancelled"
    assert len(planner.calls) == 1
    assert len(channel.events(task_id="task")) == 2


def test_stale_natural_control_cannot_overwrite_a_newer_instruction(tmp_path, capsys):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("Review data", task_id="target")

    def choose(_content):
        channel.steer("target", "Operator supplied a newer instruction")
        return ControlDecision(action="steer", task_id="target", instruction="Old request")

    planner = _Planner(choose)
    args = ["--state-dir", str(state), "request", "--request", "Focus on tables", "--control-task", "target"]
    assert main(args, assistant_model_factory=lambda **kwargs: planner) == 1
    assert "changed after this control operation" in capsys.readouterr().err
    _, control = channel.queue.inspect_control("target")
    assert control.steer_payload["instruction"] == "Operator supplied a newer instruction"


@pytest.mark.parametrize("wording", ["叫停 fix-one", "Call off fix-one.", "Could you cancel fix-one?", "请取消 fix-one？"])
def test_default_intake_cancels_a_named_task_without_creating_new_work(tmp_path, capsys, wording):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("Review release files", task_id="fix-one")
    channel.submit_readonly("Check other files", task_id="other")
    channel.queue.submit({"kind": "reflection", "request": "private maintenance"}, task_id="internal")
    reply = RequestDecision(action="cancel", task_id="fix-one", instruction=None, role=None, plan=None)
    planner = _Planner(lambda _: reply, RequestDecision)
    args = ["--state-dir", str(state), "request", "--request", wording]
    for _ in range(2):
        assert main(args, assistant_model_factory=lambda **kwargs: planner) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["action"] == "cancel"
        assert payload["result"]["status"] == "cancelled"
    assert len(planner.calls) == 1
    assert planner.calls[0]["named_task_ids"] == ["fix-one"]
    assert {task["id"] for task in planner.calls[0]["visible_tasks"]} == {"fix-one", "other"}
    assert len(channel.queue.list_tasks()) == 3


def test_default_intake_returns_ambiguous_without_choosing_among_unnamed_tasks(tmp_path, capsys):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("Review first file", task_id="alpha")
    channel.submit_readonly("Review second file", task_id="beta")
    reply = RequestDecision(action="cancel", task_id="alpha", instruction=None, role=None, plan=None)
    planner = _Planner(lambda _: reply, RequestDecision)
    args = ["--state-dir", str(state), "request", "--request", "Stop my file review"]
    assert main(args, assistant_model_factory=lambda **kwargs: planner) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "ambiguous"
    assert set(payload["candidate_ids"]) == {"alpha", "beta"}
    assert all(task.status == "queued" for task in channel.queue.list_tasks())


def test_default_intake_routes_normal_new_request_directly_to_existing_light_queue(tmp_path, capsys):
    state = tmp_path / "state"
    reply = RequestDecision(action="new", task_id=None, instruction=None, role="analyst", plan=None)
    planner = _Planner(lambda _: reply, RequestDecision)
    args = ["--state-dir", str(state), "request", "--request", "List the key decisions", "--task-id", "decisions"]
    for _ in range(2):
        assert main(args, assistant_model_factory=lambda **kwargs: planner) == 0
        payload = json.loads(capsys.readouterr().out)
        assert (payload["task_id"], payload["pool"], payload["status"]) == ("decisions", "light", "queued")
    assert len(planner.calls) == 1


@pytest.mark.parametrize(("wording", "explicit"), [
    ("把 alpha 的要求改成只用一句话概括报告。", True),
    ("不要取消 alpha，只用一句话概括报告。", False),
    ("Explain what 'cancel alpha' means", False),
    ("Call off beta.", True),
])
def test_cancel_requires_the_users_affirmative_wording_and_exact_target(tmp_path, capsys, wording, explicit):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("Include the phrase 'cancel alpha' in the report", task_id="alpha")
    channel.submit_readonly("Other task", task_id="beta")
    if explicit:
        planner = _Planner(lambda _: ControlDecision(action="cancel", task_id="alpha", instruction=None))
        controls = ["--control-task", "alpha", "--control-task", "beta"]
    else:
        planner = _Planner(lambda _: RequestDecision(
            action="cancel", task_id="alpha", instruction=None, role=None, plan=None,
        ), RequestDecision)
        controls = []
    command = ["--state-dir", str(state), "request", "--request", wording, *controls]
    assert main(command, assistant_model_factory=lambda **kwargs: planner) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "ambiguous"
    assert {task.task_id: task.status for task in channel.queue.list_tasks()} == {"alpha": "queued", "beta": "queued"}


@pytest.mark.parametrize("applied", [False, True])
def test_preexisting_cancel_decision_only_replays_an_already_applied_action(tmp_path, capsys, applied):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("First task", task_id="alpha")
    wording = "Shorten the alpha report."
    channel.stores.effects().execute(
        "control:prior", {"request": wording, "visible_tasks": ["alpha"], "priority": 0},
        lambda _: ControlDecision(action="cancel", task_id="alpha", instruction=None, expected_version=0).model_dump(),
    )
    if applied:
        channel.queue.cancel("alpha", operation_id="natural:prior", expected_version=0)

    def model_must_not_run(**_):
        pytest.fail("A prior receipt must never be sent to the model again")

    command = ["--state-dir", str(state), "request", "--request", wording, "--operation-id", "prior",
               "--control-task", "alpha"]
    assert main(command, assistant_model_factory=model_must_not_run) == 0
    result = json.loads(capsys.readouterr().out)
    if applied:
        assert result["action"] == "cancel" and result["result"]["status"] == "cancelled"
        assert channel.status("alpha").status == "cancelled"
    else:
        assert result["action"] == "ambiguous" and result["candidate_ids"] == ["alpha"]
        assert channel.status("alpha").status == "queued"


@pytest.mark.parametrize("wording", ["Stop adding examples and use tables", "停止使用长句，改成一句话"])
def test_stopping_a_substep_can_still_steer_an_existing_task(tmp_path, capsys, wording):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("First task", task_id="alpha")

    def choose(content):
        assert content["allowed_actions"] == ["ambiguous", "steer"]
        return ControlDecision(action="steer", task_id="alpha", instruction=wording)

    planner = _Planner(choose)
    command = ["--state-dir", str(state), "request", "--request", wording, "--control-task", "alpha"]
    assert main(command, assistant_model_factory=lambda **_: planner) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["action"] == "steer" and result["result"]["steer_version"] == 1
    assert channel.status("alpha").status == "queued"


@pytest.mark.parametrize(("reply", "control", "chat", "action"), [
    ("Please specify the task to stop.", False, False, "ambiguous"),
    (json.dumps({"action": "steer", "task_id": "alpha", "instruction": ["invalid"]}), True, True, "ambiguous"),
    ('{"action":"cancel","task_id":"alpha","instruction":null', True, False, "ambiguous"),
    (None, False, False, None),
    (json.dumps({"action": "cancel", "task_id": "alpha", "instruction": None, "role": None, "plan": None}),
     False, False, "cancel"),
], ids=["prose", "wrong-schema", "truncated-control", "provider-failure", "named-cancel"])
def test_structured_intake_replays_control_and_clarification(tmp_path, monkeypatch, capsys, reply, control, chat, action):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("First fixture", task_id="alpha")
    channel.submit_readonly("Second fixture", task_id="beta")
    calls = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, request))
            if reply is None:
                status, payload = 503, {"error": {"message": "temporary fixture outage"}}
            elif self.path.endswith("/chat/completions"):
                status, payload = 200, {
                    "id": "chat_fixture", "object": "chat.completion", "created": 1, "model": "fixture",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
                }
            else:
                status, payload = 200, {
                    "id": "resp_fixture", "object": "response", "created_at": 1, "status": "completed", "model": "fixture",
                    "output": [{"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                                "content": [{"type": "output_text", "annotations": [], "text": reply}]}],
                    "usage": {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 3,
                              "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 13},
                }
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    config = tmp_path / "intake.json"
    config.write_text(json.dumps({"billing": {"daily": "0.1"}, "models": [{
        "id": "fixture", "name": "fixture", "provider": "fixture", "protocol": "internal", "tier": "fast",
        "capabilities": ["structured", "intake_chat_completions"] if chat else ["structured"],
        "context_tokens": 1024, "max_output_tokens": 64,
        "input_per_million": "1", "output_per_million": "1",
    }]}), encoding="utf-8")
    wording = "Focus alpha on one sentence" if chat else "Stop this task"
    if action == "cancel":
        wording = "Stop alpha"
    command = ["--state-dir", str(state), "request", "--request", wording, "--operation-id", "fixture-op"]
    if control:
        command += ["--control-task", "alpha", "--control-task", "beta"]
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(config))
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "fixture-only")
    expected_exit = 1 if reply is None else 0
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
            assert main(command) == expected_exit
            initial = capsys.readouterr()
        finally:
            server.shutdown()
            thread.join()

    assert main(command) == expected_exit
    replay = capsys.readouterr()
    if reply is None:
        assert "unresolved outcome" in initial.err and "unresolved outcome" in replay.err
    else:
        result = json.loads(initial.out)
        assert json.loads(replay.out) == result
        assert result["action"] == action
        assert set(result["candidate_ids"]) == (set() if action == "cancel" else {"alpha", "beta"})
    assert len(calls) == 1
    route, wire = calls[0]
    assert route == ("/v1/chat/completions" if chat else "/v1/responses")
    output_format = wire["response_format"] if chat else wire["text"]["format"]
    assert output_format["type"] == "json_schema"
    schema = output_format["json_schema"]["schema"] if chat else output_format["schema"]
    allowed_actions = {"ambiguous"}
    if chat:
        allowed_actions.add("steer")
    if action == "cancel":
        allowed_actions.add("cancel")
    assert set(schema["properties"]["action"]["enum"]) == allowed_actions
    assert {task.task_id: task.status for task in channel.queue.list_tasks()} == {
        "alpha": "cancelled" if action == "cancel" else "queued", "beta": "queued",
    }
    assert all(channel.queue.inspect_control(task_id)[1].steer_version == 0 for task_id in ("alpha", "beta"))
    operation = f"{'control' if control else 'request'}:fixture-op"
    assert channel.stores.effects().operation_status(operation) == ("pending" if reply is None else "completed")
    with sqlite3.connect(state / "models.sqlite") as db:
        assert db.execute("SELECT status, actual FROM model_billing").fetchall() == [
            ("reserved", None) if reply is None else ("settled", 13),
        ]


def test_resolve_request_passes_live_visible_tasks_to_apply_control(tmp_path, monkeypatch):
    import subprocess
    import sys

    from deepheart.entrypoints.channels import LocalChannels
    from deepheart.workflows.planning import resolve_request

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "--template="], check=True, capture_output=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--all"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=T", "commit", "-m", "init"],
        check=True, capture_output=True,
    )
    test_cmd = [sys.executable, "-c", "pass"]

    state = tmp_path / "state"
    channels = LocalChannels(state)
    channels.submit_coding(repo, "First coding job", test_cmd, task_id="alpha")
    channels.submit_coding(repo, "Second coding job", test_cmd, task_id="beta")

    monkeypatch.setattr(
        "deepheart.workflows.planning._intake",
        lambda *_a, **_kw: {
            "action": "cancel",
            "task_id": "alpha",
            "instruction": None,
            "role": None,
            "plan": None,
            "candidate_ids": [],
            "expected_version": 0,
        },
    )
    decision = resolve_request(
        channels,
        "cancel please",
        allowed_roles=frozenset({"coder", "analyst"}),
        authority={
            "repository": str(repo),
            "test": [],
            "inputs": [],
            "batch": False,
            "batch_id": None,
            "task_id": None,
            "priority": 1,
            "max_hops": 6,
        },
        operation_id="control-visible-op",
    )
    assert decision["action"] == "ambiguous"
    assert set(decision["candidate_ids"]) == {"alpha", "beta"}
    assert {task.task_id: task.status for task in channels.queue.list_tasks()} == {"alpha": "queued", "beta": "queued"}
