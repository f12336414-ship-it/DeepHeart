import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.capabilities.coding.runner import (
    ToolBlockedError,
    ToolExecutionError,
    ToolRunner,
    _codex_result,
    _claude_command,
    coder_session_root,
)
from deepheart.runtime.models.gateway import (
    _claude_request,
    _Endpoint,
    _gemini_request,
    _model_capability,
)
from deepheart.runtime.sandbox import LinuxSandbox, ProcessResult, SandboxLimits


def test_codex_events_require_an_explicit_successful_turn():
    thread = "019dd34a-7d50-7a71-ac49-2de2871a88a1"
    events = [
        {"type": "thread.started", "thread_id": thread},
        {"type": "item.completed", "item": {"type": "command_execution", "text": "fake summary"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "implemented"}},
    ]
    lines = "\n".join(map(json.dumps, events))
    with pytest.raises(ToolExecutionError, match="completed turn"):
        _codex_result(lines)
    with pytest.raises(ToolExecutionError, match="failed turn"):
        _codex_result(lines + '\n{"type":"turn.failed"}')
    assert _codex_result(lines + '\n{"type":"turn.completed"}') == ("implemented", thread)


def test_restricted_claude_file_tools_and_session_binding(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPHEART_CLAUDE_RESTRICTED", "1")
    sandbox = LinuxSandbox()
    state = tmp_path / "state"
    state.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    rules = tmp_path / "rules.md"
    rules.write_text("Check the candidate against its inputs.", encoding="utf-8")
    runner = ToolRunner(state, sandbox, Path("unused"), "fixture", "fixture",
                        coder_tool="claude", reviewer_tool="claude")
    monkeypatch.setattr(runner, "preflight", lambda: None)
    monkeypatch.setattr(runner, "_prepare_state", lambda: state)
    monkeypatch.setattr(_Endpoint, "from_environment", lambda _: None)
    monkeypatch.setattr("deepheart.capabilities.coding.runner._model_capability",
                        lambda *_: nullcontext((tmp_path / "model.sock", tmp_path)))
    session_id = "019dd34a-7d50-7a71-ac49-2de2871a88a1"
    calls = []

    def sandbox_run(command, worktree, **mounts):
        assert worktree == workspace
        calls.append((command[command.index("/opt/deepheart/claude"):], mounts))
        summary = "Fixed." if mounts["writable"] else '{"decision":"approve","summary":"Reviewed."}'
        return ProcessResult(0, json.dumps({
            "type": "result", "subtype": "success", "is_error": False, "result": summary, "session_id": session_id,
        }))

    monkeypatch.setattr(sandbox, "run", sandbox_run)
    initial = runner.code("first", workspace, inputs)
    resumed = runner.code("second", workspace, inputs, session_id=initial.session_id)
    memory = (MemoryStore(tmp_path / "memory.sqlite"), MemoryPrincipal("fixture-task", "reviewer", "fixture-space"))
    reviewed = runner.review("review", workspace, inputs, rules=rules, memory=memory)

    assert resumed.session_id == initial.session_id == session_id
    assert reviewed.decision == "approve"
    assert "--resume" not in calls[0][0]
    resume, resume_mounts = calls[1]
    assert resume[resume.index("--resume") + 1] == session_id
    assert resume_mounts["session"] == coder_session_root(state, workspace, "claude") / session_id
    assert "--no-session-persistence" not in resume
    review, review_mounts = calls[2]
    assert "--resume" not in review
    assert "--no-session-persistence" in review
    assert review[review.index("--append-system-prompt-file") + 1] == "/run/deepheart-rules.md"
    assert review_mounts["rules"] == rules
    for (command, mounts), writable in zip(calls, (True, True, False), strict=True):
        assert "--restricted" in command
        assert command[command.index("--tools") + 1] == ("Read,Edit,Write,Glob,Grep" if writable else "Read,Glob,Grep")
        assert command[command.index("--permission-mode") + 1] == ("acceptEdits" if writable else "dontAsk")
        assert command[command.index("--add-dir") + 1] == "/inputs"
        assert command[command.index("--disallowedTools") + 1] == "mcp__*"
        assert "--mcp-config" not in command
        assert mounts["inputs"] == inputs
        assert mounts["writable"] is writable
        assert mounts["memory"] is None


@pytest.mark.parametrize("flag", [None, "0", "", "true"])
def test_claude_restricted_setting_defaults_and_rejects_invalid_values(tmp_path, monkeypatch, flag):
    monkeypatch.setenv("DEEPHEART_REVIEWER_TOOL", "claude")
    if flag is None:
        monkeypatch.delenv("DEEPHEART_CLAUDE_RESTRICTED", raising=False)
    else:
        monkeypatch.setenv("DEEPHEART_CLAUDE_RESTRICTED", flag)
    if flag not in {None, "0"}:
        with pytest.raises(ToolBlockedError, match="DEEPHEART_CLAUDE_RESTRICTED must be 0 or 1"):
            ToolRunner.from_environment(tmp_path)
        return
    runner = ToolRunner.from_environment(tmp_path)
    command = _claude_command("fixture", None, False, rules=False, memory=True, restricted=runner._claude_restricted)
    assert "--restricted" not in command
    assert command[command.index("--tools") + 1] == "Bash,Edit,Write,Read,Glob,Grep"
    assert command[command.index("--permission-mode") + 1] == "bypassPermissions"
    assert "deepheart_memory" in command[command.index("--mcp-config") + 1]


def test_additional_model_protocols_deny_hosted_tool_and_file_capabilities():
    claude = {"model": "demo", "messages": [{"role": "user", "content": "fixture"}], "max_tokens": 50_000}
    assert json.loads(_claude_request(json.dumps(claude).encode(), "demo"))["max_tokens"] == 16_384
    claude["tools"] = [{"type": "web_search_20250305", "name": "web_search"}]
    with pytest.raises(ValueError, match="provider-hosted"):
        _claude_request(json.dumps(claude).encode(), "demo")
    gemini = {"contents": [{"role": "user", "parts": [{"text": "fixture"}]}], "generationConfig": {}}
    assert json.loads(_gemini_request(json.dumps(gemini).encode(), "demo"))["generationConfig"]["maxOutputTokens"] == 16_384
    gemini["contents"][0]["parts"].append({"fileData": {"fileUri": "gs://private/data"}})
    with pytest.raises(ValueError, match="inline messages"):
        _gemini_request(json.dumps(gemini).encode(), "demo")


def test_missing_sandbox_does_not_run_a_host_command(tmp_path):
    sentinel = tmp_path / "escaped"
    sandbox = LinuxSandbox(bwrap=tmp_path / "does-not-exist")
    with pytest.raises(ToolBlockedError):
        sandbox.run([sys.executable, "-c", f"from pathlib import Path; Path({str(sentinel)!r}).touch()"], tmp_path)
    assert not sentinel.exists()


def test_production_test_entry_rejects_workload_when_native_prerequisites_are_absent(tmp_path, monkeypatch):
    unavailable = (sys.platform != "linux" or os.getuid() == 0 or not Path("/usr/bin/systemctl").is_file()
                   or not Path("/usr/bin/bwrap").is_file())
    if not unavailable:
        pytest.skip("requires an environment without one of the default native sandbox prerequisites")
    monkeypatch.delenv("DEEPHEART_BWRAP_BIN", raising=False)
    runner = ToolRunner.from_environment(tmp_path / "runner")
    marker = tmp_path / "escaped"
    with pytest.raises(ToolBlockedError):
        runner.test(tmp_path, [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"])
    assert not marker.exists()


def _test_sandbox(*, output_bytes=2 * 1024**2):
    explicit = os.getenv("DEEPHEART_TEST_BWRAP_BIN")
    bwrap = explicit or shutil.which("bwrap")
    if sys.platform != "linux" or not bwrap or not Path("/usr/bin/systemctl").is_file():
        pytest.skip("requires native Linux, cgroup v2 user manager and bubblewrap")
    active = subprocess.run(["/usr/bin/systemctl", "--user", "show-environment"],
                            capture_output=True, check=False)
    if active.returncode and not explicit:
        pytest.skip("requires a healthy Linux user manager")
    return LinuxSandbox(bwrap=Path(bwrap), limits=SandboxLimits(output_bytes=output_bytes))


def test_linux_role_mounts_and_network_are_isolated(tmp_path, monkeypatch):
    sandbox = _test_sandbox()
    runner = ToolRunner.from_environment(tmp_path / "runner")
    runner.sandbox = sandbox
    for name in ("workspace", "inputs", "controller", "other-job"):
        (tmp_path / name).mkdir()
    workspace = tmp_path / "workspace"
    inputs = tmp_path / "inputs"
    (workspace / ".git").write_text(f"gitdir: {tmp_path}/controller")
    (inputs / "immutable").write_text("review instructions")
    controller = tmp_path / "controller" / "key"
    controller.write_text("secret")
    other = tmp_path / "other-job" / "private"
    other.write_text("private")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "must-stay-in-controller")
    with socket.socket() as host_socket:
        host_socket.bind(("127.0.0.1", 0))
        host_socket.listen()
        port = host_socket.getsockname()[1]
        code = f"""
import errno, os, socket
from pathlib import Path
assert 'DEEPHEART_MODEL_API_KEY' not in os.environ
assert not Path({str(controller)!r}).exists()
assert not Path({str(other)!r}).exists()
assert Path('/workspace/.git').read_text() == ''
assert Path('/inputs/immutable').read_text() == 'review instructions'
for path in ('/workspace/.git', '/inputs/immutable'):
    try:
        Path(path).write_text('tampering')
    except OSError:
        pass
    else:
        raise AssertionError(path + ' could be written')
try:
    socket.create_connection(('127.0.0.1', {port}), timeout=0.3)
except OSError:
    pass
else:
    raise AssertionError('sandbox connected to controller loopback')
for family in (socket.AF_NETLINK, getattr(socket, 'AF_VSOCK', 40)):
    try:
        socket.socket(family, socket.SOCK_STREAM)
    except OSError as error:
        assert error.errno == errno.EAFNOSUPPORT
    else:
        raise AssertionError('sandbox created a socket from a prohibited address family')
Path('/workspace/result').write_text('written')
"""
        run = sandbox.run(["python3", "-c", code], workspace, inputs=inputs, writable=True)
        assert run.returncode == 0, run.output
    review = sandbox.run(["sh", "-c", "cat result && echo blocked >result"], workspace, inputs=inputs)
    assert review.returncode != 0
    assert "written" in review.output
    checkout = tmp_path / "test-checkout"
    checkout.mkdir()
    results = runner.test(checkout, ["sh", "-c", "echo build artifact >build && cat build"], inputs)
    assert results.returncode == 0
    assert results.summary == "build artifact"
    assert not (workspace / "build").exists()
    assert (workspace / "result").read_text() == "written"
    assert (workspace / ".git").read_text().startswith("gitdir:")
    assert (inputs / "immutable").read_text() == "review instructions"


def test_linux_command_time_and_output_limits(tmp_path):
    sandbox = _test_sandbox(output_bytes=1024)
    sandbox.preflight()
    with pytest.raises(ToolExecutionError, match="timed out"):
        sandbox.run(["sleep", "10"], tmp_path, timeout=0.4)
    with pytest.raises(ToolExecutionError, match="output exceeded"):
        sandbox.run(["python3", "-c", "print('a' * 4096)"], tmp_path)
    result = sandbox.run(["true"], tmp_path)
    assert result.returncode == 0


def test_cancellation_stops_sandbox_before_its_deferred_write(tmp_path):
    sandbox = _test_sandbox()
    runner = ToolRunner.from_environment(tmp_path / "runner")
    runner.sandbox = sandbox
    cancel = threading.Event()
    runner.set_cancel_event(cancel)
    sandbox.preflight()
    trigger = threading.Timer(0.4, cancel.set)
    trigger.start()
    try:
        with pytest.raises(ToolExecutionError, match="canceled during execution"):
            runner.test(tmp_path, ["sh", "-c", "sleep 0.6; touch escaped"])
    finally:
        trigger.join()
    assert not (tmp_path / "escaped").exists()


def test_systemd_reclaims_scope_after_controller_is_killed(tmp_path):
    sandbox = _test_sandbox()
    sandbox.preflight()
    launch = """
from pathlib import Path
from deepheart.runtime.sandbox import LinuxSandbox

hostile = "import signal, time; from pathlib import Path; " \\
          "signal.signal(signal.SIGTERM, signal.SIG_IGN); Path('started').touch(); " \\
          "time.sleep(7); Path('escaped').touch()"
workspace = Path(__import__('sys').argv[2])
LinuxSandbox(bwrap=Path(__import__('sys').argv[1])).run(
    ['python3', '-c', hostile], workspace, writable=True, timeout=2,
)
"""
    env = os.environ | {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    controller = subprocess.Popen([sys.executable, "-c", launch, str(sandbox.bwrap), str(tmp_path)], env=env)
    try:
        deadline = time.monotonic() + 4
        while not (tmp_path / "started").exists() and time.monotonic() < deadline and controller.poll() is None:
            time.sleep(0.02)
        assert (tmp_path / "started").exists(), "sandbox workload must be running before the hard kill"
        descendants = Path(f"/proc/{controller.pid}/task/{controller.pid}/children").read_text().split()
        units = []
        for child in descendants:
            for line in Path(f"/proc/{child}/cgroup").read_text().splitlines():
                if line.startswith("0::/") and "/deepheart-" in line and line.endswith(".scope"):
                    units.append(Path("/sys/fs/cgroup" + line[3:]))
        assert len(units) == 1 and units[0].exists()
        controller.kill()
        controller.wait(timeout=2)
        deadline = time.monotonic() + 6
        while units[0].exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not units[0].exists(), "systemd did not independently reclaim the scope"
        assert not (tmp_path / "escaped").exists()
    finally:
        if controller.poll() is None:
            controller.kill()
            controller.wait(timeout=2)


@pytest.mark.skipif(sys.platform != "linux", reason="production model capability uses a Linux Unix socket")
def test_model_capability_has_one_model_one_path_and_controller_only_auth(monkeypatch):
    requests = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Authorization"], self.headers.get("X-Attacker"), body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"event: response.completed\ndata: {}\n\n")

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gateway:
        serving = threading.Thread(target=gateway.serve_forever, daemon=True)
        serving.start()
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{gateway.server_port}/gateway/v1")
        monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "controller-test-key")

        class LocalCapability(http.client.HTTPConnection):
            def connect(self):
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.settimeout(2)
                self.sock.connect(str(address))

        try:
            with _model_capability(_Endpoint.from_environment(), "scoped", 5) as (address, _):
                def post(path, body):
                    with_headers = {"Authorization": "Bearer substituted", "X-Attacker": "never-forwarded"}
                    client = LocalCapability("localhost")
                    try:
                        client.request("POST", path, body=json.dumps(body), headers=with_headers)
                        res = client.getresponse()
                        return res.status, res.read()
                    finally:
                        client.close()

                good = {"model": "scoped", "input": "test", "max_output_tokens": 100_000, "store": True}
                assert post("/v1/files", good)[0] == 404
                assert post("/v1/responses", good | {"model": "other"})[0] == 400
                assert post("/v1/responses", good | {"tools": [{"type": "web_search"}]})[0] == 400
                assert post("/v1/responses", good | {"previous_response_id": "foreign"})[0] == 400
                status, data = post("/v1/responses", good)
                assert status == 200 and data.startswith(b"event: response.completed")
                assert b"controller-test-key" not in data
        finally:
            gateway.shutdown()
            serving.join(timeout=1)
    assert requests == [("/gateway/v1/responses", "Bearer controller-test-key", None,
                         {"model": "scoped", "input": "test", "max_output_tokens": 16_384, "store": False})]


def test_native_codex_reviewer_and_coder_resume_over_scoped_model_socket(tmp_path, monkeypatch):
    codex = os.getenv("DEEPHEART_TEST_CODEX_BIN")
    socat = os.getenv("DEEPHEART_TEST_SOCAT_BIN")
    if not codex or not socat:
        pytest.skip("set DEEPHEART_TEST_CODEX_BIN and DEEPHEART_TEST_SOCAT_BIN for the native adapter protocol test")
    sandbox = _test_sandbox()
    sandbox.socat = Path(socat)
    calls = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((request, self.headers["Authorization"]))
            review = bool((request.get("text") or {}).get("format"))
            serialized = json.dumps(request["input"])
            revision = "fixed" if "rework-fixture" in serialized else "initial"
            call_id = f"call_fixture_{revision}"
            if not review and not any(item.get("type") == "function_call_output" and item.get("call_id") == call_id
                                      for item in request["input"]):
                arguments = json.dumps({"cmd": f"printf 'fixture {revision}\\n' > marker.txt"})
                item = {"id": f"fc_fixture_{revision}", "type": "function_call", "name": "exec_command",
                        "call_id": call_id, "arguments": arguments, "status": "completed"}
                started = item | {"arguments": "", "status": "in_progress"}
                delta = ("response.function_call_arguments.delta", {"item_id": item["id"], "output_index": 0,
                                                                    "delta": arguments})
            else:
                reply = (json.dumps({"decision": "reject", "summary": "Fix one fixture requirement."})
                         if review else "Done.")
                text = {"type": "output_text", "text": reply, "annotations": []}
                item = {"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                        "content": [text]}
                started = item | {"status": "in_progress", "content": []}
                delta = ("response.output_text.delta", {"item_id": item["id"], "content_index": 0,
                                                        "output_index": 0, "delta": reply})
            response = {
                "id": f"resp_fixture_{len(calls)}", "status": "completed", "object": "response",
                "output": [item], "model": request["model"],
                "usage": {"input_tokens": 1, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 1,
                          "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 2},
            }
            events = [
                ("response.created", {"response": response | {"status": "in_progress", "output": []}}),
                ("response.output_item.added", {"item": started, "output_index": 0}),
                delta,
                ("response.output_item.done", {"item": item, "output_index": 0}),
                ("response.completed", {"response": response}),
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event, fields in events:
                wire = json.dumps(fields | {"type": event})
                self.wfile.write(f"event: {event}\ndata: {wire}\n\n".encode())

        def log_message(self, *_):
            pass

    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("repo-authored-rules", encoding="utf-8")
    store = MemoryStore(tmp_path / "memory.sqlite")
    coder = MemoryPrincipal("task-fixture", "coder", "space-a")
    reviewer = MemoryPrincipal("task-fixture", "reviewer", "space-a")
    store.put_rule("project-rule", "verified-project-rule-a", verifier="operator", source_ref="policy-a",
                   scope="space", space_id="space-a")
    store.put_rule("secret-rule", "different-project-rule-b", verifier="operator", source_ref="policy-b",
                   scope="space", space_id="space-b")
    coder_rules = store.project_rules(coder, tmp_path / "coder-rules")["AGENTS.md"]
    reviewer_rules = store.project_rules(reviewer, tmp_path / "reviewer-rules")["AGENTS.md"]
    runner = ToolRunner(state, sandbox, Path(codex), "gpt-5.4", "gpt-5.4-mini", agent_timeout=15)
    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gateway:
        worker = threading.Thread(target=gateway.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{gateway.server_port}/v1")
        monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "controller-fixture-key")
        try:
            initial = runner.code("initial-code-fixture", workspace, rules=coder_rules)
            assert (workspace / "marker.txt").read_text() == "fixture initial\n"
            review = runner.review("independent-review-fixture", workspace, rules=reviewer_rules, memory=(store, reviewer))
            rework = runner.code("rework-fixture", workspace, session_id=initial.session_id, rules=coder_rules)
            assert (workspace / "marker.txt").read_text() == "fixture fixed\n"
        finally:
            gateway.shutdown()
            worker.join(timeout=1)
    assert initial.summary == rework.summary == "Done."
    assert initial.session_id is not None and initial.session_id == rework.session_id
    assert review.decision == "reject"
    assert [body["model"] for body, _ in calls] == ["gpt-5.4", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4", "gpt-5.4"]
    assert {auth for _, auth in calls} == {"Bearer controller-fixture-key"}
    assert "initial-code-fixture" not in json.dumps(calls[2][0])
    assert "initial-code-fixture" in json.dumps(calls[3][0])
    assert "independent-review-fixture" not in json.dumps(calls[3][0])
    assert "memory_get_rules" in json.dumps(calls[2][0]["tools"])
    assert "memory_get_rules" not in json.dumps(calls[0][0]["tools"])
    assert "verified-project-rule-a" in json.dumps(calls[0][0]["input"])
    assert "different-project-rule-b" not in json.dumps(calls)
    assert (workspace / "AGENTS.md").read_text(encoding="utf-8") == "repo-authored-rules"


@pytest.mark.parametrize(("agent", "model", "header"), [
    ("claude", "claude-sonnet-4-6", "x-api-key"),
    ("agy", "gemini-3.8-flash", "x-goog-api-key"),
])
def test_alternative_native_agents_use_only_their_scoped_model_gateway(tmp_path, monkeypatch, agent, model, header):
    native = os.getenv(f"DEEPHEART_TEST_{agent.upper()}_BIN")
    socat = os.getenv("DEEPHEART_TEST_SOCAT_BIN")
    if not native or not socat:
        pytest.skip(f"set DEEPHEART_TEST_{agent.upper()}_BIN and DEEPHEART_TEST_SOCAT_BIN for the native protocol test")
    sandbox = _test_sandbox()
    sandbox.socat = Path(socat)
    requests = []
    memory_replies = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get(header), body))
            reply = "Fixture success."
            is_review = "independent-review-fixture" in json.dumps(body)
            if is_review:
                reply = json.dumps({"decision": "approve", "summary": "Reviewed."})
            if agent == "claude":
                if "/count_tokens" in self.path:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"input_tokens":10}')
                    return
                mcp_tool = next((tool["name"] for tool in body.get("tools", [])
                                 if tool.get("name", "").endswith("__memory_get_rules")), None)
                mcp_returns = [part for message in body.get("messages", []) if isinstance(message.get("content"), list)
                               for part in message["content"] if part.get("type") == "tool_result"
                               and part.get("tool_use_id") == "toolu_fixture_memory"]
                memory_replies.extend(mcp_returns)
                call_mcp = is_review and mcp_tool and not mcp_returns
                block = ({"type": "tool_use", "name": mcp_tool, "id": "toolu_fixture_memory", "input": {}}
                         if call_mcp else {"type": "text", "text": ""})
                delta = {"type": "input_json_delta", "partial_json": "{}"} if call_mcp else {"type": "text_delta", "text": reply}
                events = [
                    ("message_start", {"message": {"id": "msg_fixture", "type": "message", "role": "assistant",
                                                  "model": model, "content": [], "stop_reason": None,
                                                  "stop_sequence": None,
                                                  "usage": {"input_tokens": 10, "output_tokens": 0}}}),
                    ("content_block_start", {"index": 0, "content_block": block}),
                    ("content_block_delta", {"index": 0, "delta": delta}),
                    ("content_block_stop", {"index": 0}),
                    ("message_delta", {"delta": {"stop_reason": "tool_use" if call_mcp else "end_turn", "stop_sequence": None},
                                       "usage": {"output_tokens": 4}}),
                    ("message_stop", {}),
                ]
                content_type = "text/event-stream"
                response = "".join(f"event: {event}\ndata: {json.dumps(fields | {'type': event})}\n\n"
                                   for event, fields in events)
            else:
                declarations = [declaration for tool in body.get("tools", [])
                                for declaration in tool.get("functionDeclarations", [])]
                finished = any(declaration.get("name") == "finish" for declaration in declarations)
                mcp_tool = any(declaration.get("name") == "call_mcp_tool" for declaration in declarations)
                mcp_returns = [part["functionResponse"] for message in body.get("contents", [])
                               for part in message.get("parts", []) if part.get("functionResponse", {}).get("name") == "call_mcp_tool"]
                memory_replies.extend(mcp_returns)
                if is_review and mcp_tool and not mcp_returns:
                    part = {"functionCall": {"name": "call_mcp_tool", "args": {
                        "ServerName": "deepheart_memory", "ToolName": "memory_get_rules", "Arguments": {},
                    }}}
                elif finished:
                    part = {"functionCall": {"name": "finish", "args": json.loads(reply)}}
                else:
                    part = {"text": reply}
                fields = {"candidates": [{"content": {"role": "model", "parts": [part]},
                                          "finishReason": "STOP", "index": 0}],
                          "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 4, "totalTokenCount": 11},
                          "modelVersion": model, "responseId": "fixture"}
                if ":countTokens" in self.path:
                    fields = {"totalTokens": 7}
                if "alt=sse" in self.path:
                    content_type = "text/event-stream"
                    response = f"data: {json.dumps(fields)}\n\n"
                else:
                    content_type = "application/json"
                    response = json.dumps(fields)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(response.encode())

        def log_message(self, *_):
            pass

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = MemoryStore(tmp_path / "alt-memory.sqlite")
    reviewer = MemoryPrincipal("fixture-task", "reviewer", "same-space")
    store.put_rule("project-rule", "alternative-agent-verified-rule", verifier="operator", source_ref="policy",
                   scope="space", space_id="same-space")
    store.put_rule("hidden-rule", "should-not-cross-projects", verifier="operator", source_ref="policy",
                   scope="space", space_id="different-space")
    rules = store.project_rules(reviewer, tmp_path / "alternative-rules")["CLAUDE.md" if agent == "claude" else "USER.md"]
    runner = ToolRunner(tmp_path / "state", sandbox, Path(native), model, model, agent_timeout=30,
                        coder_tool=agent, reviewer_tool=agent, **{agent: Path(native)})
    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gateway:
        worker = threading.Thread(target=gateway.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setenv(f"DEEPHEART_{agent.upper()}_BASE_URL", f"http://127.0.0.1:{gateway.server_port}")
        monkeypatch.setenv(f"DEEPHEART_{agent.upper()}_API_KEY", "controller-only-fixture-key")
        try:
            initial = runner.code("initial-code-fixture", workspace)
            review = runner.review("independent-review-fixture", workspace, rules=rules, memory=(store, reviewer))
            resumed = runner.code("rework-code-fixture", workspace, session_id=initial.session_id)
        finally:
            gateway.shutdown()
            worker.join(timeout=1)
    assert initial.summary == "Fixture success."
    assert initial.session_id is not None and initial.session_id == resumed.session_id
    assert review.decision == "approve"
    assert all(key == "controller-only-fixture-key" for _, key, _ in requests)
    assert any("alternative-agent-verified-rule" in json.dumps(body) for _, _, body in requests)
    assert "alternative-agent-verified-rule" in json.dumps(memory_replies)
    assert "should-not-cross-projects" not in json.dumps(requests)
    assert any("rework-code-fixture" in json.dumps(body) and "initial-code-fixture" in json.dumps(body)
               for _, _, body in requests)


def test_model_gateway_request_hardening_and_zero_success_cli_error(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    from deepheart.capabilities.coding.runner import (
        ToolBlockedError,
        ToolRunner,
    )
    from deepheart.runtime.models.gateway import (
        _LAST_CAPABILITY_DIAGNOSTICS,
        _Endpoint,
        _claude_request,
        _gemini_request,
        _model_request,
    )

    claude_ep = _Endpoint(urlsplit("https://api.example.invalid/v1"), "k", "claude")
    assert "anthropic-beta" not in claude_ep.auth_headers({"anthropic-beta": "context-1m-2025-08-07"})

    with pytest.raises(ValueError, match="inline text content"):
        _model_request(json.dumps({
            "model": "m",
            "input": [{"type": "function_call_output", "call_id": "1",
                       "output": [{"type": "input_text", "text": "x", "image_url": "https://x.invalid/a.png"}]}],
        }).encode(), "m")

    with pytest.raises(ValueError, match="tool choice"):
        _model_request(json.dumps({
            "model": "m", "input": "hi", "tool_choice": {"type": "web_search"},
        }).encode(), "m")

    with pytest.raises(ValueError, match="tool choice"):
        _claude_request(json.dumps({
            "model": "claude-sonnet",
            "messages": [{"role": "user", "content": "hi"}],
            "tool_choice": {"type": "tool"},
        }).encode(), "claude-sonnet")

    with pytest.raises(ValueError, match="inline messages"):
        _gemini_request(json.dumps({
            "contents": [{"role": "user", "parts": [{"fileData": {"fileUri": "gs://bucket/x"}}]}],
        }).encode(), "gemini-pro")

    with pytest.raises(ValueError, match="system instructions"):
        _gemini_request(json.dumps({
            "contents": [{"role": "user", "parts": [{"text": "ok"}]}],
            "systemInstruction": {"role": "system", "parts": [{"file_uri": "https://x.invalid"}]},
        }).encode(), "gemini-pro")

    injected = json.loads(_gemini_request(json.dumps({
        "contents": [{"role": "user", "parts": [{"text": "ok"}]}],
    }).encode(), "gemini-pro"))
    assert injected["generationConfig"]["maxOutputTokens"] == 16_384

    clamped = json.loads(_gemini_request(json.dumps({
        "contents": [{"role": "user", "parts": [{"text": "ok"}]}],
        "generationConfig": {"maxOutputTokens": 999_999},
    }).encode(), "gemini-pro"))
    assert clamped["generationConfig"]["maxOutputTokens"] == 16_384

    count_only = json.loads(_gemini_request(json.dumps({
        "contents": [{"role": "user", "parts": [{"text": "ok"}]}],
    }).encode(), "gemini-pro", require_generation_config=False))
    assert "generationConfig" not in count_only

    @contextmanager
    def fake_capability(*_args, **_kwargs):
        try:
            yield tmp_path / "model.sock", tmp_path
        finally:
            _LAST_CAPABILITY_DIAGNOSTICS.value = {
                "upstream_rate_limited": True,
                "dispatched_requests": 1,
                "successful_responses": 0,
                "unresolved": False,
            }

    class FakeSandbox:
        def run(self, *_args, **_kwargs):
            return SimpleNamespace(returncode=1, output="")

    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", "https://api.example.invalid/v1")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "secret-key")
    monkeypatch.setattr("deepheart.capabilities.coding.runner._model_capability", fake_capability)
    runner = ToolRunner(tmp_path / "state", FakeSandbox(), tmp_path / "codex", "m", "m")
    with pytest.raises(ToolBlockedError, match="before completing an admitted model request"):
        runner._invoke("hi", tmp_path, None, tmp_path / "home", "m")
