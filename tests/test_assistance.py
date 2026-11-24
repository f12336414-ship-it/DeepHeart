import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Thread

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from deepheart.capabilities.assistant.assistance import IntakeDecision, choose_role
from deepheart.runtime.errors import RelayError
from deepheart.runtime.models.client import configured_model
from deepheart.workflows.engine import RelayEngine
from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.capabilities.coding.runner import ToolBlockedError
from test_workspace import repo


class _Scripted(FakeMessagesListChatModel):
    seen_requests: list[str] = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, *args, **kwargs):
        self.seen_requests.extend(str(message.content) for message in messages if isinstance(message, HumanMessage))
        return super()._generate(messages, *args, **kwargs)


def call(tool_name, call_id, **args):
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": tool_name, "args": args}])


@pytest.mark.parametrize("max_hops", [1, 2])
def test_queued_readonly_steering_fences_a_completed_failure(tmp_path, max_hops):
    from deepheart.entrypoints.channels import LocalChannels
    from deepheart.runtime.state import relay_thread
    from deepheart.workflows.worker import CodingWorker

    channels = LocalChannels(tmp_path / "state")
    attachment = tmp_path / "hours.txt"
    attachment.write_text("Opening: 07:43\nClosing: 18:26", encoding="utf-8")
    queued = channels.submit_readonly("Find the opening time", [attachment], max_hops=max_hops)
    attachment_id, = queued.payload["snapshot_ids"]
    instruction = "Find the closing time and cite the attachment"

    class RedirectAfterReading(_Scripted):
        def _generate(self, messages, *args, **kwargs):
            if isinstance(messages[-1], ToolMessage):
                active, control = channels.queue.inspect_control(queued.task_id)
                assert active.status == "running" and control.steer_version == 0
                assert isinstance(messages[-1].content, str) and "18:26" in messages[-1].content
                assert channels.steer(queued.task_id, instruction).steer_version == 1
            return super()._generate(messages, *args, **kwargs)

    original = RedirectAfterReading(responses=[
        call("read_artifact", "opening-read", artifact_id=attachment_id),
        AIMessage(content="An unstructured answer to the old request"),
    ])
    redirected = _Scripted(responses=[
        call("read_artifact", "closing-read", artifact_id=attachment_id),
        call("finish_task", "closing-result", summary="18:26", artifact_ids=[attachment_id]),
    ])
    models = iter([original, redirected])
    def no_coder():
        pytest.fail("A read-only task must not load a coding tool")

    worker = CodingWorker(channels.state_dir, "light", no_coder, lambda: next(models), pool="light")
    result = worker.run_once()
    if max_hops == 1:
        assert result.status == "failed" and "exhausted the hop limit" in result.error
        assert redirected.seen_requests == []
        return

    assert result.status == "completed" and result.result["summary"] == "18:26"
    old, new = result.result["trace"]
    assert (old["outcome"], old["steer_version"], new["steer_version"]) == ("failure", 0, 1)
    assert new["artifact_ids"] == [attachment_id]
    assert json.loads(redirected.seen_requests[0])["user_steering"] == instruction
    assert RelayEngine(channels.state_dir).status(relay_thread(queued.task_id))["trace"] == [old, new]
    restarted = CodingWorker(channels.state_dir, "restarted", no_coder, pool="light")
    while restarted.run_once() is not None:
        pass
    assert channels.status(queued.task_id) == result


