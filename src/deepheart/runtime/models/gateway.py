"""Controller-side model gateway for scoped agent requests."""

from __future__ import annotations

import math
import http.client
import json
import os
import socket
import socketserver
import sqlite3
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from select import select
from typing import Literal
from urllib.parse import SplitResult, urlsplit

from deepheart.runtime.sandbox import ToolBlockedError
from deepheart.runtime.storage.store import EffectNotStarted, EffectStore, IndeterminateEffect, submission_digest

from .model_router import BudgetLimit, ModelRequest, ModelSpend, ModelUnavailable, TokenUsage, is_count_tokens_path
from .model_usage import ModelUsageObserver


_AgentName = Literal["codex", "claude", "agy"]
_MAX_MODEL_REQUEST = 6 * 1024**2
_MAX_MODEL_RESPONSE = 16 * 1024**2
_MAX_MODEL_CALLS = 24
_MODEL_PATH = "/v1/responses"
_CLAUDE_PATHS = {"/v1/messages", "/v1/messages/count_tokens"}
_LOCAL_TOOLS = {"function", "custom"}
_LOCAL_ITEMS = {"message", "reasoning", "function_call", "function_call_output", "custom_tool_call",
                "custom_tool_call_output", "compaction"}
_REQUEST_FIELDS = {"model", "instructions", "input", "tools", "tool_choice", "parallel_tool_calls", "reasoning",
                   "stream", "include", "prompt_cache_key", "text", "max_output_tokens"}


@dataclass(frozen=True)
class _Endpoint:
    url: SplitResult
    api_key: str = field(repr=False)
    protocol: _AgentName = "codex"

    @classmethod
    def from_environment(cls, protocol: _AgentName = "codex") -> _Endpoint:
        prefix = {"codex": "DEEPHEART_MODEL", "claude": "DEEPHEART_CLAUDE", "agy": "DEEPHEART_AGY"}[protocol]
        raw = os.getenv(f"{prefix}_BASE_URL", "")
        key = os.getenv(f"{prefix}_API_KEY", "")
        try:
            url = urlsplit(raw)
            hostname = url.hostname
            _ = url.port
        except ValueError:
            raise ToolBlockedError(f"{prefix}_BASE_URL is invalid") from None
        if (not hostname or url.username is not None or url.password is not None or url.query or url.fragment
                or (url.scheme != "https" and not (url.scheme == "http" and hostname == "127.0.0.1"))):
            raise ToolBlockedError(f"configure {prefix}_BASE_URL as an HTTPS API base URL or an explicit "
                                   "http://127.0.0.1 gateway")
        if not key or not key.isascii() or any(not 32 < ord(character) < 127 for character in key):
            raise ToolBlockedError(f"configure a scoped {prefix}_API_KEY in the controller environment")
        return cls(url, key, protocol)

    def route(self, path: str, model: str) -> str | None:
        prefix = self.url.path.rstrip("/")
        if self.protocol == "codex":
            return prefix + "/responses" if path == _MODEL_PATH else None
        if self.protocol == "claude":
            target = path.removesuffix("?beta=true")
            return prefix + path if target in _CLAUDE_PATHS else None
        routes = {f"/v1beta/models/{model}:generateContent", f"/v1beta/models/{model}:countTokens",
                  f"/v1beta/models/{model}:streamGenerateContent?alt=sse"}
        return prefix + path if path in routes else None

    def auth_headers(self, headers=None) -> dict[str, str]:
        if self.protocol == "codex":
            return {"Authorization": f"Bearer {self.api_key}"}
        if self.protocol == "agy":
            return {"x-goog-api-key": self.api_key}
        return {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}


_FORBIDDEN_OPENAI_KEYS = frozenset({"image_url", "file_url", "file_id", "input_file", "input_image"})
_FORBIDDEN_GEMINI_KEYS = frozenset({"fileData", "file_data", "fileUri", "file_uri", "inlineData", "inline_data"})
_GEMINI_GEN_KEYS = frozenset({
    "temperature", "topP", "topK", "maxOutputTokens", "stopSequences",
    "responseMimeType", "responseSchema", "responseJsonSchema", "thinkingConfig", "candidateCount",
})


