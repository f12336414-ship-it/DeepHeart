import http.client
import json
import os
import socket
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from deepheart.capabilities.assistant.assistance import choose_role
from deepheart.runtime.models.client import configured_model
from deepheart.runtime.models.gateway import _Endpoint, _MODEL_PATH, _model_capability
from deepheart.runtime.models.model_router import BudgetLimit, BudgetStore, ModelBill, ModelRequest, ModelRouter, ModelSpec, ModelUnavailable, TokenUsage
from deepheart.runtime.models.model_usage import ModelUsageObserver


def spec(id, *, tier="workhorse", provider="a", protocol="codex", capabilities=("tools", "structured"), priority=1, rate="1"):
    return ModelSpec(id, id, provider, protocol, tier, frozenset(capabilities), 100, 20, rate, rate, priority=priority)


def test_selection_respects_capabilities_tier_rework_429_and_background_budget(tmp_path):
    now = 1000.0
    budget = BudgetStore(tmp_path / "models.sqlite", daily=".001", clock=lambda: now)
    standard = spec("balanced")
    alternate = spec("cross-review", provider="b", priority=2)
    reasoning = spec("reasoning", tier="reasoning", rate="2")
    cheap = spec("cheap", tier="fast", rate=".1")
    visual = spec("vision", tier="vision", capabilities=("tools", "vision"))
    router = ModelRouter((standard, alternate, reasoning, cheap, visual), budget, clock=lambda: now)
    request = ModelRequest("job", "coder", required=frozenset({"tools", "structured"}))
    assert router.prepare(request, protocol="codex").spec == standard
    assert router.prepare(replace(request, rework=True), protocol="codex").spec == reasoning
    assert router.prepare(replace(request, previous_provider="a"), protocol="codex").spec == alternate
    assert router.prepare(replace(request, explicit_model="cheap"), protocol="codex").spec == cheap
    assert router.prepare(replace(request, required=frozenset({"vision"})), protocol="codex").spec == visual
    with pytest.raises(ModelUnavailable):
        router.prepare(replace(request, min_context=101), protocol="codex")
    router.note_rate_limit(standard.id, seconds=30)
    assert ModelRouter(router.models, budget, clock=lambda: now).prepare(request, protocol="codex").spec == alternate
    now += 31
    budget.reserve("known-exposure", standard, TokenUsage(800, 0))
    assert router.prepare(replace(request, priority=3), protocol="codex").spec == cheap
    assert router.prepare(request, protocol="codex").spec == standard


def test_model_accounting_preserves_known_zero_and_indicates_missing_usage(tmp_path):
    path = tmp_path / "models.sqlite"
    model = spec("fixture")
    budget = BudgetStore(path)
    requests = {op: json.dumps([op, 1]) for op in ("zero", "metered", "older", "uncertain")}
    for request in requests.values():
        budget.reserve(request, model, TokenUsage(20, 5))
    budget.settle(requests["zero"], TokenUsage(0, 0))
    budget.settle(requests["metered"], TokenUsage(8, 2, 1, 2))
    budget.settle(requests["older"], TokenUsage(3, 2))
    with sqlite3.connect(path) as conn:
        request = conn.execute("SELECT request FROM model_billing WHERE request_id = ?", (requests["older"],)).fetchone()[0]
        conn.execute("UPDATE model_billing SET usage = NULL, request = ? WHERE request_id = ?",
                     (json.dumps(json.loads(request)[:9]), requests["older"]))

    assert budget.read_accounting(path, ["zero"]).settled_usage == TokenUsage(0, 0)
    assert budget.read_accounting(path, ["unmetered"]).settled_usage is None
    ops = ["metered", "metered", "zero", "older", "uncertain", "unmetered"]
    accounting = budget.read_accounting(path, ops)
    assert accounting.settled_usage == TokenUsage(8, 2, 1, 2)
    assert accounting.incomplete_usage_operations == 3
    assert accounting.bills_by_operation == {
        "zero": (ModelBill("fixture", 0, None),), "metered": (ModelBill("fixture", 10, None),),
        "older": (ModelBill("fixture", 5, None),), "uncertain": (ModelBill("fixture", None, 25),), "unmetered": (),
    }
    assert budget.read_charges(path, ops) == (15, "USD", 1)

    released = json.dumps(["metered", 2])
    budget.reserve(released, spec("released"), TokenUsage(20, 5))
    budget.release(released)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE model_billing SET request = 'null' WHERE request_id = ?", (requests["metered"],))
    metered = budget.read_accounting(path, ["metered"])
    assert metered.bills_by_operation == {"metered": (ModelBill(None, 10, None),)}
    assert (metered.settled_cost, metered.unresolved_bills) == (10, 0)


