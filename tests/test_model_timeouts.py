import asyncio
import http.client
import json
import os
import socket
import socketserver
import sqlite3
from contextlib import contextmanager, suppress
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from openai import APIStatusError, APITimeoutError

from deepheart.capabilities.assistant.assistance import choose_role
from deepheart.capabilities.acp_shared import answer_text
from deepheart.capabilities.assistant import acp_adapter
from deepheart.capabilities.assistant.acp_adapter import AcpAssistantAdapter
from deepheart.runtime.acp import AcpBlockedError, AcpExecutionError, AcpTurnTimeout
from deepheart.runtime.models.client import _ModelBudgetCallback, configured_model
from deepheart.runtime.models.gateway import _Endpoint, _MODEL_PATH, _ModelHandler, _model_capability
from deepheart.runtime.models.model_router import BudgetStore, ModelRequest, ModelRouter, ModelSpec, ModelSpend, ModelUnavailable
from deepheart.runtime.storage.store import EffectStore


@pytest.mark.parametrize("interruption", ["shutdown-error", "shutdown-result", "user-cancel"])
def test_interrupted_tool_selection_survives_worker_restart(tmp_path, monkeypatch, interruption):
    from deepheart.workflows import connector_selection, worker

    def new_worker(name):
        return worker.CodingWorker(tmp_path, name, lambda: pytest.fail("unexpected tool execution"), pool="light")

    first = new_worker("before-restart")
    task = first.queue.submit({"choose_tool": True, "bot_id": "analyst", "request": "Ask a test question"})
    shutdown = Event()
    monkeypatch.setattr(worker, "_SHUTDOWN_GRACE_SECONDS", 0)
    monkeypatch.setattr(worker, "_CONTROL_SECONDS", .01)
    clarification = {"tool": "clarify", "arguments": {"question": "Which report?"}}

    def interrupted(root, stores, task, cancel, model_factory):
        if interruption == "user-cancel":
            first.queue.cancel(task.task_id)
        else:
            shutdown.set()
        assert cancel.wait(3)
        if interruption == "shutdown-result":
            return clarification
        raise AcpExecutionError("planning stopped")

    monkeypatch.setattr(connector_selection, "select_tool", interrupted)
    result = first.run_once(shutdown=shutdown)
    assert result.status == ("cancelled" if interruption == "user-cancel" else "queued")
    assert "tool_call" not in result.payload
    second = new_worker("after-restart")
    monkeypatch.setattr(connector_selection, "select_tool", lambda *_: clarification)
    if interruption == "user-cancel":
        assert second.run_once() is None
    else:
        resumed = second.run_once()
        assert resumed.task_id == task.task_id and resumed.status == "paused"
        assert resumed.pause_detail["summary"] == "Which report?"
        assert second.run_once() is None


def test_anonymous_acp_retry_preamble_is_not_a_user_answer_or_a_failed_plan():
    warning = '⚠ API error (attempt 1): request failed: Post "https://example.invalid/chat": EOF'
    noisy = warning + "\r\n\r\n" + warning.replace("1", "2") + "\n"
    assert answer_text(SimpleNamespace(text=noisy + "A-52")) == "A-52"
    assert not answer_text(SimpleNamespace(text=noisy))
    quoted = "原始记录\n" + warning
    assert answer_text(SimpleNamespace(text=quoted)) == quoted
    response = SimpleNamespace(text=noisy + '{"tool":"conversation"}', stop_reason="end_turn")
    client = SimpleNamespace(profile=SimpleNamespace(timeout_seconds=60), preflight=lambda: None,
                             run_turn=lambda *args, **kwargs: response)
    assert AcpAssistantAdapter(client).select_tool("sys", "question") == {"tool": "conversation"}