def _contains_forbidden_keys(node: object, forbidden: frozenset[str]) -> bool:
    if isinstance(node, dict):
        return any(key in forbidden or _contains_forbidden_keys(value, forbidden) for key, value in node.items())
    if isinstance(node, list):
        return any(_contains_forbidden_keys(item, forbidden) for item in node)
    return False


def _validate_openai_tool_choice(choice: object) -> bool:
    if choice is None or (isinstance(choice, str) and choice in {"auto", "none", "required"}):
        return True
    if not isinstance(choice, dict):
        return False
    kind = choice.get("type")
    if kind in {"function", "custom"}:
        return isinstance(choice.get("name"), str) and bool(choice["name"]) and set(choice) <= {"type", "name"}
    if kind == "allowed_tools":
        tools = choice.get("tools")
        return (
            choice.get("mode") in {"auto", "none", "required"}
            and isinstance(tools, list)
            and all(isinstance(t, dict) and t.get("type") in _LOCAL_TOOLS and isinstance(t.get("name"), str) for t in tools)
            and set(choice) <= {"type", "mode", "tools"}
        )
    return False


def _validate_openai_output_item(item: dict) -> bool:
    kind = item.get("type")
    if _contains_forbidden_keys(item, _FORBIDDEN_OPENAI_KEYS):
        return False
    if kind == "message":
        content = item.get("content")
        if isinstance(content, str):
            return True
        return isinstance(content, list) and all(
            isinstance(part, dict)
            and part.get("type") in {"input_text", "output_text", "refusal"}
            and isinstance(part.get("refusal" if part.get("type") == "refusal" else "text"), str)
            for part in content
        )
    if kind in {"function_call_output", "custom_tool_call_output"}:
        out = item.get("output")
        if isinstance(out, str):
            return True
        return isinstance(out, list) and all(
            isinstance(part, dict)
            and part.get("type") in {"input_text", "output_text", "text"}
            and isinstance(part.get("text"), str)
            for part in out
        )
    return True


def _local_tool(tool: object) -> bool:
    if not isinstance(tool, dict):
        return False
    if tool.get("type") == "namespace":
        members = tool.get("tools")
        return isinstance(members, list) and all(isinstance(member, dict) and member.get("type") in _LOCAL_TOOLS
                                                for member in members)
    return tool.get("type") in _LOCAL_TOOLS


