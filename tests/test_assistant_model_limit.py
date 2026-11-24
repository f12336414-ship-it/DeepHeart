import json
import os
import shutil
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from deepheart.capabilities.assistant import assistant_runtime
from deepheart.capabilities.assistant.assistant_runtime import AssistantJournal, _model_identity
from deepheart.workflows.engine import RelayEngine
from deepheart.runtime.models.model_router import ModelSpec
from deepheart.runtime.storage.store import EffectStore


@pytest.fixture
def four_models(tmp_path, monkeypatch):
    bwrap = os.getenv("DEEPHEART_TEST_BWRAP_BIN") or shutil.which("bwrap")
    if sys.platform != "linux" or os.getuid() == 0 or not bwrap or not Path("/usr/bin/systemctl").exists():
        pytest.skip("requires Linux bubblewrap and the user cgroup manager")
    monkeypatch.setenv("DEEPHEART_BWRAP_BIN", bwrap)
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "local-fixture")
    monkeypatch.setenv("DEEPHEART_ASSISTANT_TIMEOUT", "40")
    config = tmp_path / "models.json"
    models = [
        {"id": f"model-{i}", "name": f"model-{i}", "provider": "fixture", "protocol": "internal",
         "tier": "fast", "capabilities": ["tools", "structured"], "context_tokens": 32768,
         "max_output_tokens": 128, "input_per_million": "1", "output_per_million": "1", "priority": i}
        for i in range(1, 5)
    ]

    def write_models(selected):
        config.write_text(json.dumps({"models": selected, "billing": {"currency": "USD"}}), encoding="utf-8")

    write_models(models)
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(config))
    calls = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = request["model"]
            calls.append(model)
            if model != "model-4":
                self.send_error(429)
                return
            action = {"type": "function_call", "id": "fc_local", "name": "finish_task", "call_id": "call_local",
                      "arguments": '{"summary":"Local fictional report verified","artifact_ids":[]}', "status": "completed"}
            data = json.dumps({"object": "response", "id": "resp_local", "status": "completed", "created_at": 1,
                               "model": model, "output": [action], "parallel_tool_calls": False,
                               "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", endpoint)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        try:
            yield models, endpoint, calls, write_models
        finally:
            server.shutdown()
            worker.join()


def _journal(state, task):
    return AssistantJournal(EffectStore(state / "relay.sqlite"), state, task, json.dumps([task, 1, "assistance"]))


def _snapshot(journal):
    def unexpected(_):
        pytest.fail("The settings were not recorded by the assistant")

    return journal.effects.execute(journal.prefix + "settings", {}, unexpected)


def test_new_readonly_assistant_binds_at_most_three_models(tmp_path, four_models):
    models, _, calls, write_models = four_models
    state = tmp_path / "state"
    result = RelayEngine(state).start_assistance("Check a fictional report", task_id="bounded")
    assert calls == ["model-1", "model-2", "model-3"]
    assert result["status"] == "blocked"
    journal = _journal(state, "bounded")
    snapshot = _snapshot(journal)
    assert [model["id"] for model in snapshot["candidates"]] == calls
    with sqlite3.connect(state / "models.sqlite") as conn:
        assert conn.execute("SELECT status FROM model_billing ORDER BY rowid").fetchall() == [("released",)] * 3

    write_models(models[:3])
    resumed = RelayEngine(state).resume("bounded")
    assert resumed["status"] == "blocked" and "restore the originally authorized" not in resumed["summary"]
    assert calls == ["model-1", "model-2", "model-3"] and _snapshot(journal) == snapshot


def test_explicit_readonly_model_is_independent_of_the_automatic_limit(tmp_path, four_models):
    _, _, calls, _ = four_models
    state = tmp_path / "state"
    result = RelayEngine(state).start_assistance("Check a fictional report", task_id="explicit",
                                                model_overrides={"analyst": "model-4"})
    assert result["status"] == "succeeded" and calls == ["model-4"]
    assert [model["id"] for model in _snapshot(_journal(state, "explicit"))["candidates"]] == calls


def test_legacy_readonly_binding_replays_a_completed_fourth_model_call(tmp_path, monkeypatch, four_models):
    models, endpoint, calls, write_models = four_models
    state = tmp_path / "state"
    journal = _journal(state, "legacy")
    snapshot = {"model": "model-1", "model_id": "model-1", "max_tokens": 128, "endpoint": endpoint,
                "candidates": [_model_identity(ModelSpec(**model)) for model in models]}
    journal.effects.execute(journal.prefix + "settings", {}, lambda _: snapshot)

    fault = """
import os
from langchain_openai import ChatOpenAI
original_generate = ChatOpenAI._agenerate
async def stop_after_model(self, *args, **kwargs):
    await original_generate(self, *args, **kwargs)
    os._exit(38)
ChatOpenAI._agenerate = stop_after_model
"""
    bootstrap = assistant_runtime._BOOTSTRAP.replace("from deepheart.capabilities.assistant.assistant_runtime", fault + "\nfrom deepheart.capabilities.assistant.assistant_runtime")
    with monkeypatch.context() as patch:
        patch.setattr(assistant_runtime, "_BOOTSTRAP", bootstrap)
        interrupted = RelayEngine(state).start_assistance("Check a fictional report", task_id="legacy")
    assert interrupted["status"] == "blocked"
    assert calls == ["model-1", "model-2", "model-3", "model-4"]
    receipts = list(journal.effects.completed_operations(journal.prefix + "model/"))
    assert len(receipts) == 4 and sum("body" in reply for _, reply in receipts) == 1

    resumed = RelayEngine(state).resume("legacy")
    assert resumed["status"] == "succeeded" and calls == ["model-1", "model-2", "model-3", "model-4"]
    assert _snapshot(journal) == snapshot
    assert list(journal.effects.completed_operations(journal.prefix + "model/")) == receipts
    write_models(models[:3])
    assert RelayEngine(state).resume("legacy") == resumed
    assert calls == ["model-1", "model-2", "model-3", "model-4"]