@pytest.mark.parametrize("fault", ["timeout", "handshake_timeout", "json", "both_timeout", "cancel", "blocked"])
def test_acp_tool_free_planning_recovers_once_without_repeating_work(fault):
    attempts, stop = [], Event()

    def run_turn(request, *, permission_handler, cancel_event):
        assert permission_handler.policy == "deny_all" and cancel_event is stop
        if attempts:
            assert 45 < request.timeout_seconds <= 600
        else:
            assert 0 < request.timeout_seconds <= 45
        assert all(previous.cwd != request.cwd for previous in attempts)
        attempts.append(request)
        if fault == "blocked":
            raise AcpBlockedError("authorization required")
        if fault == "handshake_timeout" and len(attempts) == 1:
            raise AcpBlockedError("timed out opening session") from TimeoutError()
        if fault == "cancel":
            stop.set()
            raise AcpTurnTimeout("deadline")
        if fault == "both_timeout" or (fault == "timeout" and len(attempts) == 1):
            raise AcpTurnTimeout("deadline")
        text = "{" if fault == "json" and len(attempts) == 1 else '{"tool":"conversation"}'
        return SimpleNamespace(text=text, stop_reason="end_turn")

    client = SimpleNamespace(profile=SimpleNamespace(timeout_seconds=600), preflight=lambda: None, run_turn=run_turn)
    adapter = AcpAssistantAdapter(client)
    if fault == "blocked":
        with pytest.raises(AcpBlockedError):
            adapter.select_tool("system", "request", cancel_event=stop)
        assert len(attempts) == 1
    elif fault == "cancel":
        with pytest.raises(AcpExecutionError, match="取消"):
            adapter.select_tool("system", "request", cancel_event=stop)
        assert len(attempts) == 1
    elif fault == "both_timeout":
        with pytest.raises(AcpTurnTimeout):
            adapter.select_tool("system", "request", cancel_event=stop)
        assert len(attempts) == 2
    else:
        assert adapter.select_tool("system", "request", cancel_event=stop) == {"tool": "conversation"}
        assert len(attempts) == 2 and attempts[0].prompt == attempts[1].prompt == "request"


def test_planning_retry_honors_callers_remaining_timeout(monkeypatch):
    now, limits = [10.0], []
    monkeypatch.setattr(acp_adapter, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def run_turn(request, **kwargs):
        limits.append(request.timeout_seconds)
        now[0] += 8
        return SimpleNamespace(stop_reason="end_turn", text="invalid" if len(limits) == 1 else "{}")

    client = SimpleNamespace(profile=SimpleNamespace(timeout_seconds=600), preflight=lambda: None, run_turn=run_turn)
    assert AcpAssistantAdapter(client).select_tool("system", "request", timeout_seconds=12) == {}
    assert limits == [12, 4]


def test_tool_selection_shares_one_short_deadline_without_limiting_document_turns(monkeypatch):
    now, calls = [100.0], []
    monkeypatch.setattr(acp_adapter, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def run_turn(request, **kwargs):
        calls.append(request)
        if len(calls) == 1:
            now[0] += request.timeout_seconds
            raise AcpTurnTimeout("slow route")
        return SimpleNamespace(stop_reason="end_turn", text="{}")

    client = SimpleNamespace(profile=SimpleNamespace(timeout_seconds=600), preflight=lambda: None, run_turn=run_turn)
    adapter = AcpAssistantAdapter(client)
    assert adapter.select_tool("system", "request") == {}
    assert len(calls) == 2 and sum(call.timeout_seconds for call in calls) <= 60
    assert all(call.reasoning_effort == "low" for call in calls)
    assert adapter.structured_reply("system", "draft a report") == {}
    assert calls[-1].timeout_seconds == 600 and calls[-1].reasoning_effort is None


class _UnixClient(http.client.HTTPConnection):
    def __init__(self, address):
        super().__init__("deepheart", timeout=3)
        self.address = address

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.address))


