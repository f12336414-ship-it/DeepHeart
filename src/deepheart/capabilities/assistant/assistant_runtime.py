"""Run one internal DeepAgents hop behind the Linux sandbox and scoped MCP tools."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from threading import Event, Thread

import deepheart

from .assistance import AgentDecision, _FORMAT_TOOLS
from deepheart.runtime.errors import LeaseLost
from deepheart.runtime.models.client import assistant_model_selection
from deepheart.runtime.models.model_router import MAX_ASSISTANT_MODEL_CANDIDATES, ModelRequest, ModelRouter, ModelSpend, ModelUnavailable
from deepheart.runtime.models.gateway import _Endpoint, _gateway_timeout, _model_capability
from deepheart.runtime.sandbox import AssistantMounts, LinuxSandbox, ToolBlockedError, ToolExecutionError
from deepheart.runtime.storage.store import ArtifactStore, EffectConflict, EffectStore, IndeterminateEffect, submission_digest

_TOOL_SOCKET = "/run/deepheart-tools.sock"
_MODEL_SOCKET = "/run/deepheart-model.sock"
_MAX_MCP_BODY = 256 * 1024
_MAX_TOOL_CALLS = 64
_TOOL_CALL_ID = "fastbot.tool_call_id"
_LEGACY_TOOL_REPLAY = "fastbot.legacy_tool_replay"
_CHECKPOINT_ROOT = "assistant-checkpoints"
_DELIVERY_PROMPT = (
    "End this hop with a single terminal tool call. When the answer is ready, submit it with a native call to "
    "finish_task. Put the complete user-facing answer in summary and cite the artifact IDs you actually read "
    "in artifact_ids. Use an empty artifact_ids list only if no artifacts were supplied and no document evidence "
    "was found. Chat text, including printed tool names or JSON, leaves the task incomplete."
)
_BOOTSTRAP = """
import sys
sys.path[:0] = ['/opt/deepheart/runtime', *sys.argv[1:]]
from deepheart.capabilities.assistant.assistant_runtime import run_child
run_child()
"""


def read_assistant_receipt(artifacts: ArtifactStore, task_id: str, operation_id: str) -> dict | None:
    identifier = assistant_operation_key(operation_id)
    try:
        receipt = artifacts.read(task_id, identifier, max_bytes=256 * 1024)
    except KeyError:
        return None
    if receipt.filename != "assistant-result.json":
        return None
    return AgentDecision.model_validate_json(receipt.content).model_dump()


def assistant_operation_key(operation_id: str) -> str:
    return hashlib.sha256(b"fastbot-assistant-receipt\0" + operation_id.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AssistantJournal:
    effects: EffectStore
    state_dir: Path
    task_id: str
    operation_id: str

    @property
    def _key(self) -> str:
        return assistant_operation_key(self.operation_id)

    @cached_property
    def legacy(self) -> bool:
        legacy = self.state_dir / _CHECKPOINT_ROOT / self._key
        current = assistant_checkpoint_root(self.state_dir, self.task_id) / self._key
        old_receipts = self.effects.operations_count(f"fastbot-assistant/{self._key}/")
        using_legacy = bool(old_receipts or legacy.exists() or legacy.is_symlink())
        if using_legacy and (current.exists() or current.is_symlink() or
                             self.effects.operations_count(f"{assistant_task_prefix(self.task_id)}{self._key}/")):
            raise IndeterminateEffect("Both legacy and current assistant checkpoints exist for this hop")
        return using_legacy

    @property
    def prefix(self) -> str:
        if self.legacy:
            return f"fastbot-assistant/{self._key}/"
        return f"{assistant_task_prefix(self.task_id)}{self._key}/"

    @property
    def checkpoint(self) -> Path:
        if self.legacy:
            return self.state_dir / _CHECKPOINT_ROOT / self._key
        return assistant_checkpoint_root(self.state_dir, self.task_id) / self._key

    def verify_known(self) -> None:
        if self.effects.operations_count(self.prefix, status="pending"):
            raise IndeterminateEffect("A model or tool call in this assistant hop has an unresolved outcome")

    def tool_operation_id(self, call_id: str) -> str:
        return self.prefix + "tool/call/" + submission_digest(call_id)

    def invoke_tool(self, identifier: str, request: dict, action: Callable[[str], object], *, recover_legacy: bool = False):
        self.verify_known()
        if self.effects.operation_status(identifier) is None:
            alias_id = self.prefix + "tool-alias/" + identifier.rsplit("/", 1)[-1]
            old_identifier = self.prefix + "tool/" + submission_digest(request)
            if recover_legacy or self.effects.operation_status(alias_id) is not None:
                found, result = self.effects.read_completed_alias(alias_id, old_identifier, request, bind=recover_legacy)
                if found:
                    return result
            if self.effects.operations_count(self.prefix + "tool/") >= _MAX_TOOL_CALLS:
                raise ToolBlockedError("Tool limit reached")
        return self.effects.execute(identifier, request, action)

    def evidence(self) -> tuple[set[str], set[str]]:
        """Recover read authority from controller receipts, never from child checkpoint data."""
        read_ids: set[str] = set()
        documents: set[str] = set()
        for request, value in self.effects.completed_operations(self.prefix + "tool/"):
            if request["name"] not in {"read_artifact", "search_documents"}:
                continue
            try:
                fields = json.loads(value)
            except (ValueError, TypeError):
                continue
            if request["name"] == "read_artifact" and "text" in fields:
                read_ids.add(request["arguments"]["artifact_id"])
            if request["name"] == "search_documents" and fields.get("evidence_id"):
                documents.add(fields["evidence_id"])
                read_ids.add(fields["evidence_id"])
        return read_ids, documents


def assistant_checkpoint_root(state_dir: Path, task_id: str) -> Path:
    return state_dir / _CHECKPOINT_ROOT / hashlib.sha256(task_id.encode("utf-8")).hexdigest()


def assistant_task_prefix(task_id: str) -> str:
    return f"fastbot-assistant/{hashlib.sha256(task_id.encode('utf-8')).hexdigest()}/"


def run_assistant(
    *, name: str, routing: ModelRequest, router: ModelRouter | None, system_prompt: str,
    initial: dict, tools: Sequence, artifacts: ArtifactStore, task_id: str, operation_id: str,
    control: Callable[[], object], cancel: Event | None, journal: AssistantJournal, resume: bool = False,
) -> dict:
    sandbox = LinuxSandbox(bwrap=Path(os.getenv("DEEPHEART_BWRAP_BIN", "/usr/bin/bwrap")))
    sandbox.cancel_event = cancel
    sandbox.preflight()
    try:
        system_python = subprocess.run(
            ["/usr/bin/python3", "-I", "-S", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
            cwd="/", env={}, capture_output=True, check=True, text=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolBlockedError("the isolated assistant cannot check its system Python runtime") from exc
    if system_python != f"{sys.version_info.major}.{sys.version_info.minor}":
        raise ToolBlockedError("DeepHeart and /usr/bin/python3 must use the same major and minor Python version")
    timeout = _gateway_timeout("DEEPHEART_ASSISTANT_TIMEOUT", 600)
    endpoint = _Endpoint.from_environment()
    checkpoint = journal.checkpoint
    if resume:
        sandbox.fence_assistant(checkpoint, legacy=journal.legacy)
    journal.verify_known()
    if any(path.is_symlink() or path.is_junction() for path in (checkpoint, checkpoint.parent, checkpoint.parent.parent)):
        raise ToolBlockedError("isolated assistant checkpoint must use a private controller directory")
    checkpoint.parent.parent.mkdir(mode=0o700, exist_ok=True)
    checkpoint.parent.mkdir(mode=0o700, exist_ok=True)
    checkpoint.mkdir(mode=0o700, exist_ok=True)
    if not checkpoint.is_dir() or checkpoint.stat().st_mode & 0o077:
        raise ToolBlockedError("isolated assistant checkpoint directory must be private (mode 0700)")
    def plan_route(_operation_id):
        if router is None:
            model, _ = assistant_model_selection()
            return {"model": model, "endpoint": endpoint.url.geturl(), "model_id": None, "max_tokens": None}
        # The candidate limit is applied when recording a new route; saved routes retain their receipt keys.
        models = router.candidates(routing, protocol="internal")[:MAX_ASSISTANT_MODEL_CANDIDATES]
        primary = models[0]
        return {"model": primary.name, "endpoint": endpoint.url.geturl(), "model_id": primary.id,
                "max_tokens": primary.max_output_tokens, "candidates": [_model_identity(spec) for spec in models],
                "required_tool_choice": all("tool_choice" in spec.capabilities for spec in models)}

    # Select against current availability before reserving configuration for a
    # first attempt. A failed preflight never leaves an ambiguous operation.
    settings_id = journal.prefix + "settings"
    if journal.effects.operation_status(settings_id) is None:
        selected = plan_route(settings_id)
        settings = journal.effects.execute(settings_id, {}, lambda _: selected)
    else:
        settings = journal.effects.execute(settings_id, {}, plan_route)
    required_tool_choice = settings.get("required_tool_choice", False)
    model = settings["model"]
    spend = None
    alternatives = ()
    if settings["endpoint"] != endpoint.url.geturl() or (settings["model_id"] is None) != (router is None):
        raise ToolBlockedError("restore the original assistant model gateway before resuming")
    if router is None:
        if model != assistant_model_selection()[0]:
            raise ToolBlockedError("restore the original assistant model before resuming")
    else:
        by_id = {spec.id: spec for spec in router.models}
        candidates = settings.get("candidates")
        if candidates is None:
            spec = by_id.get(settings["model_id"])
            if spec is None or spec.name != model or spec.max_output_tokens != settings["max_tokens"]:
                raise ToolBlockedError("restore the original assistant model before resuming")
            candidates = [_model_identity(spec)]
        selected = tuple(by_id.get(item["id"]) for item in candidates)
        for spec, expected in zip(selected, candidates, strict=True):
            expected = {**expected, "capabilities": [item for item in expected["capabilities"] if item != "tool_choice"]}
            if (spec is None or not spec.enabled or _model_identity(spec) != expected
                    or (required_tool_choice and "tool_choice" not in spec.capabilities)):
                raise ToolBlockedError("restore the originally authorized assistant model candidates before resuming")
        if routing.explicit_model is not None and (len(selected) != 1 or selected[0].id != routing.explicit_model):
            raise ModelUnavailable("the pinned assistant candidate does not match the explicit model")
        spends = tuple(ModelSpend(router, spec, routing.operation_id) for spec in selected)
        spend, *alternatives = spends
    # Mount packages only. Isolated Python skips .pth files, user modules and
    # PYTHONPATH, and receives the dependency paths explicitly.
    dependencies = tuple(dict.fromkeys(Path(path).resolve() for path in sys.path
                                      if path and Path(path).name == "site-packages" and Path(path).is_dir()))
    if not dependencies:
        raise ToolBlockedError("install DeepHeart dependencies in a dedicated Python environment")
    record_id = assistant_operation_key(operation_id)

    def record(decision: AgentDecision) -> None:
        artifacts.put(task_id, "assistant-result.json", decision.model_dump_json(), artifact_id=record_id)

    control_errors: list[BaseException] = []
    with _model_capability(endpoint, model, timeout, spend=spend,
                           receipts=(journal.effects, journal.prefix + "model/"),
                           routing=routing if spend else None, alternatives=tuple(alternatives)) as (model_socket, directory):
        startup = {"name": name, "model": model, "system_prompt": system_prompt, "initial": initial,
                   "timeout": timeout, "max_tokens": spend.spec.max_output_tokens if spend else None,
                   "python": list(sys.version_info[:2]), "required_tool_choice": required_tool_choice}
        workspace = directory / "workspace"
        workspace.mkdir(mode=0o700)
        with _tool_capability(directory / "tools.sock", tools, record, control, journal,
                              resume=resume, control_errors=control_errors) as tool_socket:
            result = sandbox.run(
                ["/usr/bin/python3", "-I", "-S", "-c", _BOOTSTRAP,
                 *(f"/opt/deepheart/deps/{index}" for index in range(len(dependencies)))],
                workspace, assistant=AssistantMounts(Path(deepheart.__file__).resolve().parent, dependencies, tool_socket, checkpoint),
                capability=model_socket, timeout=timeout, prompt=json.dumps(startup, ensure_ascii=False),
            )
    if control_errors:
        raise control_errors[0]
    decision = read_assistant_receipt(artifacts, task_id, operation_id)
    if decision is not None:
        return decision
    journal.verify_known()
    if result.returncode:
        raise ToolExecutionError("isolated assistant stopped before a validated delivery")
    return AgentDecision(kind="failure", summary="The assistant did not produce a structured delivery").model_dump()


def _model_identity(spec) -> dict:
    return {"id": spec.id, "name": spec.name, "provider": spec.provider, "protocol": spec.protocol,
            "context_tokens": spec.context_tokens, "max_tokens": spec.max_output_tokens,
            # The optional wire behavior is pinned independently in the hop's settings.
            "capabilities": sorted(spec.capabilities - {"tool_choice"})}


@contextmanager
def _tool_capability(
    address: Path, tools: Sequence, record: Callable[[AgentDecision], None], control: Callable[[], object],
    journal: AssistantJournal, *, resume: bool = False, control_errors: list[BaseException] | None = None,
) -> Iterator[Path]:
    import anyio
    import uvicorn
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    by_name = {item.name: item for item in tools}
    server = Server("DeepHeart read-only hop")
    calls = 0
    sealed_by = None
    gate = anyio.Lock()
    active = Event()
    active.set()
    requests = 0

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=item.name, description=item.description, inputSchema=item.args_schema.model_json_schema())
                for item in tools]

    @server.call_tool()
    async def call_tool(tool_name, arguments):
        nonlocal calls, sealed_by
        async with gate:
            if tool_name not in by_name or not active.is_set() or calls >= _MAX_TOOL_CALLS:
                return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="Tool unavailable")])
            calls += 1
            try:
                def check_control() -> None:
                    try:
                        control()
                    except LeaseLost:
                        raise
                    except Exception as exc:
                        # Control cancellation interrupts (e.g. RelayCancelled) are propagated back to the caller.
                        if type(exc).__name__ == "RelayCancelled":
                            raise
                        raise

                check_control()
                meta = server.request_context.meta
                metadata = (meta.model_extra if meta is not None else None) or {}
                call_id = metadata.get(_TOOL_CALL_ID)
                if not isinstance(call_id, str) or not (1 <= len(call_id) <= 256) or not call_id.isprintable():
                    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="Invalid tool call ID")])
                identifier = journal.tool_operation_id(call_id)
                if sealed_by is not None and identifier != sealed_by:
                    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="Tool unavailable")])
                request = {"name": tool_name, "arguments": arguments}
                recover_legacy = resume and metadata.get(_LEGACY_TOOL_REPLAY) is True

                def execute():
                    return journal.invoke_tool(identifier, request, lambda _: by_name[tool_name].invoke(arguments),
                                               recover_legacy=recover_legacy)

                result = await anyio.to_thread.run_sync(execute, abandon_on_cancel=True)
                check_control()
                if tool_name in _FORMAT_TOOLS and active.is_set() and sealed_by is None:
                    record(AgentDecision.model_validate_json(result))
                    sealed_by = identifier
            except BaseException as exc:
                if isinstance(exc, LeaseLost) or type(exc).__name__ == "RelayCancelled":
                    active.clear()
                    if control_errors is not None:
                        control_errors.append(exc)
                    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="Task control interrupted")])
                if isinstance(exc, IndeterminateEffect):
                    active.clear()
                    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="Tool outcome unresolved")])
                if isinstance(exc, EffectConflict):
                    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="Conflicting tool call ID")])
                if isinstance(exc, ToolBlockedError):
                    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=str(exc))])
                if isinstance(exc, Exception):
                    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="Tool request failed")])
                raise
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return [types.TextContent(type="text", text=text)]

    manager = StreamableHTTPSessionManager(app=server, stateless=True, json_response=True)
    started = Event()

    async def app(scope, receive, send):
        nonlocal requests
        if scope["type"] == "lifespan":
            async with manager.run():
                await receive()
                await send({"type": "lifespan.startup.complete"})
                started.set()
                await receive()
                await send({"type": "lifespan.shutdown.complete"})
            return
        headers = dict(scope["headers"])
        length = headers.get(b"content-length", b"0")
        if (scope["path"] != "/mcp" or scope["method"] not in {"POST", "GET"}
                or b"transfer-encoding" in headers or not length.isdigit() or len(length) > 7
                or (scope["method"] == "POST" and b"content-length" not in headers)
                or int(length) > _MAX_MCP_BODY or requests >= 2 * _MAX_TOOL_CALLS):
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b"MCP request rejected"})
            return
        requests += 1
        await manager.handle_request(scope, receive, send)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(address))
        address.chmod(0o600)
        listener.listen(8)
        config = uvicorn.Config(app, ws="none", access_log=False, log_config=None, lifespan="on",
                                limit_concurrency=8, timeout_graceful_shutdown=1, proxy_headers=False)
        service = uvicorn.Server(config)
        worker = Thread(target=service.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            if not started.wait(5):
                raise ToolBlockedError("the isolated assistant MCP capability did not start")
            yield address
        finally:
            active.clear()
            service.should_exit = True
            worker.join(timeout=2)


def _tool_signature(call) -> str:
    return submission_digest({"name": call["name"], "arguments": call["args"]})


def _checkpoint_tool_calls(snapshot) -> tuple[dict[str, str], set[str]]:
    """Identify calls already delivered and the unfinished calls eligible for legacy receipt recovery."""
    from langchain_core.messages import AIMessage, ToolMessage

    messages = snapshot.values.get("messages", [])
    delivered = {message.tool_call_id for message in messages if isinstance(message, ToolMessage)}
    models = [message for message in messages if isinstance(message, AIMessage)]
    history = {call["id"]: _tool_signature(call) for message in models for call in message.tool_calls
               if call["id"] and call["id"] in delivered}
    if "tools" not in snapshot.next or not models:
        return history, set()
    used = set(history.values())
    pending = {call["id"] for call in models[-1].tool_calls
               if call["id"] and call["id"] not in history and _tool_signature(call) not in used}
    return history, pending


def run_child() -> None:
    settings = json.load(sys.stdin)
    if list(sys.version_info[:2]) != settings["python"]:
        raise SystemExit(78)
    try:
        import anyio
        import httpx
        from langchain.agents.middleware import wrap_model_call, wrap_tool_call
        from langchain_core.messages import ToolMessage
        from langchain_core.tools import StructuredTool
        from langchain_openai import ChatOpenAI
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        from langgraph.errors import GraphRecursionError
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        from .assistance import create_readonly_agent, register_readonly_harness
    except ImportError:
        raise SystemExit(78) from None

    async def invoke():
        timeout = settings["timeout"]
        register_readonly_harness(settings["model"])
        async with (
            httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=_MODEL_SOCKET), trust_env=False,
                              timeout=timeout) as model_http,
            httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=_TOOL_SOCKET), trust_env=False,
                              timeout=timeout) as tool_http,
            streamable_http_client("http://localhost/mcp", http_client=tool_http, terminate_on_close=False) as streams,
            ClientSession(streams[0], streams[1]) as remote,
            AsyncSqliteSaver.from_conn_string("/checkpoint/graph.sqlite") as saver,
        ):
            await remote.initialize()
            tool_call_id: ContextVar[str] = ContextVar("deepheart_tool_call_id")
            legacy_replay: set[str] = set()
            history: dict[str, str] = {}

            @wrap_tool_call
            async def capture_tool_call(request, handler):
                identity = request.tool_call["id"]
                if identity in history and history[identity] != _tool_signature(request.tool_call):
                    return ToolMessage(content="Conflicting tool call ID", status="error", tool_call_id=identity,
                                       name=request.tool_call["name"])
                token = tool_call_id.set(identity)
                try:
                    return await handler(request)
                finally:
                    tool_call_id.reset(token)

            def adapt(schema):
                async def call(**arguments):
                    identity = tool_call_id.get()
                    result = await remote.call_tool(schema.name, arguments, meta={
                        _TOOL_CALL_ID: identity, _LEGACY_TOOL_REPLAY: identity in legacy_replay or identity in history,
                    })
                    return "\n".join(part.text for part in result.content if part.type == "text")

                return StructuredTool(name=schema.name, description=schema.description or schema.name,
                                      args_schema=schema.inputSchema, coroutine=call,
                                      return_direct=schema.name in _FORMAT_TOOLS)

            tools = [adapt(schema) for schema in (await remote.list_tools()).tools]
            model = ChatOpenAI(model=settings["model"], api_key="deepheart-operation-capability",
                               base_url="http://localhost/v1", use_responses_api=True, store=False,
                               max_retries=0, max_tokens=settings["max_tokens"], timeout=timeout,
                               http_async_client=model_http, disable_streaming=True)
            middleware = [capture_tool_call]
            system_prompt = settings["system_prompt"]
            if settings.get("required_tool_choice"):
                @wrap_model_call
                async def require_tool_call(request, handler):
                    return await handler(request.override(tool_choice="required"))

                middleware.append(require_tool_call)
                system_prompt = f"{system_prompt}\n\n{_DELIVERY_PROMPT}"
            graph = create_readonly_agent(model=model, name=settings["name"], tools=tools,
                                          system_prompt=system_prompt, checkpointer=saver,
                                          has_skill="pinned_skills" in settings["initial"], tool_middleware=middleware)
            config = {"configurable": {"thread_id": "hop"}, "recursion_limit": 16}
            previous = await graph.aget_state(config)
            history, legacy_replay = _checkpoint_tool_calls(previous)
            try:
                await graph.ainvoke(None if previous.values else settings["initial"], config, durability="sync")
            except GraphRecursionError:
                pass

    anyio.run(invoke, backend="asyncio")
