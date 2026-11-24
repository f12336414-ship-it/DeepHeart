import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from deepheart.entrypoints.cli import main
from deepheart.runtime.models.client import configured_model
from deepheart.runtime.models.model_router import ModelRouter
from deepheart.scheduling.scheduler import queue_for
from deepheart.workflows.engine import RelayEngine
from test_relay import FixtureRunner, _TEST
from test_workspace import repo


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    def model(id, protocol, tier, capabilities=("tools", "structured")):
        return {"id": id, "name": f"wire-{id}", "provider": "local", "protocol": protocol,
                "tier": tier, "capabilities": capabilities, "context_tokens": 100, "max_output_tokens": 20,
                "input_per_million": "1", "output_per_million": "1"}

    path = tmp_path / "model-catalog.json"
    path.write_text(json.dumps({"billing": {"daily": "0.001"}, "models": [
        model("write", "codex", "workhorse"), model("write-override", "codex", "fast"),
        model("review", "claude", "reasoning"), model("review-other", "claude", "workhorse"),
        model("no-structure", "claude", "fast", ("tools",)),
        model("quick", "internal", "fast"), model("deep", "internal", "reasoning"),
    ]}), encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(path))
    monkeypatch.setenv("DEEPHEART_CODER_TOOL", "codex")
    monkeypatch.setenv("DEEPHEART_REVIEWER_TOOL", "claude")
    return path


def test_direct_cli_uses_pinned_card_default_and_explicit_wire_model(tmp_path, catalog, monkeypatch, capsys):
    requests = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request["model"])
            item = {"id": "fc_fixture", "type": "function_call", "name": "finish_task", "status": "completed",
                    "call_id": "call_fixture", "arguments": json.dumps({"summary": "Checked", "artifact_ids": []})}
            data = json.dumps({"id": "resp_fixture", "object": "response", "status": "completed", "created_at": 1,
                               "model": request["model"], "output": [item], "usage": {
                                   "input_tokens": 5, "output_tokens": 5, "total_tokens": 10,
                                   "input_tokens_details": {"cached_tokens": 0},
                                   "output_tokens_details": {"reasoning_tokens": 0},
                               }}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    state = tmp_path / "state"
    args = ["--state-dir", str(state)]
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "fixture")
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            local_adapter = lambda **options: configured_model(**options)
            assert main([*args, "assist", "--task-id", "default", "--request", "Check"],
                        assistant_model_factory=local_adapter) == 0
            assert main([*args, "assist", "--task-id", "explicit", "--request", "Check", "--model", "analyst=deep"],
                        assistant_model_factory=local_adapter) == 0
            assert main([*args, "assist", "--task-id", "explicit", "--request", "Check", "--model", "analyst=quick"],
                        assistant_model_factory=local_adapter) == 1
            assert "already exists" in capsys.readouterr().err

            prompt = tmp_path / "analyst.txt"
            prompt.write_text("Read-only fixture", encoding="utf-8")
            assert main([*args, "bot", "propose", "analyst", str(prompt), "--expected", "1", "--model-tier", "reasoning"]) == 0
            assert main([*args, "bot", "promote", "analyst", "2", "--expected", "1", "--evidence", "local fixture"]) == 0
            capsys.readouterr()
            assert main([*args, "assist", "--task-id", "v2-default", "--request", "Check"],
                        assistant_model_factory=local_adapter) == 0
            assert json.loads(capsys.readouterr().out)["trace"][0]["bot_version"] == 2

            config = json.loads(catalog.read_text(encoding="utf-8"))
            config["billing"]["daily"] = "0.000119"
            catalog.write_text(json.dumps(config), encoding="utf-8")
            assert main(["--state-dir", str(tmp_path / "limited"), "assist", "--request", "Check",
                         "--model", "analyst=deep"], assistant_model_factory=local_adapter) == 1
            assert "budget" in json.loads(capsys.readouterr().out)["summary"]
        finally:
            server.shutdown()
            server_thread.join()
    assert requests == ["wire-quick", "wire-deep", "wire-deep"]