@contextmanager
def _serve(server_type, handler):
    with server_type(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def provider():
    arrived, release = Event(), Event()
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = request["model"]
            calls.append(model)
            arrived.set()
            mode = self.server.mode if model == "primary" else "ok"
            if mode == "first-byte":
                release.wait(3)
                return
            if isinstance(mode, int):
                self.send_error(mode)
                return
            if mode == "idle":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if request.get("stream") else "application/json")
                self.send_header("Content-Length", "1024")
                self.end_headers()
                self.wfile.write(b'{"fixture":')
                self.wfile.flush()
                release.wait(3)
                return
            if mode == "large":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(4 * 1024**2))
                self.end_headers()
                with suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(b" " * (4 * 1024**2))
                return
            data = json.dumps({
                "id": "resp_local", "object": "response", "created_at": 1, "status": "completed", "model": model,
                "output": [{"id": "msg_local", "type": "message", "role": "assistant", "status": "completed",
                            "content": [{"type": "output_text", "annotations": [],
                                         "text": '{"role":"analyst","focus":"local"}'}]}],
                "usage": {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 3,
                          "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 13},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if mode == "delayed-body":
                release.wait(0.4)
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(data)

    with _serve(ThreadingHTTPServer, Handler) as server:
        server.mode = "first-byte"
        server.url = f"http://127.0.0.1:{server.server_port}/v1"
        server.calls, server.arrived = calls, arrived
        try:
            yield server
        finally:
            release.set()


@pytest.fixture
def stalled_tls():
    handshakes, release = [], Event()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(2)
            if self.request.recv(4096):
                handshakes.append(True)
                release.wait(2)

    with _serve(socketserver.ThreadingTCPServer, Handler) as server:
        try:
            yield f"https://127.0.0.1:{server.server_address[1]}/v1", handshakes
        finally:
            release.set()


def _routing(tmp_path, protocol):
    now = [1000.0]
    budget = BudgetStore(tmp_path / "models.sqlite", clock=lambda: now[0])
    primary = ModelSpec("primary", "primary", "provider", protocol, "workhorse",
                        frozenset({"tools", "structured"}), 100, 20, "1", "1")
    fallback = replace(primary, id="fallback", name="fallback", priority=2)
    return ModelRouter((primary, fallback), budget, clock=lambda: now[0]), now


def _check_recovery(router, path, now, protocol):
    rebooted = ModelRouter(router.models, BudgetStore(path), clock=lambda: now[0])
    request = ModelRequest("next-operation", "analyst")
    assert rebooted.prepare(request, protocol=protocol).spec.id == "fallback"
    with pytest.raises(ModelUnavailable):
        rebooted.prepare(replace(request, explicit_model="primary"), protocol=protocol)
    with pytest.raises(ModelUnavailable):
        ModelRouter(router.models[:1], rebooted.budget, clock=lambda: now[0]).prepare(request, protocol=protocol)
    now[0] += 59
    assert rebooted.prepare(request, protocol=protocol).spec.id == "fallback"
    now[0] += 1
    assert rebooted.prepare(request, protocol=protocol).spec.id == "primary"


@pytest.mark.parametrize("mode", ["first-byte", 504])
def test_sdk_does_not_retry_timeout_but_a_new_request_routes_around_it(tmp_path, monkeypatch, provider, mode):
    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", provider.url)
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "local-only")
    monkeypatch.setenv("DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT", "0.25")
    monkeypatch.setenv("DEEPHEART_MODEL_CONNECT_TIMEOUT", "2")
    provider.mode = mode
    router, now = _routing(tmp_path, "internal")
    request = ModelRequest("timed-out-sdk", "intake", required=frozenset({"structured"}))
    model = configured_model(router=router, routing=request)
    error = APITimeoutError if mode == "first-byte" else APIStatusError
    with pytest.raises(error):
        choose_role("question", allowed=frozenset({"analyst"}), model=model, router=router, routing=request)
    assert provider.calls == ["primary"]
    path = tmp_path / "models.sqlite"
    assert BudgetStore.read_accounting(path, [request.operation_id]).unresolved_bills == 1
    next_request = replace(request, operation_id="later-sdk")
    next_model = configured_model(router=router, routing=next_request)
    assert choose_role("question", allowed=frozenset({"analyst"}), model=next_model,
                       router=router, routing=next_request).role == "analyst"
    assert provider.calls == ["primary", "fallback"]
    _check_recovery(router, path, now, "internal")


def test_sdk_read_setting_extends_wait_for_response_body(tmp_path, monkeypatch, provider):
    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", provider.url)
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "local-only")
    monkeypatch.setenv("DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT", "0.15")
    monkeypatch.setenv("DEEPHEART_MODEL_CONNECT_TIMEOUT", "2")
    provider.mode = "delayed-body"
    router, now = _routing(tmp_path, "internal")
    request = ModelRequest("short", "analyst", explicit_model="primary")
    with pytest.raises(APITimeoutError):
        configured_model(router=router, routing=request).invoke("local question")
    assert provider.calls == ["primary"]

    now[0] += 60
    monkeypatch.setenv("DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT", "2")
    longer = configured_model(router=router, routing=replace(request, operation_id="longer"))
    assert json.loads(longer.invoke("local question").text)["focus"] == "local"
    assert provider.calls == ["primary", "primary"]
    path = tmp_path / "models.sqlite"
    assert BudgetStore.read_accounting(path, ["short"]).unresolved_bills == 1
    assert BudgetStore.read_accounting(path, ["longer"]).settled_cost == 13


def test_sdk_connect_setting_applies_to_local_tls_handshake(tmp_path, monkeypatch, stalled_tls):
    url, handshakes = stalled_tls
    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", url)
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "local-only")
    monkeypatch.setenv("DEEPHEART_MODEL_CONNECT_TIMEOUT", "0.2")
    monkeypatch.setenv("DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT", "2")
    router, _ = _routing(tmp_path, "internal")
    request = ModelRequest("tls-sdk", "analyst")
    with pytest.raises(APITimeoutError):
        configured_model(router=router, routing=request).invoke("local question")
    assert handshakes == [True]
    assert BudgetStore.read_accounting(tmp_path / "models.sqlite", [request.operation_id]).unresolved_bills == 1
    assert router.prepare(replace(request, operation_id="next"), protocol="internal").spec.id == "fallback"