def test_budget_reservation_is_atomic_durable_and_day_month_follow_billing_timezone(tmp_path):
    now = datetime(2026, 11, 30, 15, 59, tzinfo=UTC).timestamp()
    db = tmp_path / "budget.sqlite"
    options = dict(timezone="Asia/Shanghai", daily=".0002", monthly=".0003", clock=lambda: now)
    budget = BudgetStore(db, **options)
    model = spec("paid")

    def claim(index):
        store = BudgetStore(db, **options)
        try:
            return store.reserve(str(index), model, TokenUsage(80, 20))
        except BudgetLimit:
            return None

    with ThreadPoolExecutor(max_workers=8) as workers:
        won = [receipt for receipt in workers.map(claim, range(8)) if receipt]
    assert len(won) == 2
    first, second = won
    assert budget.status().day == "2026-11-30" and budget.status().month_reserved_or_spent == 200
    assert not budget.reserve(first.id, model, TokenUsage(80, 20)).created
    with pytest.raises(ValueError):
        budget.reserve(first.id, model, TokenUsage(79, 20))
    assert budget.settle(first.id, TokenUsage(10, 5)) == 15
    assert budget.settle(first.id, TokenUsage(10, 5)) == 15
    with pytest.raises(ValueError):
        budget.settle(first.id, TokenUsage(11, 5))
    assert budget.status().day_reserved_or_spent == 115
    # A request without proof remains charged at its full reservation across worker restart.
    assert BudgetStore(db, **options).status().day_reserved_or_spent == 115
    now += 120
    assert budget.status().day == "2026-12-01" and budget.status().month_reserved_or_spent == 0
    assert budget.settle(second.id, TokenUsage(0, 0)) == 0


@pytest.mark.parametrize(("protocol", "wire", "expected"), [
    ("codex", [
        {"type": "response.completed", "response": {"usage": {"input_tokens": 10, "output_tokens": 5,
                                                                  "input_tokens_details": {"cached_tokens": 2}}}},
    ], TokenUsage(10, 5, 2)),
    ("claude", [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3, "cache_read_input_tokens": 4,
                                                           "cache_creation_input_tokens": 5, "output_tokens": 1}}},
        {"type": "message_delta", "usage": {"output_tokens": 7}}, {"type": "message_stop"},
    ], TokenUsage(12, 7, 4, 5)),
    ("agy", [
        {"candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 3,
         "thoughtsTokenCount": 2, "totalTokenCount": 13, "cachedContentTokenCount": 4}},
    ], TokenUsage(8, 5, 4)),
])
def test_stream_usage_observation_is_provider_specific(protocol, wire, expected):
    stream = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in wire)
    observer = ModelUsageObserver(protocol, "text/event-stream")
    for cursor in range(0, len(stream), 7):
        observer.feed(stream[cursor:cursor + 7])
    assert observer.finish() == expected


def test_langchain_model_cannot_dispatch_when_concurrent_reservation_fills_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", "https://test.invalid/v1")
    monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "test-only")
    monkeypatch.setenv("ALL_PROXY", "socks5://unapproved.invalid:1080")
    budget = BudgetStore(tmp_path / "budget.sqlite", daily=".00012")
    model_spec = spec("metered", protocol="internal")
    router = ModelRouter((model_spec,), budget)
    model = configured_model(router=router, routing=ModelRequest("run", "intake", required=frozenset()))
    called = []

    def fake_generate(*args, **kwargs):
        called.append(True)
        result = AIMessage(content="test", usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})
        return ChatResult(generations=[ChatGeneration(message=result)])

    monkeypatch.setattr(type(model), "_generate", fake_generate)
    assert model.invoke("only fixture").content == "test"
    assert budget.status().day_reserved_or_spent == 15
    with pytest.raises(BudgetLimit):
        model.invoke("budget is full before provider call")
    assert called == [True]