def _model_request(raw: bytes, expected_model: str) -> bytes:
    request = json.loads(raw)
    if not isinstance(request, dict) or request.get("model") != expected_model:
        raise ValueError("model is outside this operation's capability")
    if any(request.get(key) for key in ("background", "previous_response_id", "conversation")):
        raise ValueError("remote background work or existing sessions are outside this capability")
    tools = request.get("tools", [])
    if not isinstance(tools, list) or not all(_local_tool(tool) for tool in tools):
        raise ValueError("provider-hosted tools are outside this capability")
    if "tool_choice" in request and not _validate_openai_tool_choice(request["tool_choice"]):
        raise ValueError("tool choice is outside this capability")
    include = request.get("include", [])
    if not isinstance(include, list) or any(item != "reasoning.encrypted_content" for item in include):
        raise ValueError("provider account resources are outside this capability")
    items = request.get("input")
    if not isinstance(items, (str, list)):
        raise ValueError("model input must be text or inline conversation items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or item.get("type") not in _LOCAL_ITEMS:
                raise ValueError("model input must contain inline conversation items")
            if not _validate_openai_output_item(item):
                raise ValueError("model input must use inline text content")
    output = {key: value for key, value in request.items() if key in _REQUEST_FIELDS}
    limit = output.get("max_output_tokens", 16_384)
    if type(limit) is not int or limit < 1:
        raise ValueError("invalid output token limit")
    output["max_output_tokens"] = min(limit, 16_384)
    output["store"] = False
    return json.dumps(output, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _claude_content(content: object, *, plain: bool = False) -> bool:
    if isinstance(content, str):
        return True
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            return False
        kind = block.get("type")
        if kind == "tool_result" and not plain:
            if not _claude_content(block.get("content", ""), plain=True):
                return False
        elif kind not in ({"text"} if plain else {"text", "thinking", "redacted_thinking", "tool_use"}):
            return False
    return True


def _validate_claude_tool_choice(choice: object) -> bool:
    if not isinstance(choice, dict):
        return False
    kind = choice.get("type")
    if kind not in {"auto", "any", "none", "tool"}:
        return False
    allowed = {"type", "disable_parallel_tool_use"} | ({"name"} if kind == "tool" else set())
    if not set(choice) <= allowed:
        return False
    if kind == "tool" and (not isinstance(choice.get("name"), str) or not choice["name"]):
        return False
    if "disable_parallel_tool_use" in choice and type(choice["disable_parallel_tool_use"]) is not bool:
        return False
    return True


def _claude_request(raw: bytes, model: str) -> bytes:
    request = json.loads(raw)
    if not isinstance(request, dict) or request.get("model") != model:
        raise ValueError("model is outside this operation's capability")
    messages = request.get("messages")
    if not isinstance(messages, list) or not all(isinstance(message, dict)
            and message.get("role") in {"user", "assistant", "system"} and _claude_content(message.get("content"))
            for message in messages):
        raise ValueError("model input must be inline messages")
    if not _claude_content(request.get("system", ""), plain=True):
        raise ValueError("system instructions must be inline text")
    tools = request.get("tools", [])
    if not isinstance(tools, list) or not all(isinstance(tool, dict) and tool.get("type", "custom") == "custom"
            and isinstance(tool.get("name"), str) and isinstance(tool.get("input_schema"), dict) for tool in tools):
        raise ValueError("provider-hosted tools are outside this capability")
    if "tool_choice" in request and not _validate_claude_tool_choice(request["tool_choice"]):
        raise ValueError("tool choice is outside this capability")
    fields = {"model", "messages", "system", "tools", "tool_choice", "stream", "stop_sequences", "thinking",
              "max_tokens", "temperature", "top_p", "top_k", "output_config", "context_management"}
    output = {key: value for key, value in request.items() if key in fields}
    if "max_tokens" in output:
        limit = output["max_tokens"]
        if type(limit) is not int or limit < 1:
            raise ValueError("invalid output token limit")
        output["max_tokens"] = min(limit, 16_384)
    return json.dumps(output, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _gemini_content(content: object) -> bool:
    if not isinstance(content, dict) or not isinstance(content.get("parts"), list):
        return False
    fields = {"text", "thought", "thoughtSignature", "functionCall", "functionResponse"}
    return all(
        isinstance(part, dict)
        and set(part) <= fields
        and not _contains_forbidden_keys(part, _FORBIDDEN_GEMINI_KEYS)
        for part in content["parts"]
    )


def _gemini_request(raw: bytes, model: str, *, require_generation_config: bool = True) -> bytes:
    request = json.loads(raw)
    if not isinstance(request, dict) or request.get("model", f"models/{model}") not in (model, f"models/{model}"):
        raise ValueError("model is outside this operation's capability")
    contents = request.get("contents")
    if not isinstance(contents, list) or not all(_gemini_content(content) for content in contents):
        raise ValueError("model input must be inline messages")
    if "systemInstruction" in request and not _gemini_content(request["systemInstruction"]):
        raise ValueError("system instructions must be inline text")
    tools = request.get("tools", [])
    if not isinstance(tools, list) or not all(isinstance(tool, dict) and set(tool) <= {"functionDeclarations"}
                                               for tool in tools):
        raise ValueError("provider-hosted tools are outside this capability")
    fields = {"contents", "systemInstruction", "tools", "toolConfig", "generationConfig"}
    output = {key: value for key, value in request.items() if key in fields}
    if "generationConfig" in output or require_generation_config:
        raw_config = output.get("generationConfig", {})
        if not isinstance(raw_config, dict) or set(raw_config) - _GEMINI_GEN_KEYS:
            raise ValueError("invalid generation settings")
        config = dict(raw_config)
        limit = config.get("maxOutputTokens", 16_384)
        if type(limit) is not int or limit < 1:
            raise ValueError("invalid output token limit")
        config["maxOutputTokens"] = min(limit, 16_384)
        output["generationConfig"] = config
    return json.dumps(output, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


_LAST_CAPABILITY_DIAGNOSTICS = threading.local()


class _ModelServer(socketserver.TCPServer):
    address_family = getattr(socket, "AF_UNIX", socket.AF_UNSPEC)

    def __init__(
        self, address: Path, endpoint: _Endpoint, model: str, timeout: float, *, spend: ModelSpend | None = None,
        connect_timeout: float = 10, first_byte_timeout: float = 45, idle_timeout: float = 30,
        receipts: tuple[EffectStore, str] | None = None,
        routing: ModelRequest | None = None, alternatives: tuple[ModelSpend, ...] = (),
    ) -> None:
        self.endpoint = endpoint
        self.model = model
        self.spend = spend
        self.receipts = receipts
        self.routing = routing
        self.alternatives = alternatives
        self.deadline = time.monotonic() + timeout
        self.remaining_requests = _MAX_MODEL_CALLS
        self.reservation_seq = 0
        self.dispatched_requests = 0
        self.successful_responses = 0
        self.state_lock = threading.Lock()
        self.upstream_rate_limited = False
        self.connect_timeout = connect_timeout
        self.first_byte_timeout = first_byte_timeout
        self.idle_timeout = idle_timeout
        self.revoked = threading.Event()
        self.unresolved = False
        self.upstream: socket.socket | None = None
        super().__init__(str(address), _ModelHandler)

    def handle_error(self, request: object, client_address: object) -> None:
        # Do not dump HTTP request or credential context to controller logs.
        pass

    def revoke(self) -> None:
        self.revoked.set()
        connection = self.upstream
        if connection:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class _ModelHandler(BaseHTTPRequestHandler):
    server: _ModelServer
    protocol_version = "HTTP/1.1"
    timeout = 5

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        self.close_connection = True
        lengths = self.headers.get_all("Content-Length") or []
        if (len(lengths) != 1 or not lengths[0].isdecimal() or len(lengths[0]) > 8
                or not 0 < int(lengths[0]) <= _MAX_MODEL_REQUEST or self.headers.get("Transfer-Encoding")):
            self.send_error(413, "invalid model request size")
            return
        try:
            length = int(lengths[0])
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete model request")
            endpoint = self.server.endpoint
            upstream_path = endpoint.route(self.path, self.server.model)
            if upstream_path is None:
                self.send_error(404, "method or path outside model capability")
                return
            if endpoint.protocol == "agy":
                body = _gemini_request(raw, self.server.model, require_generation_config=not is_count_tokens_path(upstream_path))
            else:
                validate = _model_request if endpoint.protocol == "codex" else _claude_request
                body = validate(raw, self.server.model)
        except (ValueError, TypeError, RecursionError, TimeoutError):
            self.send_error(400, "model request outside capability")
            return
        if self.server.unresolved:
            self.send_error(409, "model request has an unresolved outcome and cannot be sent again")
            return
        remaining = self.server.deadline - time.monotonic()
        if self.server.revoked.is_set() or self.server.upstream_rate_limited or remaining <= 0:
            self.send_error(429, "model capability exhausted")
            return
        if self.server.remaining_requests <= 0:
            if endpoint.protocol == "claude" and self.server.receipts is None:
                self.send_error(403, "model capability request limit exhausted")
            else:
                self.send_error(429, "model capability exhausted")
            return
        self.server.remaining_requests -= 1
        if self.server.receipts is None:
            self._exchange(endpoint, upstream_path, body, spend=self.server.spend)
            return

        ledger, prefix = self.server.receipts
        request = json.loads(body)
        if request.get("stream") is True:
            self.send_error(400, "isolated assistant model receipts require a bounded JSON response")
            return
        signature = submission_digest([upstream_path, request])
        try:
            result = self._recorded_exchange(endpoint, upstream_path, body, request, ledger, prefix, signature)
        except EffectNotStarted:
            self.send_error(502, "configured model gateway unavailable before dispatch")
            return
        except IndeterminateEffect:
            self.send_error(409, "model request has an unresolved outcome and cannot be sent again")
            return
        if result["status"] != 200:
            self.send_error(result["status"], result["error"])
            return
        if "body" not in result:
            self.send_error(410, "completed model response expired under task retention")
            return
        payload = result["body"].encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _recorded_exchange(self, endpoint, path, body, request, ledger, prefix, signature):
        primary = self.server.spend
        candidates = (primary, *self.server.alternatives)
        attempts = []
        for index, spend in enumerate(candidates):
            key = signature if index == 0 else signature + "/candidate/" + submission_digest(spend.spec.id)
            attempts.append((index, spend, key, ledger.operation_status(prefix + key)))
        # Replaying an attempt that previously skipped an unavailable primary
        # must not dispatch that primary if its cooldown has since expired.
        last_started = max((index for index, _, _, status in attempts if status is not None), default=0)
        active = None
        if primary is not None and self.server.routing is not None:
            try:
                active = {item.id for item in primary.router.candidates(self.server.routing, protocol="internal")}
            except (BudgetLimit, ModelUnavailable):
                active = set()
        result = {"status": 429, "error": "no configured assistant model is currently available"}
        last_not_started: EffectNotStarted | None = None
        for index, spend, key, status in attempts[last_started:]:
            identifier = prefix + key
            if status != "completed" and ledger.operations_count(prefix, status="pending"):
                raise IndeterminateEffect("a previous model request has an unresolved outcome")
            if status in {None, "ready"}:
                if active is not None and spend is not None and spend.spec.id not in active:
                    continue
                if status is None and ledger.operations_count(prefix) >= _MAX_MODEL_CALLS:
                    return {"status": 429, "error": "model operation exhausted its durable request limit"}
            candidate_body = body if index == 0 else _model_request(
                json.dumps({**request, "model": spend.spec.name}).encode("utf-8"), spend.spec.name,
            )
            try:
                result = ledger.execute(identifier, {"sha256": signature}, lambda _: self._exchange(
                    endpoint, path, candidate_body, receipt=key, spend=spend,
                ))
            except EffectNotStarted as exc:
                if self.server.revoked.is_set() or time.monotonic() >= self.server.deadline:
                    raise
                last_not_started = exc
                continue
            last_not_started = None
            if not result.get("admission_rejected"):
                return result
        if last_not_started is not None:
            raise last_not_started
        return result

    @contextmanager
    def _upstream_wait(self, spend: ModelSpend | None, limit: float) -> Iterator[float]:
        remaining = self.server.deadline - time.monotonic()
        if remaining <= 0 or self.server.revoked.is_set():
            raise TimeoutError("model capability closed before upstream I/O")
        try:
            yield min(limit, remaining)
        except TimeoutError:
            if limit < remaining:
                self._note_upstream_timeout(spend)
            raise

    def _note_upstream_timeout(self, spend: ModelSpend | None) -> None:
        if spend is None:
            return
        # A downstream EOF can arrive while we are still blocked in an upstream read.
        try:
            ready, _, _ = select([self.connection], [], [], 0)
            if ready and not self.connection.recv(1, socket.MSG_PEEK):
                return
        except (OSError, ValueError):
            return
        if not self.server.revoked.is_set() and time.monotonic() < self.server.deadline:
            spend.router.note_timeout(spend.spec.id)

    def _exchange(self, endpoint: _Endpoint, upstream_path: str, body: bytes, *,
                  spend: ModelSpend | None, receipt: str | None = None):
        remaining = self.server.deadline - time.monotonic()

        def fail(status: int, message: str):
            if receipt is not None:
                return {"status": status, "error": message}
            self.send_error(status, message)
            return None

        if remaining <= 0 or self.server.revoked.is_set():
            if receipt is not None:
                raise EffectNotStarted("model capability closed before dispatch")
            return fail(429, "model capability exhausted")
        reservation = None
        if spend is not None:
            try:
                if receipt is not None:
                    key = receipt
                else:
                    with self.server.state_lock:
                        key = self.server.reservation_seq
                        self.server.reservation_seq += 1
                body, reservation = spend.reserve(
                    key, body, path=upstream_path, allow_reopen_released=receipt is not None,
                )
            except BudgetLimit as exc:
                if receipt is not None:
                    raise EffectNotStarted("model request exceeds its configured spending limit") from exc
                return fail(429, "model request exceeds its configured spending limit")
            except (sqlite3.Error, ValueError) as exc:
                if receipt is not None:
                    raise EffectNotStarted("model billing reservation is unavailable") from exc
                return fail(503, "model billing reservation is unavailable")
            if not reservation.created:
                if receipt is not None:
                    raise IndeterminateEffect("model request already has a billing reservation")
                return fail(409, "model request was already reserved")
        connection_class = http.client.HTTPSConnection if endpoint.url.scheme == "https" else http.client.HTTPConnection
        connection = None
        sent_headers = False
        dispatch_started = False
        try:
            with self._upstream_wait(spend, self.server.connect_timeout) as timeout:
                connection = connection_class(endpoint.url.hostname, endpoint.url.port, timeout=timeout)
                connection.connect()
            sock = connection.sock
            self.server.upstream = sock
            if self.server.revoked.is_set():
                raise TimeoutError("model capability closed before dispatch")
            headers = {
                "Content-Type": "application/json", "Accept": "text/event-stream, application/json",
                "Connection": "close", **endpoint.auth_headers(self.headers),
            }
            remaining = self.server.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("model operation deadline elapsed before dispatch")
            sock.settimeout(min(self.server.first_byte_timeout, remaining))
            dispatch_started = True
            with self.server.state_lock:
                self.server.dispatched_requests += 1
            connection.request("POST", upstream_path, body=body, headers=headers)
            with self._upstream_wait(spend, self.server.first_byte_timeout) as timeout:
                sock.settimeout(timeout)
                upstream = connection.getresponse()
            if upstream.status != 200:
                status = upstream.status if 400 <= upstream.status < 600 else 502
                if status == 504:
                    self._note_upstream_timeout(spend)
                    if receipt is None:
                        self.server.unresolved = True
                if reservation is not None and status in {400, 401, 403, 404, 422, 429}:
                    spend.router.budget.release(reservation.id)
                if status == 429:
                    if receipt is None:
                        self.server.upstream_rate_limited = True
                        if spend is not None and endpoint.protocol != "claude":
                            self.server.remaining_requests = 0
                    if spend is not None:
                        spend.router.note_rate_limit(spend.spec.id)
                if receipt is not None and (status >= 500 or status in {408, 409}):
                    raise IndeterminateEffect("model gateway reported an unresolved request")
                if status == 429 and receipt is not None:
                    return {"status": 429, "error": "configured model gateway rejected admission", "admission_rejected": True}
                if status in {401, 403} and receipt is not None:
                    raise EffectNotStarted(f"model gateway rejected request credentials ({status})")
                return fail(status, "configured model gateway returned an error")
            content_type = upstream.headers.get_content_type()
            if receipt is not None and content_type != "application/json":
                raise IndeterminateEffect("model gateway did not return a replayable JSON response")
            if content_type not in {"text/event-stream", "application/json"}:
                return fail(502, "model gateway returned unexpected content")
            recorded = bytearray() if receipt is not None else None
            if recorded is None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                sent_headers = True
            observation = ModelUsageObserver(endpoint.protocol, content_type) if reservation is not None else None
            received = 0
            while not self.server.revoked.is_set():
                remaining = self.server.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("model operation deadline elapsed during response")
                if upstream.isclosed():
                    chunk = b""
                else:
                    with self._upstream_wait(spend, self.server.idle_timeout) as timeout:
                        sock.settimeout(timeout)
                        chunk = upstream.read1(64 * 1024)
                if not chunk:
                    if upstream.length is not None and upstream.length > 0:
                        raise http.client.IncompleteRead(b"")
                    with self.server.state_lock:
                        self.server.successful_responses += 1
                    if reservation is not None:
                        if is_count_tokens_path(upstream_path):
                            spend.router.budget.settle(reservation.id, TokenUsage(0, 0))
                        elif observation is not None:
                            usage = observation.finish()
                            if usage is not None:
                                spend.router.budget.settle(reservation.id, usage)
                    if recorded is not None:
                        response = recorded.decode("utf-8")
                        if type(json.loads(response)) is not dict:
                            raise ValueError("model gateway did not return a JSON object")
                        return {"status": 200, "body": response}
                    self.wfile.write(b"0\r\n\r\n")
                    return None
                received += len(chunk)
                if received > _MAX_MODEL_RESPONSE:
                    raise ValueError("model gateway response exceeded its cap")
                if observation is not None:
                    observation.feed(chunk)
                if recorded is None:
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                else:
                    recorded.extend(chunk)
            raise TimeoutError("model capability closed before the reply was complete")
        except (OSError, http.client.HTTPException, sqlite3.Error, ValueError) as exc:
            if not dispatch_started and isinstance(exc, TimeoutError):
                local_abort = self.server.revoked.is_set() or time.monotonic() >= self.server.deadline
                if receipt is not None:
                    if local_abort:
                        raise EffectNotStarted("model capability closed before dispatch") from exc
                    # The reservation is released in finally. Preserve admission failover and durable 502 semantics.
                    return {"status": 502, "error": "configured model gateway unavailable before dispatch",
                            "admission_rejected": True}
                return fail(502, "configured model gateway unavailable before dispatch")
            if receipt is not None:
                if not dispatch_started:
                    raise EffectNotStarted("configured model gateway unavailable before dispatch") from exc
                raise IndeterminateEffect("model response delivery is unresolved") from exc
            if dispatch_started and isinstance(exc, TimeoutError):
                self.server.unresolved = True
            if not sent_headers:
                self.send_error(502, "configured model gateway unavailable")
        finally:
            if connection is not None:
                connection.close()
            self.server.upstream = None
            if reservation is not None and not dispatch_started:
                spend.router.budget.release(reservation.id)


def _gateway_timeout(setting: str, default: float) -> float:
    try:
        duration = float(os.getenv(setting, str(default)))
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError
    except ValueError:
        raise ToolBlockedError(f"{setting} requires positive finite seconds") from None
    return duration


@contextmanager
def _model_capability(
    endpoint: _Endpoint, model: str, timeout: float, *, spend: ModelSpend | None = None,
    receipts: tuple[EffectStore, str] | None = None,
    routing: ModelRequest | None = None, alternatives: tuple[ModelSpend, ...] = (),
) -> Iterator[tuple[Path, Path]]:
    with tempfile.TemporaryDirectory(prefix="deepheart-cap-", dir="/tmp") as dirname:
        directory = Path(dirname)
        address = directory / "model.sock"
        try:
            server = _ModelServer(
                address, endpoint, model, timeout, spend=spend, receipts=receipts, routing=routing, alternatives=alternatives,
                connect_timeout=_gateway_timeout("DEEPHEART_MODEL_CONNECT_TIMEOUT", 10),
                first_byte_timeout=_gateway_timeout("DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT", 45),
                idle_timeout=_gateway_timeout("DEEPHEART_MODEL_STREAM_IDLE_TIMEOUT", 30),
            )
        except OSError as exc:
            raise ToolBlockedError("could not create the model capability socket") from exc
        # handle_request() is bounded by poll interval. A provider that does not
        # respond need not keep the worker or its process alive after a timeout.
        stop = threading.Event()
        server.timeout = 0.1

        def serve() -> None:
            while not stop.is_set():
                server.handle_request()

        worker = threading.Thread(target=serve, daemon=True)
        with server:
            worker.start()
            try:
                yield address, directory
            finally:
                stop.set()
                server.revoke()
                worker.join(timeout=0.2)
                _LAST_CAPABILITY_DIAGNOSTICS.value = {
                    "upstream_rate_limited": server.upstream_rate_limited,
                    "dispatched_requests": server.dispatched_requests,
                    "successful_responses": server.successful_responses,
                    "unresolved": server.unresolved,
                }