@pytest.mark.parametrize("error_kind", ["pool", "write", "uncategorized", "client-cancel", "outer-deadline"])
def test_sdk_does_not_cool_on_local_or_unattributed_deadlines(tmp_path, error_kind):
    router, _ = _routing(tmp_path, "internal")
    routing = ModelRequest("fixture", "analyst")
    callback = _ModelBudgetCallback(router.prepare(routing, protocol="internal"))
    run = uuid4()
    callback.on_chat_model_start({}, [], run_id=run)
    request = httpx.Request("POST", "http://127.0.0.1/v1/responses")
    error = APITimeoutError(request)
    if error_kind == "pool":
        error.__cause__ = httpx.PoolTimeout("pool")
    elif error_kind == "write":
        error.__cause__ = httpx.WriteTimeout("write")
    elif error_kind == "client-cancel":
        error = asyncio.CancelledError()
    elif error_kind == "outer-deadline":
        error = TimeoutError("controller deadline")
    callback.on_llm_error(error, run_id=run)
    assert router.prepare(routing, protocol="internal").spec.id == "primary"


def _request(address, model, *, stream=False):
    client = _UnixClient(address)
    client.request("POST", _MODEL_PATH, json.dumps({"model": model, "input": "local fixture", "stream": stream}))
    return client


def _status(address, model):
    client = _request(address, model)
    try:
        response = client.getresponse()
        response.read()
        return response.status
    finally:
        client.close()


unix_gateway = pytest.mark.skipif(os.name != "posix", reason="Runner model capabilities use a Unix socket")


@unix_gateway
@pytest.mark.parametrize(("upstream_status", "next_status"), [(200, 403), (429, 429)])
def test_claude_gateway_stops_forwarding_after_call_limit_or_upstream_rate_limit(
    tmp_path, monkeypatch, provider, upstream_status, next_status,
):
    provider.mode = upstream_status if upstream_status != 200 else "ok"
    # Keep quota available after an upstream 429 so the blocked retry tests the
    # rate-limit path separately from exhausting the per-turn call count.
    monkeypatch.setattr("deepheart.runtime.models.gateway._MAX_MODEL_CALLS", 2 if upstream_status == 429 else 1)
    router, _ = _routing(tmp_path, "claude")
    spend = router.prepare(ModelRequest("quota-check", "reviewer"), protocol="claude")
    endpoint = _Endpoint(urlsplit(provider.url.removesuffix("/v1")), "local-only", "claude")
    body = json.dumps({"model": spend.spec.name, "messages": [{"role": "user", "content": "local fixture"}],
                       "max_tokens": 20})
    with _model_capability(endpoint, spend.spec.name, 5, spend=spend) as (address, _):
        for expected in (upstream_status, next_status):
            client = _UnixClient(address)
            try:
                client.request("POST", "/v1/messages", body)
                response = client.getresponse()
                assert response.status == expected
                response.read()
            finally:
                client.close()
        assert provider.calls == ["primary"]


