import json

from fastbot.channels import LocalChannels
from fastbot.cli import main
from fastbot.planning import ControlDecision, RequestDecision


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


def test_default_intake_cancels_a_named_task_without_creating_new_work(tmp_path, capsys):
    state = tmp_path / "state"
    channel = LocalChannels(state)
    channel.submit_readonly("Review release files", task_id="fix-one")
    channel.submit_readonly("Check other files", task_id="other")
    channel.queue.submit({"kind": "reflection", "request": "private maintenance"}, task_id="internal")
    reply = RequestDecision(action="cancel", task_id="fix-one", instruction=None, role=None, plan=None)
    planner = _Planner(lambda _: reply, RequestDecision)
    args = ["--state-dir", str(state), "request", "--request", "叫停 fix-one"]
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
