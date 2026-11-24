import hashlib
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from pydantic import Field
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from deepheart.entrypoints.channels import LocalChannels
from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.memory.memory_harvest import harvest_authorized_artifacts
from deepheart.runtime.models.model_router import BudgetStore, ModelRouter, ModelSpec
from deepheart.runtime.storage.store import ArtifactStore
from deepheart.workflows.worker import CodingWorker, submit_coding_task

from test_assistance import _Scripted, call
from test_relay import FixtureRunner, _TEST
from test_workspace import git, repo


class LessonModel(BaseChatModel):
    texts: list[str] = Field(default_factory=list)

    @property
    def _llm_type(self):
        return "offline-langmem-fixture"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.texts.extend(str(message.content) for message in messages)
        result = AIMessage(content="", tool_calls=[{
            "name": "ReusableLesson", "id": "lesson-1", "args": {
                "text": "Check empty fields before persistence. token=OUTPUT_CANARY_SECRET",
            },
        }])
        return ChatResult(generations=[ChatGeneration(message=result)])


def test_langmem_extracts_only_selected_same_task_artifact_and_redacts_both_directions(tmp_path):
    artifacts = ArtifactStore(tmp_path / "relay.sqlite")
    selected = artifacts.put("task", "review.txt", "Add empty field handling. password=INPUT_CANARY_SECRET; maintainer@example.invalid.")
    other = artifacts.put("task", "raw.txt", "Unselected transcript ")
    report = {"task_id": "task", "space_id": "project", "status": "succeeded", "trace": [{"artifact_ids": [selected]}]}
    store = MemoryStore(tmp_path / "memory.sqlite")
    store.put_rule("validation-rule", "Maintain input validation", verifier="owner", source_ref="user-rule")
    spec = ModelSpec("offline", "offline", "fixture", "internal", "fast", frozenset({"tools"}), 100, 20, "0", "0")
    router = ModelRouter((spec,), BudgetStore(tmp_path / "models.sqlite"))
    model = LessonModel()
    with pytest.raises(PermissionError):
        harvest_authorized_artifacts(tmp_path, report, [other], router=router, model=model)
    ids = harvest_authorized_artifacts(tmp_path, report, [selected], router=router, model=model)
    assert len(ids) == 1
    assert any("[REDACTED]" in message for message in model.texts)
    assert all("INPUT_CANARY_SECRET" not in message and "maintainer@example.invalid" not in message for message in model.texts)
    assert harvest_authorized_artifacts(tmp_path, report, [selected], router=router, model=LessonModel()) == ids
    reader = MemoryPrincipal("later", "reviewer", "project")
    lesson = store.search(reader, "empty fields")[0]
    assert not lesson["verified"] and "OUTPUT_CANARY_SECRET" not in lesson["text"]
    assert lesson["source"]["reference"] == "artifacts:" + selected
    assert store.search(MemoryPrincipal("other", "reviewer", "elsewhere"), "empty fields") == []
    assert [record["text"] for record in store.get_rules(reader)] == ["Maintain input validation"]