@unix_gateway
@pytest.mark.parametrize("mode", ["first-byte", "idle", 504])
def test_recorded_gateway_keeps_timeout_receipt_and_never_sends_to_fallback(tmp_path, monkeypatch, provider, mode):
    provider.mode = mode
    monkeypatch.setenv("DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT", "0.25")
    monkeypatch.setenv("DEEPHEART_MODEL_STREAM_IDLE_TIMEOUT", "0.25")
    router, now = _routing(tmp_path, "internal")
    endpoint = _Endpoint(urlsplit(provider.url), "local-only")
    request = ModelRequest("gateway-timeout", "analyst")
    primary, fallback = router.candidates(request, protocol="internal")
    effects = EffectStore(tmp_path / "effects.sqlite")
    budget_path = tmp_path / "models.sqlite"
    with _model_capability(endpoint, primary.name, 4, spend=ModelSpend(router, primary, request.operation_id),
                           receipts=(effects, "original/model/"), routing=request,
                           alternatives=(ModelSpend(router, fallback, request.operation_id),)) as (address, _):
        assert _status(address, primary.name) == 409
        assert _status(address, primary.name) == 409
    assert provider.calls == ["primary"]
    assert effects.operations_count("original/model/", status="pending") == 1
    assert BudgetStore.read_accounting(budget_path, [request.operation_id]).unresolved_bills == 1

    later = replace(request, operation_id="later-gateway")
    spend = router.prepare(later, protocol="internal")
    with _model_capability(endpoint, spend.spec.name, 4, spend=spend,
                           receipts=(effects, "later/model/"), routing=later) as (address, _):
        assert _status(address, spend.spec.name) == 200
    assert provider.calls == ["primary", "fallback"]
    _check_recovery(router, budget_path, now, "internal")


@unix_gateway
def test_stream_timeout_blocks_unjournaled_client_redispatch(tmp_path, monkeypatch, provider):
    provider.mode = "idle"
    monkeypatch.setenv("DEEPHEART_MODEL_STREAM_IDLE_TIMEOUT", "0.2")
    router, _ = _routing(tmp_path, "codex")
    spend = router.prepare(ModelRequest("stream", "coder"), protocol="codex")
    endpoint = _Endpoint(urlsplit(provider.url), "local-only")
    with _model_capability(endpoint, spend.spec.name, 3, spend=spend) as (address, _):
        client = _request(address, spend.spec.name, stream=True)
        try:
            response = client.getresponse()
            assert response.status == 200
            with pytest.raises(http.client.IncompleteRead):
                response.read()
        finally:
            client.close()
        assert _status(address, spend.spec.name) == 409
    assert provider.calls == ["primary"]
    assert BudgetStore.read_accounting(tmp_path / "models.sqlite", [spend.operation_id]).unresolved_bills == 1
    assert router.prepare(ModelRequest("fresh", "coder"), protocol="codex").spec.id == "fallback"


@unix_gateway
@pytest.mark.parametrize("mode", ["deadline", "cancel", "revoke", 408, 503])
def test_gateway_leaves_health_alone_on_local_cancellation_or_other_errors(tmp_path, monkeypatch, provider, mode):
    provider.mode = mode if isinstance(mode, int) else "first-byte"
    cap = "1.5" if mode in {"deadline", "revoke"} else "0.25"
    monkeypatch.setenv("DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT", cap)
    router, _ = _routing(tmp_path, "codex")
    endpoint = _Endpoint(urlsplit(provider.url), "local-only")
    spend = router.prepare(ModelRequest("ordinary", "coder"), protocol="codex")
    with _model_capability(endpoint, spend.spec.name, 0.3 if mode == "deadline" else 3, spend=spend) as (address, _):
        if mode in {"cancel", "revoke"}:
            client = _request(address, spend.spec.name)
            try:
                assert provider.arrived.wait(2)
            finally:
                if mode == "cancel":
                    client.close()
            if mode == "cancel":
                assert _status(address, spend.spec.name) == 409
        else:
            assert _status(address, spend.spec.name) == (502 if mode == "deadline" else mode)
    if mode == "revoke":
        client.close()
    assert provider.calls == ["primary"]
    assert router.prepare(ModelRequest("fresh", "coder"), protocol="codex").spec.id == "primary"