def test_read_only_relay_spawns_specialist_and_resumes_with_independent_context(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_bytes(b"Approved fixture evidence")
    artifact_id = hashlib.sha256(b"notes.txt\0" + source.read_bytes()).hexdigest()
    analyst = _Scripted(responses=[
        call("lookup_registry", "find", keyword="summary"),
        call("spawn_bot", "spawn", bot_id="aux-writer", duty="Summarize notes", instructions="Read and summarize notes"),
        call("handoff_bot", "handoff", to_bot_id="aux-writer", goal="Summarize notes",
             summary="Please summarize the authorized source", artifact_ids=[artifact_id]),
    ])
    writer = _Scripted(responses=[
        call("read_artifact", "read", artifact_id=artifact_id),
        call("finish_task", "finish", summary="Fixture evidence was found.", artifact_ids=[artifact_id]),
    ])
    state = tmp_path / "state"
    def no_coder():
        pytest.fail("A read-only task must not load a coding tool")

    initial = RelayEngine(state, no_coder, assistant_model_factory=lambda: analyst).start_assistance(
        "Summarize the evidence", [source], task_id="read-only", hops=1,
    )
    assert initial["status"] == "paused"
    assert initial["next_role"] == "aux-writer"
    assert not (state / "workspaces").exists()
    source.unlink()

    completed = RelayEngine(state, no_coder, assistant_model_factory=lambda: writer).resume("read-only")
    assert completed["status"] == "succeeded"
    assert completed["summary"] == "Fixture evidence was found."
    assert completed["trace"][-1]["artifact_ids"] == [artifact_id]
    assert completed["approved_tree"] is None
    assert len(set(writer.seen_requests)) == 1
    assert "Please summarize the authorized source" in writer.seen_requests[0]
    with pytest.raises(RelayError, match="no approved patch"):
        RelayEngine(state).approved_patch("read-only")


def test_finish_cannot_cite_unread_or_unauthorized_artifacts(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_bytes(b"Evidence")
    artifact_id = hashlib.sha256(b"notes.txt\0" + source.read_bytes()).hexdigest()
    model = _Scripted(responses=[
        call("finish_task", "finish", summary="I never read this", artifact_ids=[artifact_id]),
    ])
    report = RelayEngine(tmp_path / "state", assistant_model_factory=lambda: model).start_assistance(
        "Summarize the supplied evidence", [source],
    )
    assert report["status"] == "failed"
    assert "valid evidence" in report["summary"]


@pytest.mark.parametrize("native_delivery", [True, False])
def test_finish_requires_a_native_tool_call(tmp_path, native_delivery):
    source = tmp_path / "notice.txt"
    source.write_text("Reference code: 9A", encoding="utf-8")
    artifact_id = hashlib.sha256(b"notice.txt\0" + source.read_bytes()).hexdigest()
    arguments = {"summary": "9A", "artifact_ids": [artifact_id]}
    response = (call("finish_task", "finish", **arguments) if native_delivery else
                AIMessage(content=f"finish_task\n{json.dumps(arguments)}"))
    model = _Scripted(responses=[call("read_artifact", "read", artifact_id=artifact_id), response])
    report = RelayEngine(tmp_path / "state", assistant_model_factory=lambda: model).start_assistance(
        "What is the reference code?", [source],
    )

    if native_delivery:
        assert report["status"] == "succeeded" and report["summary"] == "9A"
        assert report["trace"][-1]["artifact_ids"] == [artifact_id]
    else:
        assert report["status"] == "failed" and "structured delivery" in report["summary"]


def test_intake_role_cannot_expand_authority():
    class Fixture:
        def with_structured_output(self, schema):
            assert schema is IntakeDecision
            return self

        def invoke(self, messages):
            return IntakeDecision(role="coder", focus="attempted escalation")

    with pytest.raises(ToolBlockedError, match="outside"):
        choose_role("Read this authorized file", allowed=frozenset({"analyst"}), model=Fixture())


def test_factory_uses_explicit_config_without_calling_provider(monkeypatch):
    monkeypatch.setenv("DEEPHEART_ASSISTANT_MODEL", "synthetic-model")
    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", "http://127.0.0.1:54821/v1")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "synthetic-only")
    model = configured_model()
    assert model.model_name == "synthetic-model"


def test_default_assistant_fails_closed_before_opening_a_model_channel(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPHEART_BWRAP_BIN", str(tmp_path / "missing-bwrap"))
    monkeypatch.setenv("DEEPHEART_ASSISTANT_MODEL", "fixture-model")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "controller-only-fixture")
    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    result = RelayEngine(tmp_path / "state").start_assistance("Investigate local evidence")
    assert result["status"] == "blocked"
    assert any(text in result["summary"] for text in ("Linux", "bubblewrap", "bwrap"))


def test_assistant_scope_binds_state_root_and_operation(tmp_path):
    from deepheart.runtime.sandbox import LinuxSandbox

    identity = "a" * 64
    first = tmp_path / "first-instance" / "assistant-checkpoints" / identity
    second = tmp_path / "other-instance" / "assistant-checkpoints" / identity
    assert LinuxSandbox._assistant_unit(first) != LinuxSandbox._assistant_unit(second)
    assert LinuxSandbox._assistant_unit(first) == LinuxSandbox._assistant_unit(first.parent / "." / identity)


@pytest.mark.parametrize("interruption", [
    "none", "terminal", "read", "model-receipt", "lost-model", "admission-fallback", "pinned-rate-limit",
    "legacy-tool-choice-added", "legacy-tool-choice-declared",
])
def test_native_assistant_uses_only_scoped_mcp_and_model_sockets(tmp_path, monkeypatch, repo, interruption):
    bwrap = os.getenv("DEEPHEART_TEST_BWRAP_BIN") or shutil.which("bwrap")
    if sys.platform != "linux" or os.getuid() == 0 or not bwrap or not Path("/usr/bin/systemctl").exists():
        pytest.skip("requires native Linux bubblewrap and the user cgroup manager")
    monkeypatch.setenv("DEEPHEART_BWRAP_BIN", bwrap)
    monkeypatch.setenv("DEEPHEART_ASSISTANT_MODEL", "fixture-model")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "controller-only-fixture")
    monkeypatch.setenv("DEEPHEART_ASSISTANT_TIMEOUT", "40")
    routing = tmp_path / "models.json"
    require_tool_choice = interruption == "model-receipt"
    legacy_tool_choice = interruption in {"legacy-tool-choice-added", "legacy-tool-choice-declared"}
    primary = {
        "id": "fixture-metered", "name": "fixture-model", "provider": "fixture", "protocol": "internal",
        "tier": "workhorse", "capabilities": ["text", "tools"], "context_tokens": 32_768, "max_output_tokens": 256,
        "input_per_million": "1", "output_per_million": "1",
    }
    models = [primary, {**primary, "id": "alternate", "name": "fixture-alternate", "max_output_tokens": 128,
                        "provider": "alternate-fixture", "priority": 2, "capabilities": ["text", "tools"]}]
    if require_tool_choice or interruption in {"admission-fallback", "legacy-tool-choice-declared"}:
        primary["capabilities"].append("tool_choice")
    if require_tool_choice:
        models[1]["capabilities"].append("tool_choice")
    routing.write_text(json.dumps({"billing": {"daily": "1"}, "models": models}), encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(routing))
    from deepheart.capabilities.assistant import assistant_runtime

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    secret = state / "synthetic-controller-only-file.txt"
    secret.write_text("Only on the controller", encoding="utf-8")
    memory = MemoryStore(state / "memory.sqlite")
    memory.put_rule("approved", "Synthetic authorized rule", scope="space", space_id=memory.space_for_repo(repo),
                    verifier="fixture", source_ref="fixture")
    memory.put_rule("excluded", "Synthetic unauthorized rule", scope="space", space_id="foreign-space",
                    verifier="fixture", source_ref="fixture")
    attachment = tmp_path / "approved.txt"
    attachment.write_text("Approved local fixture evidence", encoding="utf-8")
    identifier = hashlib.sha256(b"approved.txt\0" + attachment.read_bytes()).hexdigest()
    calls = []
    sandbox_results = []
    authorized_reads = []
    rate_limited = interruption in {"admission-fallback", "pinned-rate-limit"}
    run = assistant_runtime.LinuxSandbox.run
    read = assistant_runtime.ArtifactStore.read

    def observe(sandbox, *args, **kwargs):
        result = run(sandbox, *args, **kwargs)
        sandbox_results.append(result)
        return result

    monkeypatch.setattr(assistant_runtime.LinuxSandbox, "run", observe)

    def read_artifact(store, task_id, artifact_id, **kwargs):
        if artifact_id == identifier:
            authorized_reads.append(task_id)
        return read(store, task_id, artifact_id, **kwargs)

    monkeypatch.setattr(assistant_runtime.ArtifactStore, "read", read_artifact)

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            index = len(calls)
            calls.append((self.path, self.headers["Authorization"], body))
            if rate_limited and body["model"] == "fixture-model":
                self.send_error(429)
                return
            if rate_limited:
                index -= 1
                if index == 0:
                    with sqlite3.connect(state / "relay.sqlite") as conn:
                        recorded = conn.execute("SELECT result FROM effects WHERE status = 'completed'").fetchall()
                    assert any(json.loads(row[0]).get("admission_rejected") is True for row in recorded
                               if isinstance(json.loads(row[0]), dict))
                    with sqlite3.connect(state / "models.sqlite") as conn:
                        assert conn.execute("SELECT count(*) FROM model_billing WHERE status = 'released'").fetchone()[0] == 1
            if interruption == "lost-model" and index == 1:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            tool_name, arguments = [
                ("read_artifact", {"artifact_id": "outside-the-baton"}),
                ("read_artifact", {"artifact_id": identifier}),
                ("memory_get_rules", {}),
                ("finish_task", {"summary": "Approved fixture was read inside the isolated hop.", "artifact_ids": [identifier]}),
            ][index]
            item = {"id": f"fc_fixture_{index}", "type": "function_call", "name": tool_name,
                    "call_id": f"call_fixture_{index}", "arguments": json.dumps(arguments), "status": "completed"}
            data = json.dumps({"id": f"resp_fixture_{index}", "status": "completed", "object": "response",
                               "created_at": 1, "model": body["model"], "output": [item],
                               "parallel_tool_calls": False, "tools": [], "tool_choice": "auto",
                               "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20,
                                         "input_tokens_details": {"cached_tokens": 0},
                                         "output_tokens_details": {"reasoning_tokens": 0}}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        port = server.server_address[1]
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{port}/v1")
        # Exercise the same process which runs the production DeepAgents hop.
        # Even an injected Python probe cannot open the controller file or socket.
        proof = f"""
import os
import socket
assert 'DEEPHEART_MODEL_API_KEY' not in os.environ
assert not os.path.exists({str(secret)!r})
assert not os.path.exists('/mnt/d/product/deepheart')
assert not os.path.exists('/proc/1/root' + {str(secret)!r})
with socket.socket() as fd:
    fd.settimeout(0.4)
    assert fd.connect_ex(('127.0.0.1', {port})) != 0
"""
        normal_bootstrap = proof + assistant_runtime._BOOTSTRAP
        fault = ""
        if interruption == "read":
            fault = f"""
from mcp import ClientSession
original_call = ClientSession.call_tool
async def interrupt_after_read(self, name, arguments, **options):
    result = await original_call(self, name, arguments, **options)
    if name == 'read_artifact' and arguments.get('artifact_id') == {identifier!r}:
        assert 'Approved local fixture evidence' in result.content[0].text
        os._exit(37)
    return result
ClientSession.call_tool = interrupt_after_read
"""
        elif interruption == "model-receipt" or legacy_tool_choice:
            fault = """
from langchain_openai import ChatOpenAI
original_generate = ChatOpenAI._agenerate
async def interrupt_after_model_receipt(self, *args, **kwargs):
    result = await original_generate(self, *args, **kwargs)
    os._exit(38)
ChatOpenAI._agenerate = interrupt_after_model_receipt
"""
        bootstrap = normal_bootstrap.replace("from deepheart.capabilities.assistant.assistant_runtime", fault + "\nfrom deepheart.capabilities.assistant.assistant_runtime")
        monkeypatch.setattr(assistant_runtime, "_BOOTSTRAP", bootstrap)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            if interruption == "terminal":
                read_receipt = assistant_runtime.read_assistant_receipt

                def interrupt(*args):
                    assert read_receipt(*args) is not None
                    raise RuntimeError("controller interrupted after the trusted MCP receipt")

                monkeypatch.setattr(assistant_runtime, "read_assistant_receipt", interrupt)
            explicit = {"analyst": "fixture-metered"} if interruption == "pinned-rate-limit" else None
            result = RelayEngine(state).start_assistance("Summarize the approved file", [attachment], task_id="os-proof",
                                                         memory_repo=repo, model_overrides=explicit)
            if interruption == "terminal":
                assert result["status"] == "blocked" and "interrupted" in result["summary"], result
                monkeypatch.setattr(assistant_runtime, "read_assistant_receipt", read_receipt)
                result = RelayEngine(state).resume("os-proof")
            elif interruption in {"read", "model-receipt", "lost-model", "pinned-rate-limit"} or legacy_tool_choice:
                assert result["status"] == "blocked", result
                if legacy_tool_choice:
                    with sqlite3.connect(state / "relay.sqlite") as conn:
                        key, saved = conn.execute("SELECT operation_id, result FROM effects WHERE operation_id LIKE '%/settings'").fetchone()
                        settings = json.loads(saved)
                        assert settings.pop("required_tool_choice") is False
                        if interruption == "legacy-tool-choice-declared":
                            settings["candidates"][0]["capabilities"].insert(1, "tool_choice")
                        conn.execute("UPDATE effects SET result = ? WHERE operation_id = ?", (json.dumps(settings), key))
                    for item in models:
                        if "tool_choice" not in item["capabilities"]:
                            item["capabilities"].append("tool_choice")
                    routing.write_text(json.dumps({"billing": {"daily": "1"}, "models": models}), encoding="utf-8")
                monkeypatch.setattr(assistant_runtime, "_BOOTSTRAP", normal_bootstrap)
                result = RelayEngine(state).resume("os-proof")
        finally:
            server.shutdown()
            worker.join()

    if interruption == "pinned-rate-limit":
        assert result["status"] == "blocked" and [body["model"] for _, _, body in calls] == ["fixture-model"]
        with sqlite3.connect(state / "models.sqlite") as conn:
            assert conn.execute("SELECT status FROM model_billing").fetchall() == [("released",)]
        return
    if interruption == "lost-model":
        assert result["status"] == "blocked" and "unresolved outcome" in result["summary"], result
        assert len(calls) == 2 and len(sandbox_results) == 1
        assert {body["model"] for _, _, body in calls} == {"fixture-model"}
        with sqlite3.connect(state / "models.sqlite") as conn:
            assert conn.execute("SELECT status, count(*) FROM model_billing GROUP BY status ORDER BY status").fetchall() == [
                ("reserved", 1), ("settled", 1),
            ]
        from deepheart.workflows.runtime_gc import collect_runtime

        gc = collect_runtime(state, retention_seconds=0)
        assert gc.assistant_checkpoints_removed == gc.assistant_model_bodies_compacted == 0
        assert len(list((state / "assistant-checkpoints").rglob("graph.sqlite"))) == 1
        return
    assert result["status"] == "succeeded", "\n".join([result["summary"], *(item.output for item in sandbox_results)])
    assert result["trace"][-1]["artifact_ids"] == [identifier]
    assert authorized_reads == ["os-proof"]
    has_fallback = interruption == "admission-fallback"
    assert len(calls) == (5 if has_fallback else 4) and {path for path, _, _ in calls} == {"/v1/responses"}
    if has_fallback:
        assert [body["model"] for _, _, body in calls] == ["fixture-model", *(["fixture-alternate"] * 4)]
        assert {body["max_output_tokens"] for _, _, body in calls[1:]} == {128}
        with sqlite3.connect(state / "models.sqlite") as conn:
            assert conn.execute("SELECT status, count(*) FROM model_billing GROUP BY status ORDER BY status").fetchall() == [
                ("released", 1), ("settled", 4),
            ]
        calls = calls[1:]
    assert {auth for _, auth, _ in calls} == {"Bearer controller-only-fixture"}
    assert "Artifact access denied" in json.dumps(calls[1][2])
    assert "Approved local fixture evidence" in json.dumps(calls[2][2])
    assert "Synthetic authorized rule" in json.dumps(calls[3][2])
    assert "Synthetic unauthorized rule" not in json.dumps(calls)
    assert "Only on the controller" not in json.dumps(calls)
    for _, _, body in calls:
        assert body.get("tool_choice") == ("required" if require_tool_choice else None)
        system_prompt = next(item["content"] for item in body["input"] if item.get("role") == "system")
        assert ("native call to finish_task" in json.dumps(system_prompt)) == require_tool_choice
    assert all(not {"execute", "memory_save"} & {tool["name"] for tool in body["tools"]} for _, _, body in calls)
    if not has_fallback:
        assert {body["max_output_tokens"] for _, _, body in calls} == {256}
        with sqlite3.connect(state / "models.sqlite") as conn:
            assert conn.execute("SELECT status, count(*) FROM model_billing GROUP BY status").fetchall() == [("settled", 4)]
    if interruption == "none":
        from deepheart.workflows.runtime_gc import collect_runtime

        checkpoints = state / "assistant-checkpoints"
        assert len(list(checkpoints.rglob("graph.sqlite"))) == 1
        task = RelayEngine(state).runtime_task("os-proof")
        assert task is not None and task.checkpoint_at is not None
        before_expiry = collect_runtime(state, retention_seconds=86400, now=task.checkpoint_at + 86399)
        assert before_expiry.assistant_checkpoints_removed == 0 and before_expiry.assistant_model_bodies_compacted == 0
        gc = collect_runtime(state, retention_seconds=86400, now=task.checkpoint_at + 86400)
        assert gc.assistant_checkpoints_removed == 1 and gc.assistant_model_bodies_compacted == 4
        assert not list(checkpoints.rglob("graph.sqlite"))
        with sqlite3.connect(state / "relay.sqlite") as conn:
            compacted = [json.loads(row[0]) for row in conn.execute(
                "SELECT result FROM effects WHERE operation_id LIKE '%/model/%' AND status = 'completed'",
            )]
        assert len(compacted) == 4 and all(len(receipt["body_sha256"]) == 64 and "body" not in receipt for receipt in compacted)
        assert assistant_runtime.ArtifactStore(state / "relay.sqlite").read("os-proof", identifier).content == attachment.read_bytes()
        assert RelayEngine(state).status("os-proof")["status"] == "succeeded"


def test_assistant_tool_retries_bind_call_id_to_original_request(tmp_path):
    from deepheart.capabilities.assistant.assistant_runtime import AssistantJournal
    from deepheart.runtime.storage.store import EffectConflict, EffectStore

    journal = AssistantJournal(EffectStore(tmp_path / "relay.sqlite"), tmp_path, "task", "hop")
    request = {"name": "lookup_registry", "arguments": {"keyword": "inventorynotes"}}
    first = journal.tool_operation_id("call_1")
    later = journal.tool_operation_id("call_2")
    assert journal.invoke_tool(first, request, lambda _id: []) == []

    recovered = AssistantJournal(EffectStore(tmp_path / "relay.sqlite"), tmp_path, "task", "hop")
    registered = [{"bot_id": "aux-inventorynotes"}]
    assert recovered.invoke_tool(first, request, lambda _id: pytest.fail("retry dispatched")) == []
    assert recovered.invoke_tool(later, request, lambda _id: registered) == registered
    with pytest.raises(EffectConflict):
        recovered.invoke_tool(first, {**request, "arguments": {"keyword": "different"}},
                              lambda _id: pytest.fail("conflict dispatched"))


@pytest.mark.parametrize("old_directory", [False, True])
def test_legacy_tool_responses_recover_without_reexecution_or_duplicate_audit(tmp_path, old_directory):
    from deepheart.capabilities.assistant.assistant_runtime import AssistantJournal, assistant_operation_key
    from deepheart.runtime.storage.store import EffectConflict, EffectStore, IndeterminateEffect, submission_digest

    store = EffectStore(tmp_path / "relay.sqlite")
    if old_directory:
        (tmp_path / "assistant-checkpoints" / assistant_operation_key("hop")).mkdir(parents=True)
    journal = AssistantJournal(store, tmp_path, "task", "hop")
    request = {"name": "lookup_registry", "arguments": {"keyword": "inventorynotes"}}
    original_id = journal.prefix + "tool/" + submission_digest(request)
    assert store.execute(original_id, request, lambda _id: []) == []
    pending_id = journal.tool_operation_id("interrupted")
    never = lambda _id: pytest.fail("legacy result was dispatched again")
    assert journal.invoke_tool(pending_id, request, never, recover_legacy=True) == []

    recovery = AssistantJournal(store, tmp_path, "task", "hop")
    assert recovery.invoke_tool(pending_id, request, never) == []
    assert store.execute(original_id, request, never) == []
    assert list(store.completed_operations(journal.prefix + "tool/")) == [(request, [])]
    with pytest.raises(EffectConflict):
        recovery.invoke_tool(pending_id, {**request, "arguments": {"keyword": "different"}}, never)

    def interrupted(_id):
        raise IndeterminateEffect("lost original result")

    pending_request = {**request, "arguments": {"keyword": "other"}}
    with pytest.raises(IndeterminateEffect):
        store.execute(journal.prefix + "tool/" + submission_digest(pending_request), pending_request, interrupted)
    next_id = journal.tool_operation_id("next")
    with pytest.raises(IndeterminateEffect):
        recovery.invoke_tool(next_id, pending_request, never, recover_legacy=True)
    assert store.operation_status(next_id) is None


def test_assistant_checkpoint_replays_only_undelivered_legacy_queries():
    from types import SimpleNamespace

    from deepheart.capabilities.assistant.assistant_runtime import _checkpoint_tool_calls

    first = call("lookup_registry", "first", keyword="inventorynotes")
    second = call("lookup_registry", "second", keyword="inventorynotes")
    completed = ToolMessage(content="old response", tool_call_id="first")
    snapshot = SimpleNamespace(next=("tools",), values={"messages": [first]})
    assert _checkpoint_tool_calls(snapshot) == ({}, {"first"})
    snapshot.values["messages"] += [completed, second]
    history, replays = _checkpoint_tool_calls(snapshot)
    assert set(history) == {"first"} and not replays


def test_native_repeated_registry_lookup_observes_new_role(tmp_path, monkeypatch):
    bwrap = os.getenv("DEEPHEART_TEST_BWRAP_BIN") or shutil.which("bwrap")
    if sys.platform != "linux" or os.getuid() == 0 or not bwrap or not Path("/usr/bin/systemctl").exists():
        pytest.skip("requires native Linux bubblewrap and the user cgroup manager")
    monkeypatch.setenv("DEEPHEART_BWRAP_BIN", bwrap)
    monkeypatch.setenv("DEEPHEART_ASSISTANT_MODEL", "fixture-model")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "local-test")
    monkeypatch.setenv("DEEPHEART_ASSISTANT_TIMEOUT", "45")
    monkeypatch.delenv("DEEPHEART_MODEL_ROUTER_CONFIG", raising=False)
    role = "aux-inventorynotes"
    steps = [
        ("lookup_registry", {"keyword": "inventorynotes"}),
        ("spawn_bot", {"bot_id": role, "duty": "Count inventorynotes", "instructions": "Count headings"}),
        ("lookup_registry", {"keyword": "inventorynotes"}),
        ("finish_task", {"summary": "Checked the role registry", "artifact_ids": []}),
    ]
    observed = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            results = [item["output"] for item in request["input"] if item.get("type") == "function_call_output"]
            index = len(observed)
            observed.append(results[-1] if results else "")
            name, arguments = steps[index]
            item = {"id": f"fc_{index}", "type": "function_call", "name": name,
                    "call_id": f"call_{index}", "arguments": json.dumps(arguments), "status": "completed"}
            data = json.dumps({"id": f"resp_{index}", "status": "completed", "object": "response", "created_at": 1,
                               "model": "fixture-model", "output": [item], "parallel_tool_calls": False,
                               "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            engine = RelayEngine(tmp_path / "state")
            result = engine.start_assistance("Look up, register and look up the selected role", task_id="fresh-read")
            assert result["status"] == "succeeded"
            assert engine.resume("fresh-read") == result
        finally:
            server.shutdown()
            worker.join()

    assert len(observed) == 4
    assert [role in str(result) for result in observed[1:]] == [False, True, True]


def test_readonly_internal_bot_retrieves_same_project_memory_from_external_bot(tmp_path, repo):
    state = tmp_path / "state"
    store = MemoryStore(state / "memory.sqlite")
    space = store.space_for_repo(repo)
    external = MemoryPrincipal("external-task", "external-coder", space, can_write=True)
    outsider = MemoryPrincipal("other-task", "external-coder", "other-project", can_write=True)
    store.save_candidate(external, "fixture-local", "Approved evidence from an external bot", source_ref="fixture")
    store.save_candidate(outsider, "fixture-foreign", "Foreign-project evidence from an external bot", source_ref="fixture")

    class MemoryReader(_Scripted):
        def bind_tools(self, tools, **kwargs):
            names = {tool.name for tool in tools}
            assert {"memory_search", "memory_recent", "memory_get_rules"} <= names
            assert "memory_save" not in names
            return self

        def _generate(self, messages, *args, **kwargs):
            if self.i:
                proof = next(message for message in messages if isinstance(message, ToolMessage) and message.name == "memory_search")
                assert "Approved evidence from an external bot" in str(proof.content)
                assert "Foreign-project evidence" not in str(proof.content)
            return super()._generate(messages, *args, **kwargs)

    reader = MemoryReader(responses=[
        call("memory_search", "lookup", query="external bot"),
        call("finish_task", "finish", summary="Found the authorized experience", artifact_ids=[]),
    ])
    delivered = RelayEngine(state, assistant_model_factory=lambda: reader).start_assistance(
        "Find that earlier experience", memory_repo=repo,
    )
    assert delivered["status"] == "succeeded"


@pytest.mark.parametrize("legacy_ids", [False, True])
def test_native_fork_correlates_lane_outcomes_and_preserves_partial_success(tmp_path, monkeypatch, legacy_ids):
    from deepheart.capabilities.assistant.assistance import AgentLane
    from deepheart.runtime.state import assistant_graph_thread, fork_graph_thread
    from deepheart.workflows.parallel import run_fork
    from deepheart.workflows.runtime_gc import collect_runtime
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

    barrier = Barrier(2, timeout=12)
    opening = _Scripted(responses=[
        call("fork_bots", "fork", summary="Split the two independent parts", branches=[
            {"to_bot_id": "analyst", "goal": "good", "artifact_ids": []},
            {"to_bot_id": "analyst", "goal": "bad", "artifact_ids": []},
        ]),
    ])
    created = []

    class LaneModel(_Scripted):
        def bind_tools(self, tools, **kwargs):
            assert {"handoff_bot", "fork_bots", "spawn_bot"}.isdisjoint({tool.name for tool in tools})
            return self

        def _generate(self, messages, *args, **kwargs):
            baton = json.loads(next(message.content for message in messages if isinstance(message, HumanMessage)))["handoff"]
            goal = baton["goal"]
            barrier.wait()
            self.responses[0] = (
                call("finish_task", "done", summary="Good branch verified", artifact_ids=[])
                if goal == "good" else AIMessage(content="No structured result")
            )
            return super()._generate(messages, *args, **kwargs)

    def factory():
        model = opening if not created else LaneModel(responses=[AIMessage(content="placeholder")])
        created.append(model)
        return model

    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    engine = RelayEngine(state, assistant_model_factory=factory, stores=stores)
    if legacy_ids:
        drive = RelayEngine._drive

        def drive_legacy(self, graph, config, initial, hops):
            if initial is not None:
                initial.pop("structured_agent_thread_ids", None)
            return drive(self, graph, config, initial, hops)

        monkeypatch.setattr(RelayEngine, "_drive", drive_legacy)
        lane_threads = {"fork:1:1", "fork:1:2"}
        expected_before = lane_threads | {"fork:1:0", "fork:fork:1"}
        expected_remaining = lane_threads
    else:
        # The old fork of task "1" and the old lane of task "fork" shared this ID.
        legacy_fork = "fork:1:1"
        state.mkdir(mode=0o700)
        with stores.checkpoints.agents() as saver:
            run_fork(
                [AgentLane(to_bot_id="analyst", goal="Keep the historical result")],
                lambda index, lane: {"index": index, "role": lane.to_bot_id, "status": "succeeded",
                                     "summary": lane.goal, "artifact_ids": []},
                saver, legacy_fork,
            )
        expected_remaining = {legacy_fork}
        expected_before = expected_remaining | {
            assistant_graph_thread("fork", 1, lane) for lane in range(3)
        } | {fork_graph_thread("fork", 1)}

    result = engine.start_assistance(
        "Analyze the two branches in parallel", task_id="fork", max_hops=3,
    )
    assert result["status"] == "partial"
    assert result["trace"][-1]["outcome"] == "parallel"
    lanes = json.loads(result["summary"])
    assert [lane["status"] for lane in lanes] == ["succeeded", "failed"]
    assert lanes[0]["summary"] == "Good branch verified"
    assert "did not produce a structured delivery" in lanes[1]["summary"]
    assert len(created) == 3
    assert RelayEngine(state).resume("fork") == result

    with sqlite3.connect(state / "agent-checkpoints.sqlite") as conn:
        before = {row[0] for row in conn.execute("SELECT DISTINCT thread_id FROM checkpoints")}
    assert before == expected_before
    task = engine.runtime_task("fork")
    assert task is not None and task.checkpoint_at is not None and not task.resumable
    before_expiry = collect_runtime(state, retention_seconds=60, now=task.checkpoint_at + 59)
    assert before_expiry.agent_checkpoint_threads_removed == 0
    expired = collect_runtime(state, retention_seconds=60, now=task.checkpoint_at + 60)
    assert expired.agent_checkpoint_threads_removed == (2 if legacy_ids else 4)
    with sqlite3.connect(state / "agent-checkpoints.sqlite") as conn:
        remaining = {row[0] for row in conn.execute("SELECT DISTINCT thread_id FROM checkpoints")}
    assert remaining == expected_remaining
    assert RelayEngine(state).status("fork") == result


def test_queued_fork_reflection_attributes_usage_failure_and_steering_once(tmp_path, repo, monkeypatch, capsys):
    from dataclasses import asdict, replace

    from deepheart.entrypoints.channels import LocalChannels
    from deepheart.entrypoints.cli import main
    from deepheart.runtime.models.model_router import TokenUsage
    from deepheart.bots.lifecycle.performance import PerformanceStore, record_relay_result
    from deepheart.bots.registry import BotCard, BotRegistry
    from deepheart.runtime.state import relay_thread
    from deepheart.workflows.worker import CodingWorker

    state = tmp_path / "state"
    registry = BotRegistry(state / "relay.sqlite")
    registry.register(BotCard("coordinator", "Coordinator", "Coordinate analysis", "Split tasks", version=3))
    registry.register(BotCard("left", "Left", "First read-only branch", "Analyze evidence", version=2))
    registry.register(BotCard("right", "Right", "Second read-only branch", "Analyze evidence", version=5))
    config = tmp_path / "catalog.json"
    config.write_text(json.dumps({"billing": {}, "models": [{
        "id": model, "name": model, "provider": "fixture", "protocol": "internal", "tier": "fast",
        "capabilities": ["tools"], "context_tokens": 100, "max_output_tokens": 20,
        "input_per_million": "1", "output_per_million": "1", "priority": priority,
    } for priority, model in enumerate(("fixture", "alternate"))]}), encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(config))
    channels = LocalChannels(state)
    task_id = "fork-metered"
    thread = relay_thread(task_id)
    task = channels.submit_readonly("Analyze two parts", task_id=task_id, memory_repo=repo)

    def factory(*, routing, router):
        spend = router.prepare(routing, protocol="internal")
        _, receipt = spend.reserve(1, b"{}", path="/v1/responses")
        if routing.role != "right":
            router.budget.settle(receipt.id, TokenUsage(8, 2, cached_tokens=1, cache_write_tokens=2))
        if routing.role == "analyst":
            correction = {"operation_id": "confirmed-steer", "expected_version": 0}
            first = channels.steer(task_id, "Check the source evidence first", **correction)
            assert first.steer_version == 1
            assert channels.steer(task_id, "Check the source evidence first", **correction) == first
            response = call("handoff_bot", "delegate", to_bot_id="coordinator", goal="Coordinate analysis",
                            summary="Pass along the evidence", artifact_ids=[])
        elif routing.role == "coordinator":
            alternate = router.prepare(replace(routing, explicit_model="alternate"), protocol="internal")
            _, receipt = alternate.reserve(2, b"{}", path="/v1/responses")
            router.budget.settle(receipt.id, TokenUsage(8, 2, cached_tokens=1, cache_write_tokens=2))
            response = call("fork_bots", "fork", summary="Split the two parts", branches=[
                {"to_bot_id": "left", "goal": "First part", "artifact_ids": []},
                {"to_bot_id": "right", "goal": "Second part", "artifact_ids": []},
            ])
        elif routing.role == "left":
            response = call("finish_task", "ok", summary="Read-only result", artifact_ids=[])
        else:
            response = AIMessage(content="No structured delivery")
        return _Scripted(responses=[response])

    worker = CodingWorker(state, "analysis", lambda: pytest.fail("Unexpected coding runner"), factory, pool="light")
    completed = worker.run_once()
    assert completed.task_id == task.task_id and completed.status == "completed"
    result = RelayEngine(state).status(thread)
    assert result["status"] == "partial"
    assert [hop["steer_version"] for hop in result["trace"]] == [0, 1]
    assert [set(lane) for lane in json.loads(result["summary"])] == [
        {"role", "index", "status", "summary", "artifact_ids"},
    ] * 2
    assert [(entry["role"], entry["bot_version"], json.loads(entry["operation_id"]))
            for entry in result["trace"][1]["fork_executions"]] == [
        ("coordinator", 3, [thread, 2, "assistance"]),
        ("left", 2, [thread, 2, "assistance", 1]),
        ("right", 5, [thread, 2, "assistance", 2]),
    ]
    reflected = CodingWorker(state, "reflection", lambda: pytest.fail("Unexpected coding runner"), pool="light").run_once()
    assert reflected.status == "completed" and reflected.payload["thread"] == thread
    samples = record_relay_result(state, result)
    assert [(sample.role, sample.version, sample.hops, sample.failed_hops, sample.settled_cost, sample.unresolved_bills)
            for sample in samples] == [
        ("analyst", 1, 1, 0, 10, 0), ("coordinator", 3, 1, 0, 20, 0),
        ("left", 2, 1, 0, 10, 0), ("right", 5, 1, 1, None, 1),
    ]
    assert reflected.result["samples"] == [asdict(sample) for sample in samples]
    expected_usage = {"input_tokens": 8, "output_tokens": 2, "cached_tokens": 1, "cache_write_tokens": 2, "total_tokens": 10}
    double_usage = {key: 2 * value for key, value in expected_usage.items()}
    assert [sample.settled_usage for sample in samples] == [expected_usage, double_usage, expected_usage, None]
    assert [sample.incomplete_usage_operations for sample in samples] == [0, 0, 0, 1]
    assert [sample.user_corrections for sample in samples] == [0, 1, 0, 0]
    assert [sample.succeeded_for_role for sample in samples] == [False, True, True, False]
    assert not any(sample.task_succeeded for sample in samples)
    assert [sample.unattributed_model_hops for sample in samples] == [0, 1, 0, 1]
    assert [[(item["model_id"], item["settled_calls"], item["settled_cost"], item["unresolved_bills"],
              item["unresolved_reserved_cost"], item["successful_hops"], item["failed_hops"])
             for item in sample.model_breakdown] for sample in samples] == [
        [("fixture", 1, 10, 0, 0, 1, 0)],
        [("alternate", 1, 10, 0, 0, 0, 0), ("fixture", 1, 10, 0, 0, 0, 0)],
        [("fixture", 1, 10, 0, 0, 1, 0)],
        [("fixture", 0, None, 1, 120, 0, 0)],
    ]
    capsys.readouterr()
    assert main(["--state-dir", str(state), "bot", "reflect", task_id]) == 0
    assert json.loads(capsys.readouterr().out) == reflected.result
    (private,) = MemoryStore(state / "memory.sqlite").recent(MemoryPrincipal(thread, "coordinator", result["space_id"]))
    assert len(private["text"]) < 4000 and "model_breakdown" not in json.loads(private["text"])
    assert channels.submit_readonly("Analyze two parts", task_id=task_id, memory_repo=repo) == completed
    assert record_relay_result(state, RelayEngine(state).status(thread)) == samples
    performance = PerformanceStore(state / "reflection.sqlite")
    assert performance.samples("left", "other-project", 2) == []
    assert performance.samples("coordinator", result["space_id"], 3) == [samples[1]]

    legacy = dict(result, task_id="old-fork", trace=[{
        key: value for key, value in hop.items() if key not in {"fork_executions", "steer_version"}
    } for hop in result["trace"]])
    old_samples = record_relay_result(state, legacy)
    assert [(sample.role, sample.hops, sample.unattributed_hops, sample.settled_usage, sample.user_corrections)
            for sample in old_samples] == [
        ("analyst", 1, 0, None, None), ("coordinator", 1, 2, None, None),
    ]


def test_native_fork_observes_the_total_hop_budget(tmp_path):
    created = []
    model = _Scripted(responses=[
        call("fork_bots", "fork", summary="Split", branches=[
            {"to_bot_id": "analyst", "goal": "One", "artifact_ids": []},
            {"to_bot_id": "analyst", "goal": "Two", "artifact_ids": []},
        ]),
    ])

    def factory():
        created.append(model)
        return model

    result = RelayEngine(tmp_path / "state", assistant_model_factory=factory).start_assistance(
        "Analyze the branches", max_hops=2,
    )
    assert result["status"] == "failed"
    assert "Too few remaining hops" in result["summary"]
    assert len(created) == 1