def test_p3_harvest_requires_project_authority_and_replays_a_budgeted_receipt(tmp_path, repo, monkeypatch):
    state = tmp_path / "state"
    foreign = tmp_path / "foreign"
    git(tmp_path, "clone", "--local", str(repo), str(foreign))
    monkeypatch.delenv("DEEPHEART_MODEL_ROUTER_CONFIG", raising=False)
    calls = []
    note = "The approved warehouse pickup cutoff is sixteen thirty. password=DO_NOT_TRANSMIT_NOTE_SECRET"

    class CodingFixture(FixtureRunner):
        def code(self, prompt, worktree, **kwargs):
            result = super().code(prompt, worktree, **kwargs)
            (worktree / "raw-change.txt").write_text("RAW_PATCH_CANARY never included", encoding="utf-8")
            return result

        def test(self, worktree, test_command, inputs=None):
            result = super().test(worktree, test_command, inputs)
            return type(result)(result.returncode, "RAW_TEST_CANARY never included")

    def deliver(task, project):
        submit_coding_task(state, project, "RAW_REQUEST_CANARY with synthetic code task", _TEST,
                           task_id=task, priority=1, max_hops=6)
        result = CodingWorker(state, "code", CodingFixture).run_once()
        assert result.status == "completed"
        return result.result["trace"][-1]["artifact_ids"][-1]

    def light_worker():
        return CodingWorker(state, "light", lambda: pytest.fail("Reflection must not load coding tools"), pool="light")

    policy = tmp_path / "allow.json"
    policy.write_text(json.dumps({"projects": [{"root": str(repo)}]}), encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_AUTO_HARVEST_CONFIG", str(policy))
    deliver("no-budget", repo)
    worker = light_worker()
    skipped = worker.run_once()
    assert skipped.payload["thread"] == "queue:no-budget" and skipped.result["harvest"]["status"] == "budget_unconfigured"
    assert worker.queue.get("no-budget").status == "completed" and not calls

    approved = deliver("with-note", repo)
    deliver("metrics", repo)
    deliver("foreign", foreign)
    upload = tmp_path / "raw-upload.txt"
    upload.write_text("RAW_UPLOAD_CANARY never included", encoding="utf-8")
    upload_hash = hashlib.sha256(b"raw-upload.txt\0" + upload.read_bytes()).hexdigest()
    LocalChannels(state).submit_readonly("Review an untrusted upload", [upload], task_id="uploaded", memory_repo=repo)
    read_only_model = _Scripted(responses=[call("read_artifact", "read", artifact_id=upload_hash),
                                          call("finish_task", "finish", summary="Reviewed the upload", artifact_ids=[upload_hash])])
    upload_delivery = CodingWorker(state, "upload", lambda: pytest.fail("Read-only task"),
                                  assistant_model_factory=lambda: read_only_model, pool="light").run_once()
    assert upload_delivery.task_id == "uploaded" and upload_delivery.status == "completed"
    policy.write_text(json.dumps({"projects": [{"root": str(repo), "approved_notes": [
        {"task_id": "queue:with-note", "review_artifact_id": approved, "text": note},
        {"task_id": "queue:metrics", "review_artifact_id": "0" * 64, "text": "UNBOUND_NOTE_CANARY"},
    ]}]}), encoding="utf-8")
    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            prompt = json.dumps(body, ensure_ascii=False)
            message = ("The warehouse pickup cutoff is sixteen thirty." if "approved warehouse pickup cutoff" in prompt
                       else "Retest the same candidate tree before approval.")
            item = {"id": "fc_lesson", "type": "function_call", "name": "ReusableLesson", "call_id": "call_lesson",
                    "arguments": json.dumps({"text": message + " token=REDACT_MODEL_OUTPUT"}), "status": "completed"}
            data = json.dumps({"object": "response", "id": "resp_lesson", "status": "completed", "created_at": 1,
                               "model": body["model"], "output": [item], "parallel_tool_calls": False,
                               "usage": {"input_tokens": 12, "output_tokens": 6, "total_tokens": 18}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    models = tmp_path / "models.json"
    models.write_text(json.dumps({"billing": {"daily": "1"}, "models": [{
        "id": "local-fixed", "name": "local-fixed", "provider": "fixture", "protocol": "internal", "tier": "fast",
        "capabilities": ["tools", "structured"], "context_tokens": 32_768, "max_output_tokens": 256,
        "input_per_million": "1", "output_per_million": "1",
    }]}), encoding="utf-8")
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(models))
        monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "synthetic-controller-key")
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        model_service = Thread(target=server.serve_forever, daemon=True)
        model_service.start()
        try:
            completed = [light_worker().run_once() for _ in range(4)]
            by_source = {task.payload["thread"]: task for task in completed}
            assert all(task.status == "completed" and task.priority == 3 for task in completed)
            confirmed = by_source["queue:with-note"].result["harvest"]["candidates"]
            assert len(confirmed) == 1 and len(by_source["queue:metrics"].result["harvest"]["candidates"]) == 1
            assert "harvest" not in by_source["queue:foreign"].result
            assert "harvest" not in by_source["queue:uploaded"].result
            worker.queue.submit({"kind": "reflection", "thread": "queue:with-note"}, priority=3, pool="light")
            replayed = light_worker().run_once()
            assert replayed.result["harvest"]["candidates"] == confirmed and len(calls) == 2
        finally:
            server.shutdown()
            model_service.join()

    requests = json.dumps(calls)
    assert "final_test_exit_code" in requests and "previous_test_exit_code" in requests
    assert requests.count("approved warehouse pickup cutoff") == 1
    assert all(canary not in requests for canary in ("RAW_REQUEST_CANARY", "RAW_PATCH_CANARY", "RAW_TEST_CANARY", "RAW_UPLOAD_CANARY",
                                                      "UNBOUND_NOTE_CANARY", "DO_NOT_TRANSMIT_NOTE_SECRET"))
    store = MemoryStore(state / "memory.sqlite")
    candidates = store.search(MemoryPrincipal("later", "reviewer", store.space_for_repo(repo)), "pickup cutoff")
    assert len(candidates) == 1 and not candidates[0]["verified"]
    assert "REDACT_MODEL_OUTPUT" not in candidates[0]["text"] and ":note-sha256:" in candidates[0]["source"]["reference"]
    assert store.search(MemoryPrincipal("other", "reviewer", store.space_for_repo(foreign)), "pickup cutoff") == []
    with sqlite3.connect(state / "models.sqlite") as conn:
        assert conn.execute("SELECT status, count(*) FROM model_billing GROUP BY status").fetchall() == [("settled", 2)]