@unix_gateway
@pytest.mark.parametrize("direction", ["read", "write"])
def test_downstream_io_timeout_is_not_model_health_evidence(tmp_path, monkeypatch, provider, direction):
    provider.mode = "large"
    monkeypatch.setattr(_ModelHandler, "timeout", 0.1)
    router, _ = _routing(tmp_path, "codex")
    spend = router.prepare(ModelRequest("downstream", "coder"), protocol="codex")
    endpoint = _Endpoint(urlsplit(provider.url), "local-only")
    with _model_capability(endpoint, spend.spec.name, 3, spend=spend) as (address, _):
        if direction == "read":
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(str(address))
                client.sendall(b"POST /v1/responses HTTP/1.1\r\nHost: deepheart\r\nContent-Length: 10\r\n\r\n{")
                assert client.recv(4096).startswith(b"HTTP/1.1 400")
        else:
            client = _request(address, spend.spec.name)
            try:
                assert provider.arrived.wait(2)
                assert _status(address, spend.spec.name) == 409
            finally:
                client.close()
    assert provider.calls == (["primary"] if direction == "write" else [])
    assert router.prepare(ModelRequest("fresh", "coder"), protocol="codex").spec.id == "primary"


@unix_gateway
@pytest.mark.parametrize("recorded", [False, True])
def test_tls_connect_timeout_cools_gateway_without_charging_undispatched_request(tmp_path, monkeypatch, stalled_tls, recorded):
    monkeypatch.setenv("DEEPHEART_MODEL_CONNECT_TIMEOUT", "0.2")
    protocol = "internal" if recorded else "codex"
    router, _ = _routing(tmp_path, protocol)
    request = ModelRequest("tls", "coder")
    spend = router.prepare(request, protocol=protocol)
    effects = EffectStore(tmp_path / "effects.sqlite")
    receipts = (effects, "tls/model/") if recorded else None
    url, handshakes = stalled_tls
    endpoint = _Endpoint(urlsplit(url), "local-only")
    with _model_capability(endpoint, spend.spec.name, 3, spend=spend, receipts=receipts,
                           routing=request if recorded else None) as (address, _):
        assert _status(address, spend.spec.name) == 502
        if recorded:
            assert _status(address, spend.spec.name) == 502
    assert handshakes == [True]
    with sqlite3.connect(tmp_path / "models.sqlite") as conn:
        assert conn.execute("SELECT status FROM model_billing").fetchall() == [("released",)]
    if recorded:
        assert effects.operations_count("tls/model/", status="pending") == 0
        assert effects.operations_count("tls/model/", status="completed") == 1
    assert router.prepare(ModelRequest("fresh", "coder"), protocol=protocol).spec.id == "fallback"


def test_usage_observer_handles_multiline_sse_null_deltas_and_codex_failed():
    from deepheart.runtime.models.model_usage import ModelUsageObserver

    claude = ModelUsageObserver("claude", "text/event-stream")
    claude.feed(
        b'event: message_start\n'
        b'data: {"type":"message_start",\n'
        b'data:  "message":{"usage":{"input_tokens":15,"output_tokens":0,"cache_read_input_tokens":2}}}\n\n'
        b'event: message_delta\n'
        b'data: {"type":"message_delta","usage":{"input_tokens":null,"output_tokens":7}}\n\n'
        b'event: message_stop\n'
        b'data: {"type":"message_stop"}\n\n'
    )
    usage = claude.finish()
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (17, 7, 2)

    gemini = ModelUsageObserver("agy", "text/event-stream")
    gemini.feed(
        b'data: {"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":0,"totalTokenCount":5}}\n\n'
        b'data: {"candidates":null,"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":3,"totalTokenCount":8}}\n\n'
        b'data: {"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":4,"totalTokenCount":9}}\n\n'
    )
    g_usage = gemini.finish()
    assert (g_usage.input_tokens, g_usage.output_tokens) == (5, 4)

    codex = ModelUsageObserver("codex", "text/event-stream")
    codex.feed(
        b'data: {"type":"response.failed","response":{"usage":{"input_tokens":11,"output_tokens":2,"input_tokens_details":{"cached_tokens":3}}}}\n\n'
    )
    x_usage = codex.finish()
    assert (x_usage.input_tokens, x_usage.output_tokens, x_usage.cached_tokens) == (11, 2, 3)