def test_queued_coding_model_selection_survives_restarts_and_fails_closed(tmp_path, repo, catalog, monkeypatch, capsys):
    state = tmp_path / "state"
    base = ["--state-dir", str(state)]
    submit = [*base, "submit", "--task-id", "routed", "--repo", str(repo), "--request", "Correct the answer"]
    assert main([*submit, "--model", "coder=write-override", "--test", *_TEST]) == 0
    capsys.readouterr()

    class Runner(FixtureRunner):
        choices = []

        def code(self, *args, routing, **kwargs):
            self.choices.append(ModelRouter.from_environment(state / "models.sqlite").prepare(routing, protocol="codex").spec.id)
            return super().code(*args, **kwargs)

        def review(self, *args, routing, **kwargs):
            self.choices.append(ModelRouter.from_environment(state / "models.sqlite").prepare(routing, protocol="claude").spec.id)
            return super().review(*args, **kwargs)

    queue = queue_for(state)
    monkeypatch.delenv("DEEPHEART_MODEL_ROUTER_CONFIG")
    assert main([*submit, "--model", "coder=write-override", "--test", *_TEST]) == 0
    assert main([*submit, "--model", "coder=write", "--test", *_TEST]) == 1
    assert "different submission" in capsys.readouterr().err
    assert main([*base, "worker", "--once"], runner_factory=lambda _: Runner()) == 1
    assert queue.get("routed").status == "paused"
    assert not Runner.choices
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(catalog))
    assert main([*base, "resume", "routed"]) == 0
    assert main([*base, "worker", "--once"], runner_factory=lambda _: Runner()) == 0
    assert queue.get("routed").status == "completed"
    assert Runner.choices == ["write-override", "review", "write-override", "review"]
    assert RelayEngine(state).status("queue:routed")["status"] == "succeeded"


def test_mixed_batch_scopes_models_and_checks_repeated_submission(tmp_path, repo, catalog, monkeypatch, capsys):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"tasks": [
        {"key": "implement", "role": "coder", "request": "Implement"},
        {"key": "explain", "role": "analyst", "request": "Explain", "depends_on": ["implement"]},
    ]}), encoding="utf-8")
    state = tmp_path / "state"
    base = ["--state-dir", str(state), "submit-batch", "--plan", str(path), "--repo", str(repo)]
    assert main([*base, "--batch-id", "legacy", "--test", *_TEST]) == 0
    assert main([*base, "--batch-id", "legacy", "--model", "analyst=deep", "--test", *_TEST]) == 1
    capsys.readouterr()
    assert main([*base, "--batch-id", "new", "--model", "reviewer=review-other", "--model", "analyst=deep",
                 "--test", *_TEST]) == 0
    coding, analysis = queue_for(state).batch("new")
    assert coding.payload["model_overrides"] == {"reviewer": "review-other"}
    assert analysis.payload["model_overrides"] == {"analyst": "deep"}
    monkeypatch.delenv("DEEPHEART_MODEL_ROUTER_CONFIG")
    assert main([*base, "--batch-id", "new", "--model", "analyst=deep", "--model", "reviewer=review-other",
                 "--test", *_TEST]) == 0
    assert main([*base, "--batch-id", "new", "--model", "analyst=quick", "--model", "reviewer=review-other",
                 "--test", *_TEST]) == 1
    assert "different request or authority" in capsys.readouterr().err


@pytest.mark.parametrize("choice", ["analyst=unknown", "analyst=https://localhost/v1", "analyst=write", "analyst=",
                                    "reviewer=write", "reviewer=no-structure"])
def test_submission_rejects_invalid_model_and_protocol(tmp_path, repo, catalog, choice, capsys):
    state = tmp_path / "state"
    base = ["--state-dir", str(state)]
    command = (["submit-assist", "--request", "Check", "--model", choice] if choice.startswith("analyst=") else
               ["submit", "--repo", str(repo), "--request", "Check", "--model", choice, "--test", *_TEST])
    assert main([*base, *command]) == 1
    assert "model" in capsys.readouterr().err
    assert not queue_for(state).list_tasks()