def test_native_structured_intake_fallback_handles_only_provider_rate_limit(tmp_path, monkeypatch):
    called = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name = request["model"]
            called.append((self.path, name, request["max_output_tokens"]))
            if name == "primary":
                status = 429
                payload = {"error": {"message": "rate limited", "code": "rate_limit_exceeded"}}
            else:
                status = 200
                payload = {"id": "resp_fixture", "object": "response", "created_at": 1, "status": "completed", "model": name,
                           "output": [{"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                                       "content": [{"type": "output_text", "annotations": [],
                                                    "text": json.dumps({"role": "analyst", "focus": "fixture"})}]}],
                           "usage": {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 0},
                                     "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 13}}
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    budget = BudgetStore(tmp_path / "budget.sqlite", daily=".00012")
    router = ModelRouter((spec("primary", protocol="internal"), spec("fallback", protocol="internal", priority=2)), budget)
    routing = ModelRequest("intake-op", "intake", required=frozenset({"structured"}))
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        monkeypatch.setenv("DEEPHEART_MODEL_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setenv("DEEPHEART_MODEL_API_KEY", "test-only")
        try:
            model = configured_model(router=router, routing=routing)
            assert choose_role("question", allowed=frozenset({"analyst"}), model=model, routing=routing, router=router).role == "analyst"
        finally:
            server.shutdown()
            worker.join()
    assert called == [("/v1/responses", "primary", 20), ("/v1/responses", "fallback", 20)]
    assert budget.status().day_reserved_or_spent == 13
    assert router.provider_for(routing.operation_id) == "a"
    with pytest.raises(BudgetLimit):
        router.prepare(routing, protocol="internal")


@pytest.mark.skipif(os.name != "posix", reason="Model gateway uses a Unix socket")
def test_gateway_releases_pre_admission_429_but_holds_interrupted_stream(tmp_path, monkeypatch):
    actions = []
    stream_done = threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            actions.append((data["input"], data["max_output_tokens"]))
            if data["input"] == "refuse":
                self.send_error(429)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"type":"response.in_progress"}\n\n')
                self.wfile.flush()
                stream_done.wait(2)

    class UnixClient(http.client.HTTPConnection):
        def __init__(self, address):
            super().__init__("deepheart", timeout=3)
            self.address = address

        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(str(self.address))

    monkeypatch.setenv("DEEPHEART_MODEL_STREAM_IDLE_TIMEOUT", "0.1")
    primary = spec("quota-bound")
    fallback = spec("available", priority=2)
    budget = BudgetStore(tmp_path / "budget.sqlite", daily=".00012")
    router = ModelRouter((primary, fallback), budget)
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        endpoint = _Endpoint(urlsplit(f"http://127.0.0.1:{server.server_port}/v1"), "fixture-token")
        try:
            rejected = router.prepare(ModelRequest("first", "coder"), protocol="codex")
            with _model_capability(endpoint, rejected.spec.name, 3, spend=rejected) as (address, _):
                client = UnixClient(address)
                try:
                    client.request("POST", _MODEL_PATH, json.dumps({"model": rejected.spec.name, "input": "refuse"}))
                    assert client.getresponse().status == 429
                finally:
                    client.close()
            assert budget.status().day_reserved_or_spent == 0

            accepted = router.prepare(ModelRequest("second", "coder"), protocol="codex")
            assert accepted.spec == fallback
            with _model_capability(endpoint, accepted.spec.name, 3, spend=accepted) as (address, _):
                client = UnixClient(address)
                try:
                    client.request("POST", _MODEL_PATH, json.dumps({"model": accepted.spec.name, "input": "slow"}))
                    stream = client.getresponse()
                    assert stream.status == 200
                    with pytest.raises(http.client.IncompleteRead):
                        stream.read()
                finally:
                    client.close()
            assert budget.status().day_reserved_or_spent == 120
        finally:
            stream_done.set()
            server.shutdown()
            worker.join()
    assert actions == [("refuse", 20), ("slow", 20)]


def test_budget_reopen_count_tokens_zero_cost_and_p3_fast_tier_filter(tmp_path):
    from deepheart.runtime.models.model_router import (
        BudgetStore,
        ModelRequest,
        ModelRouter,
        ModelSpec,
        TokenUsage,
        is_count_tokens_path,
    )

    budget = BudgetStore(tmp_path / "models.sqlite", daily="10.00")
    fast_spec = ModelSpec(
        id="fast", name="Fast", provider="provider-a", protocol="agy", tier="fast",
        capabilities=frozenset({"tools"}), context_tokens=200_000, max_output_tokens=8192,
        input_per_million="1.0", output_per_million="1.0", priority=1,
    )
    work_spec = ModelSpec(
        id="work", name="Work", provider="provider-b", protocol="agy", tier="workhorse",
        capabilities=frozenset({"tools"}), context_tokens=200_000, max_output_tokens=8192,
        input_per_million="5.0", output_per_million="5.0", priority=1,
    )
    router = ModelRouter([work_spec, fast_spec], budget, background_threshold="0.5")

    first = budget.reserve("req-1", fast_spec, TokenUsage(100, 100))
    assert first.created and first.status == "reserved"
    budget.release(first.id)
    assert budget.reserve("req-1", fast_spec, TokenUsage(100, 100), allow_reopen_released=False).status == "released"
    reopened = budget.reserve("req-1", fast_spec, TokenUsage(100, 100), allow_reopen_released=True)
    assert reopened.status == "reserved"
    budget.release(reopened.id)

    assert is_count_tokens_path("/v1beta/models/gemini:countTokens")
    assert is_count_tokens_path("/v1/messages/count_tokens?beta=true")
    spend = router.prepare(ModelRequest("op-count", "coder"), protocol="agy")
    raw_body = b'{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}'
    forwarded, count_res = spend.reserve(1, raw_body, path="/v1beta/models/gemini:countTokens")
    assert forwarded == raw_body and count_res.amount == 0

    budget.reserve('["op-pending", 1]', work_spec, TokenUsage(100, 100))
    assert router.provider_for("op-pending") == "provider-b"

    # Consume 6 USD (> 0.5 * 10.00 threshold) so P3 near-limit restricts candidates to fast tier when available.
    filler = budget.reserve("req-near", work_spec, TokenUsage(1, 1))
    budget.settle(filler.id, TokenUsage(600_000, 600_000))
    selected = router.candidates(ModelRequest("p3-op", "analyst", priority=3), protocol="agy")
    assert [spec.id for spec in selected] == ["fast"]
