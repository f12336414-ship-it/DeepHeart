"""Concrete ACP client implementation backed by the official ``acp`` SDK.

ONLY this module may import from the ``acp`` package so higher layers stay
decoupled from upstream SDK types and wire changes.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from acp import PROTOCOL_VERSION, Client, RequestError, connect_to_agent, spawn_agent_process
from acp.schema import (
    AgentMessageChunk,
    AgentThoughtChunk,
    AllowedOutcome,
    AuthCapabilities,
    ClientCapabilities,
    CurrentModeUpdate,
    DeniedOutcome,
    EnvVariable,
    FileSystemCapabilities,
    Implementation,
    ImageContentBlock,
    McpServerStdio,
    PermissionOption,
    RequestPermissionResponse,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UsageUpdate,
)

from deepheart.runtime.redaction import redact

from .protocol import (
    AcpAgentProfile,
    AcpAuthMethodSpec,
    AcpBlockedError,
    AcpClientFactory,
    AcpError,
    AcpEventHandler,
    AcpExecutionError,
    AcpQuotaError,
    AcpTurnTimeout,
    AcpPermissionHandler,
    AcpPermissionOption,
    AcpPermissionRequest,
    AcpSessionRequest,
    AcpTurnResult,
    AcpUpdateEvent,
    StaticPermissionPolicy,
    detect_acp_quota_message,
    validate_acp_session_id,
)
from .registry import AcpAgentRegistry


_MAX_ACCUMULATED_TEXT = 256 * 1024
_MAX_STDERR_BYTES = 8 * 1024
_CANCEL_POLL_SECONDS = 0.05
_T = TypeVar("_T")
_API_KEY_METHOD_IDS = frozenset(
    {"gemini-api-key", "vertex-ai", "gateway", "api-key", "api_key", "openai-api-key", "anthropic-api-key"}
)
_AUTH_REQUIRED_PATTERN = re.compile(
    r"(auth|login|credential|api[\s_-]*key|unauthenticated|unauthorized|not logged in|sign[\s_-]*in)",
    re.IGNORECASE,
)


def _is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    try:
        version = Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "microsoft" in version.lower()


def _is_wsl_interop_executable(executable: str) -> bool:
    if not _is_wsl():
        return False
    normalized = executable.strip().replace("\\", "/")
    return normalized.startswith("/mnt/") or normalized.lower().endswith((".exe", ".cmd", ".bat"))


def _acp_wire_path(path: Path, executable: str) -> str:
    resolved = str(path.resolve())
    if not _is_wsl_interop_executable(executable):
        return resolved
    try:
        proc = subprocess.run(
            ["wslpath", "-w", resolved],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            win_path = proc.stdout.strip()
            if win_path:
                return win_path
    except (OSError, subprocess.SubprocessError):
        pass
    return resolved


def _is_auth_required_error(exc: BaseException) -> bool:
    msg = str(exc)
    if _AUTH_REQUIRED_PATTERN.search(msg):
        return True
    if isinstance(exc, RequestError) and exc.code == -32000 and not msg.strip():
        return True
    return False


def _parse_sdk_auth_methods(
    raw_methods: Sequence[Any] | None,
    *,
    prefer_terminal: bool = False,
) -> tuple[AcpAuthMethodSpec, ...]:
    """Normalize SDK ``auth_methods`` while avoiding Pydantic default-discriminator skew.

    Upstream ``acp.schema.InitializeResponse.auth_methods`` uses
    ``Union[TerminalAuthMethod, AuthMethodAgent]`` where ``TerminalAuthMethod.type``
    defaults to ``"terminal"``. Entries without an explicit ``type``/``args``/``env``
    must still be treated as ``kind="agent"``.
    """
    if not raw_methods:
        return ()
    items: list[dict[str, Any]] = []
    for method in raw_methods:
        method_id = str(getattr(method, "id", "") or "").strip()
        if not method_id:
            continue
        fields_set = set(getattr(method, "model_fields_set", set()) or ())
        raw_args = getattr(method, "args", None)
        raw_env = getattr(method, "env", None)
        is_terminal = (
            ("type" in fields_set and getattr(method, "type", None) == "terminal")
            or bool(raw_args)
            or bool(raw_env)
        )
        kind: str = "terminal" if is_terminal else "agent"
        method_name = str(getattr(method, "name", "") or method_id).strip()
        raw_desc = getattr(method, "description", None)
        description = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
        field_meta = getattr(method, "field_meta", None) or {}
        lowered_id = method_id.lower()
        lowered_name = method_name.lower()
        meta_keys = {str(k).lower() for k in field_meta} if isinstance(field_meta, Mapping) else set()
        is_api_key = (
            lowered_id in _API_KEY_METHOD_IDS
            or "api-key" in lowered_id
            or "api_key" in lowered_id
            or "apikey" in lowered_id
            or "api key" in lowered_name
            or "api-key" in meta_keys
            or "gateway" in meta_keys
        )
        args_tuple = tuple(str(arg) for arg in (raw_args or ()) if isinstance(arg, str))
        env_pairs = tuple(
            (str(k), str(v))
            for k, v in (raw_env.items() if isinstance(raw_env, Mapping) else ())
        )
        items.append(
            {
                "id": method_id,
                "name": method_name,
                "description": description,
                "kind": kind,
                "args": args_tuple,
                "env": env_pairs,
                "is_api_key": is_api_key,
            }
        )

    recommended_idx: int | None = None
    non_key = [idx for idx, item in enumerate(items) if not item["is_api_key"]]
    if non_key:
        preferred_kind = "terminal" if prefer_terminal else "agent"
        for idx in non_key:
            if items[idx]["kind"] == preferred_kind:
                recommended_idx = idx
                break
        if recommended_idx is None:
            recommended_idx = non_key[0]

    return tuple(
        AcpAuthMethodSpec(
            id=item["id"],
            name=item["name"],
            description=item["description"],
            kind=item["kind"],  # type: ignore[arg-type]
            args=item["args"],
            env=item["env"],
            is_api_key=item["is_api_key"],
            recommended=(idx == recommended_idx),
        )
        for idx, item in enumerate(items)
    )


def _run_sync_in_thread(coro_factory: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
    try:
        asyncio.get_running_loop()
        in_running_loop = True
    except RuntimeError:
        in_running_loop = False

    if not in_running_loop:
        return asyncio.run(coro_factory())

    result_box: list[_T] = []
    error_box: list[BaseException] = []

    def thread_target() -> None:
        try:
            result_box.append(asyncio.run(coro_factory()))
        except BaseException as exc:  # pragma: no cover - re-raised cleanly in caller
            error_box.append(exc)

    thread = threading.Thread(target=thread_target, daemon=True)
    thread.start()
    thread.join()
    if error_box:
        raise error_box[0]
    return result_box[0]


def _redact_tail(chunks: bytearray, secrets: tuple[str, ...]) -> str:
    if not chunks:
        return ""
    text = chunks.decode("utf-8", errors="replace")
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    return redact(text).strip()


async def _drain_stderr(
    stream: asyncio.StreamReader | None,
    buffer: bytearray,
    *,
    secrets: tuple[str, ...] = (),
    on_line: Callable[[str], None] | None = None,
) -> None:
    if stream is None:
        return
    pending = ""
    try:
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            buffer.extend(chunk)
            if len(buffer) > _MAX_STDERR_BYTES:
                del buffer[: len(buffer) - _MAX_STDERR_BYTES]
            if on_line is not None:
                text = chunk.decode("utf-8", errors="replace")
                for secret in secrets:
                    text = text.replace(secret, "[REDACTED]")
                pending += text
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    cleaned = line.strip()
                    if cleaned:
                        on_line(cleaned)
        if on_line is not None and pending.strip():
            on_line(pending.strip())
    except (OSError, asyncio.CancelledError):
        if on_line is not None and pending.strip():
            on_line(pending.strip())
        return


class _SdkClientBridge(Client):
    """Bridges SDK ``Client`` callbacks onto DeepHeart's policy/observer contracts."""

    def __init__(
        self,
        *,
        permission_handler: AcpPermissionHandler,
        event_handler: AcpEventHandler | None,
    ) -> None:
        self.prompt_started = False
        self.reset_turn(permission_handler=permission_handler, event_handler=event_handler)

    def reset_turn(
        self,
        *,
        permission_handler: AcpPermissionHandler,
        event_handler: AcpEventHandler | None,
    ) -> None:
        """Reset per-turn accumulators and swap handlers before reusing a connection."""
        self._permission_handler = permission_handler
        self._event_handler = event_handler
        self._text_parts: list[str] = []
        self._message_id: str | None = None
        self._message_start = 0
        self._text_bytes = 0
        self.overflow_error: str | None = None
        self.updates: list[AcpUpdateEvent] = []
        self.usage: dict[str, Any] | None = None

    @property
    def text(self) -> str:
        return "".join(self._text_parts)

    @property
    def final_message(self) -> str | None:
        return "".join(self._text_parts[self._message_start:]) if self._message_id is not None else None

    def on_connect(self, conn: Any) -> None:
        return None

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        del kwargs
        event: AcpUpdateEvent
        if isinstance(update, AgentMessageChunk):
            chunk_text = update.content.text if isinstance(update.content, TextContentBlock) else ""
            if chunk_text:
                if update.message_id is not None and update.message_id != self._message_id:
                    self._message_id = update.message_id
                    self._message_start = len(self._text_parts)
                encoded_len = len(chunk_text.encode("utf-8", errors="replace"))
                if self._text_bytes + encoded_len > _MAX_ACCUMULATED_TEXT:
                    self.overflow_error = "ACP agent message output exceeded 256 KiB limit"
                    return
                self._text_bytes += encoded_len
                self._text_parts.append(chunk_text)
            event = AcpUpdateEvent(session_id=session_id, kind="message_chunk", text=chunk_text)
        elif isinstance(update, AgentThoughtChunk):
            thought_text = update.content.text if isinstance(update.content, TextContentBlock) else ""
            event = AcpUpdateEvent(session_id=session_id, kind="thought_chunk", text=thought_text)
        elif isinstance(update, ToolCallStart):
            event = AcpUpdateEvent(
                session_id=session_id,
                kind="tool_call",
                tool_call_id=update.tool_call_id,
                title=update.title,
                status=update.status,
            )
        elif isinstance(update, ToolCallProgress):
            event = AcpUpdateEvent(
                session_id=session_id,
                kind="tool_call_update",
                tool_call_id=update.tool_call_id,
                title=update.title,
                status=update.status,
            )
        elif isinstance(update, CurrentModeUpdate):
            event = AcpUpdateEvent(session_id=session_id, kind="mode_update", status=update.current_mode_id)
        elif isinstance(update, UsageUpdate):
            usage: dict[str, Any] = {"used": update.used, "size": update.size}
            if update.cost is not None:
                usage["cost"] = {"amount": update.cost.amount, "currency": update.cost.currency}
            self.usage = usage
            event = AcpUpdateEvent(session_id=session_id, kind="usage_update")
        else:
            event = AcpUpdateEvent(
                session_id=session_id,
                kind="other",
                status=getattr(update, "session_update", None),
            )

        self.updates.append(event)
        if self._event_handler is not None:
            self._event_handler.on_update(event)

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        del kwargs
        mapped_options = tuple(
            AcpPermissionOption(option_id=option.option_id, name=option.name, kind=option.kind)
            for option in options
        )
        perm_request = AcpPermissionRequest(
            session_id=session_id,
            tool_call_id=tool_call.tool_call_id,
            title=tool_call.title or tool_call.name or tool_call.tool_call_id,
            kind=tool_call.kind,
            options=mapped_options,
        )
        decision = self._permission_handler.decide(perm_request)
        valid_ids = {option.option_id for option in mapped_options}
        if decision.allowed and decision.option_id in valid_ids:
            return RequestPermissionResponse(outcome=AllowedOutcome(option_id=decision.option_id))
        return RequestPermissionResponse(outcome=DeniedOutcome())

    async def read_text_file(self, session_id: str, path: str, line: int | None = None, limit: int | None = None, **kwargs: Any) -> Any:
        del session_id, path, line, limit, kwargs
        raise RequestError.method_not_found("fs/read_text_file")

    async def write_text_file(self, session_id: str, path: str, content: str, **kwargs: Any) -> Any:
        del session_id, path, content, kwargs
        raise RequestError.method_not_found("fs/write_text_file")

    async def create_terminal(self, session_id: str, command: str, **kwargs: Any) -> Any:
        del session_id, command, kwargs
        raise RequestError.method_not_found("terminal/create")

    async def terminal_output(self, session_id: str, terminal_id: str, **kwargs: Any) -> Any:
        del session_id, terminal_id, kwargs
        raise RequestError.method_not_found("terminal/output")

    async def release_terminal(self, session_id: str, terminal_id: str, **kwargs: Any) -> Any:
        del session_id, terminal_id, kwargs
        raise RequestError.method_not_found("terminal/release")

    async def wait_for_terminal_exit(self, session_id: str, terminal_id: str, **kwargs: Any) -> Any:
        del session_id, terminal_id, kwargs
        raise RequestError.method_not_found("terminal/wait_for_exit")

    async def kill_terminal(self, session_id: str, terminal_id: str, **kwargs: Any) -> Any:
        del session_id, terminal_id, kwargs
        raise RequestError.method_not_found("terminal/kill")


class SdkAcpClient:
    """Official ``agent-client-protocol`` client wrapped behind DeepHeart's contract."""

    def __init__(
        self,
        profile: AcpAgentProfile,
        *,
        environ: Mapping[str, str] | None = None,
        stream_opener: Callable[[], AbstractAsyncContextManager[tuple[Any, Any]]] | None = None,
    ) -> None:
        self._profile = profile
        self._environ = environ
        self._stream_opener = stream_opener

    @property
    def profile(self) -> AcpAgentProfile:
        return self._profile

    def preflight(self) -> None:
        if self._stream_opener is None:
            AcpAgentRegistry.resolve_executable(self._profile, self._environ)
        self._profile.resolved_env(self._environ)

    def _sanitize_error_text(self, text: str, secrets: tuple[str, ...]) -> str:
        cleaned = text
        for secret in secrets:
            cleaned = cleaned.replace(secret, "[REDACTED]")
        return redact(cleaned).strip()

    async def _with_connection(
        self,
        *,
        cwd: Path,
        callback: Callable[[Any, str, Callable[[], str]], Coroutine[Any, Any, _T]],
        on_stderr_line: Callable[[str], None] | None = None,
    ) -> _T:
        resolved_env = self._profile.resolved_env(self._environ)
        secrets = self._profile.secret_values(self._environ)
        executable = (
            self._profile.command[0]
            if self._stream_opener is not None
            else AcpAgentRegistry.resolve_executable(self._profile, self._environ)
        )
        bridge = _SdkClientBridge(
            permission_handler=StaticPermissionPolicy("deny_all"),
            event_handler=None,
        )
        stderr_buffer = bytearray()
        if self._stream_opener is not None:
            async with self._stream_opener() as (reader, writer):
                conn = connect_to_agent(bridge, writer, reader)
                try:
                    return await callback(conn, executable, lambda: "")
                finally:
                    with contextlib.suppress(Exception):
                        await conn.close()
        try:
            ctx = spawn_agent_process(
                bridge,
                executable,
                *self._profile.command[1:],
                env=resolved_env,
                cwd=cwd.resolve(),
            )
            async with ctx as (conn, process):
                stderr_task = asyncio.create_task(
                    _drain_stderr(
                        process.stderr,
                        stderr_buffer,
                        secrets=secrets,
                        on_line=on_stderr_line,
                    )
                )
                try:
                    return await callback(conn, executable, lambda: _redact_tail(stderr_buffer, secrets))
                finally:
                    stderr_task.cancel()
                    await asyncio.gather(stderr_task, return_exceptions=True)
        except OSError as exc:
            raise AcpBlockedError(f"Failed to spawn ACP agent {self._profile.agent_id!r}: {exc}") from exc

    async def _initialize_conn(
        self,
        conn: Any,
        *,
        timeout_seconds: float,
        stderr_tail: Callable[[], str],
        terminal_auth: bool = True,
    ) -> Any:
        try:
            return await asyncio.wait_for(
                conn.initialize(
                    protocol_version=PROTOCOL_VERSION,
                    client_capabilities=ClientCapabilities(
                        fs=FileSystemCapabilities(read_text_file=False, write_text_file=False),
                        terminal=False,
                        auth=AuthCapabilities(terminal=terminal_auth),
                    ),
                    client_info=Implementation(name="deepheart", title="DeepHeart", version="0.1.0"),
                ),
                timeout=timeout_seconds,
            )
        except (RequestError, OSError, EOFError, ValueError, TimeoutError) as exc:
            tail = stderr_tail()
            suffix = f" ({tail})" if tail else ""
            raise AcpBlockedError(
                f"ACP handshake failed for {self._profile.agent_id!r}: {exc}{suffix}"
            ) from exc

    def probe_readiness(
        self,
        *,
        timeout_seconds: float = 12.0,
        check_session: bool = True,
        auth_method_override: str | None = None,
        prefer_terminal_auth: bool = False,
    ) -> dict[str, Any]:
        """Run ``initialize`` and optional ``new_session`` auth readiness probe."""
        secrets = self._profile.secret_values(self._environ)
        temp_cwd = Path(tempfile.gettempdir())

        async def run_probe() -> dict[str, Any]:
            async def on_conn(conn: Any, executable: str, stderr_tail: Callable[[], str]) -> dict[str, Any]:
                init_res = await self._initialize_conn(
                    conn,
                    timeout_seconds=timeout_seconds,
                    stderr_tail=stderr_tail,
                    terminal_auth=True,
                )
                info = init_res.agent_info
                caps = init_res.agent_capabilities
                specs = _parse_sdk_auth_methods(init_res.auth_methods, prefer_terminal=prefer_terminal_auth)
                supports_logout = bool(caps is not None and caps.auth is not None and caps.auth.logout is not None)
                result: dict[str, Any] = {
                    "agent_name": info.name if info is not None else None,
                    "agent_version": info.version if info is not None else None,
                    "load_session": bool(caps is not None and caps.load_session),
                    "supports_logout": supports_logout,
                    "auth_methods": specs,
                    "authenticated": False,
                    "auth_required": False,
                    "session_checked": False,
                    "auth_error": None,
                }
                if not check_session:
                    return result

                result["session_checked"] = True
                effective_auth = (
                    auth_method_override if auth_method_override is not None else self._profile.auth_method
                )
                try:
                    if effective_auth:
                        await asyncio.wait_for(conn.authenticate(method_id=effective_auth), timeout=timeout_seconds)
                    wire_cwd = _acp_wire_path(temp_cwd, executable)
                    await asyncio.wait_for(conn.new_session(cwd=wire_cwd, mcp_servers=[]), timeout=timeout_seconds)
                    result["authenticated"] = True
                    return result
                except RequestError as exc:
                    clean_err = self._sanitize_error_text(str(exc), secrets) or "Authentication required"
                    if _is_auth_required_error(exc):
                        result["authenticated"] = False
                        result["auth_required"] = True
                        result["auth_error"] = clean_err
                        return result
                    tail = stderr_tail()
                    suffix = f" ({tail})" if tail else ""
                    raise AcpBlockedError(
                        f"ACP readiness check failed for {self._profile.agent_id!r}: {clean_err}{suffix}"
                    ) from exc
                except (OSError, EOFError, ValueError, TimeoutError) as exc:
                    tail = stderr_tail()
                    suffix = f" ({tail})" if tail else ""
                    clean_err = self._sanitize_error_text(str(exc), secrets)
                    raise AcpBlockedError(
                        f"ACP readiness check failed for {self._profile.agent_id!r}: {clean_err}{suffix}"
                    ) from exc

            return await self._with_connection(cwd=temp_cwd, callback=on_conn)

        return _run_sync_in_thread(run_probe)

    def probe_handshake(self, *, timeout_seconds: float = 8.0) -> dict[str, Any]:
        """Spawn the agent briefly and verify an ACP ``initialize`` handshake only."""
        info = self.probe_readiness(timeout_seconds=timeout_seconds, check_session=False)
        return {
            "agent_name": info["agent_name"],
            "agent_version": info["agent_version"],
            "load_session": info["load_session"],
            "auth_methods": [m.id for m in info["auth_methods"]],
            "auth_method_specs": info["auth_methods"],
            "supports_logout": info["supports_logout"],
        }

    def authenticate_agent(
        self,
        method_id: str,
        *,
        timeout_seconds: float = 180.0,
        on_stderr_line: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run protocol-driven ``conn.authenticate`` and verify ``new_session`` opens."""
        secrets = self._profile.secret_values(self._environ)
        temp_cwd = Path(tempfile.gettempdir())

        async def run_auth() -> dict[str, Any]:
            async def on_conn(conn: Any, executable: str, stderr_tail: Callable[[], str]) -> dict[str, Any]:
                init_res = await self._initialize_conn(
                    conn,
                    timeout_seconds=min(timeout_seconds, 15.0),
                    stderr_tail=stderr_tail,
                    terminal_auth=True,
                )
                auth_task = asyncio.create_task(conn.authenticate(method_id=method_id))
                deadline = time.monotonic() + timeout_seconds
                try:
                    while not auth_task.done():
                        if cancel_event is not None and cancel_event.is_set():
                            auth_task.cancel()
                            with contextlib.suppress(BaseException):
                                await auth_task
                            raise AcpBlockedError("ACP authorization canceled")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            auth_task.cancel()
                            with contextlib.suppress(BaseException):
                                await auth_task
                            raise AcpBlockedError(
                                f"ACP authorization timed out after {timeout_seconds:.1f}s"
                            )
                        wait_slice = min(remaining, _CANCEL_POLL_SECONDS) if cancel_event is not None else remaining
                        try:
                            await asyncio.wait_for(asyncio.shield(auth_task), timeout=wait_slice)
                        except asyncio.TimeoutError:
                            continue
                    await auth_task
                    wire_cwd = _acp_wire_path(temp_cwd, executable)
                    await asyncio.wait_for(
                        conn.new_session(cwd=wire_cwd, mcp_servers=[]),
                        timeout=min(timeout_seconds, 15.0),
                    )
                except AcpBlockedError:
                    raise
                except (RequestError, OSError, EOFError, ValueError, TimeoutError) as exc:
                    tail = stderr_tail()
                    suffix = f" ({tail})" if tail else ""
                    clean_err = self._sanitize_error_text(str(exc), secrets)
                    raise AcpBlockedError(
                        f"ACP authentication failed for {self._profile.agent_id!r}: {clean_err}{suffix}"
                    ) from exc

                info = init_res.agent_info
                caps = init_res.agent_capabilities
                return {
                    "agent_name": info.name if info is not None else None,
                    "agent_version": info.version if info is not None else None,
                    "load_session": bool(caps is not None and caps.load_session),
                    "authenticated": True,
                    "runtime_auth_method": method_id,
                }

            return await self._with_connection(
                cwd=temp_cwd,
                callback=on_conn,
                on_stderr_line=on_stderr_line,
            )

        return _run_sync_in_thread(run_auth)

    def logout_agent(self, *, timeout_seconds: float = 8.0) -> bool:
        """Best-effort protocol ``logout`` if advertised by the agent server."""
        temp_cwd = Path(tempfile.gettempdir())

        async def run_logout() -> bool:
            async def on_conn(conn: Any, executable: str, stderr_tail: Callable[[], str]) -> bool:
                del executable
                init_res = await self._initialize_conn(
                    conn,
                    timeout_seconds=timeout_seconds,
                    stderr_tail=stderr_tail,
                    terminal_auth=True,
                )
                caps = init_res.agent_capabilities
                supports_logout = bool(caps is not None and caps.auth is not None and caps.auth.logout is not None)
                if not supports_logout or not hasattr(conn, "logout"):
                    return False
                try:
                    await asyncio.wait_for(conn.logout(), timeout=timeout_seconds)
                    return True
                except (RequestError, OSError, EOFError, ValueError, TimeoutError):
                    return False

            return await self._with_connection(cwd=temp_cwd, callback=on_conn)

        return _run_sync_in_thread(run_logout)

    def run_turn(
        self,
        request: AcpSessionRequest,
        *,
        permission_handler: AcpPermissionHandler | None = None,
        event_handler: AcpEventHandler | None = None,
        cancel_event: threading.Event | None = None,
    ) -> AcpTurnResult:
        if not request.cwd.is_dir():
            raise AcpBlockedError(f"ACP session working directory does not exist: {request.cwd}")
        for extra_dir in request.additional_directories:
            if not extra_dir.is_dir():
                raise AcpBlockedError(f"ACP additional directory does not exist: {extra_dir}")
        if request.session_id is not None:
            try:
                validate_acp_session_id(request.session_id)
            except ValueError as exc:
                raise AcpBlockedError(str(exc)) from exc

        effective_policy = permission_handler or StaticPermissionPolicy(self._profile.permission_policy)
        resolved_env = self._profile.resolved_env(self._environ)
        secrets = self._profile.secret_values(self._environ)
        executable = (
            self._profile.command[0]
            if self._stream_opener is not None
            else AcpAgentRegistry.resolve_executable(self._profile, self._environ)
        )

        if self._should_pool(request):
            return _ACP_POOL.run_turn(
                client=self,
                request=request,
                executable=executable,
                resolved_env=resolved_env,
                secrets=secrets,
                permission_handler=effective_policy,
                event_handler=event_handler,
                cancel_event=cancel_event,
            )

        async def runner() -> AcpTurnResult:
            return await self._run_turn_async(
                request=request,
                executable=executable,
                resolved_env=resolved_env,
                secrets=secrets,
                permission_handler=effective_policy,
                event_handler=event_handler,
                cancel_event=cancel_event,
            )

        return _run_sync_in_thread(runner)

    def open_pinned_session(
        self,
        *,
        model: str | None = None,
        reasoning_effort: str | None = "low",
        permission_handler: AcpPermissionHandler | None = None,
        max_turns: int = 12,
    ) -> PinnedAcpSession | None:
        """Open a multi-turn reusable ACP session pinned to one pooled subprocess."""
        env = os.environ if self._environ is None else self._environ
        enabled = str(env.get("DEEPHEART_ACP_SESSION_REUSE", "1")).strip().lower() not in {"0", "false", "no", "off"}
        if not enabled or self._stream_opener is not None:
            return None
        return PinnedAcpSession(
            client=self,
            model=model,
            reasoning_effort=reasoning_effort,
            permission_handler=permission_handler or StaticPermissionPolicy("deny_all"),
            max_turns=max_turns,
        )

    def _should_pool(self, request: AcpSessionRequest) -> bool:
        env = os.environ if self._environ is None else self._environ
        enabled = str(env.get("DEEPHEART_ACP_POOL", "")).strip().lower() in {"1", "true", "yes", "on"}
        return (
            enabled
            and self._stream_opener is None
            and request.session_id is None
            and not request.mcp_servers
        )

    async def _run_turn_async(
        self,
        *,
        request: AcpSessionRequest,
        executable: str,
        resolved_env: dict[str, str],
        secrets: tuple[str, ...],
        permission_handler: AcpPermissionHandler,
        event_handler: AcpEventHandler | None,
        cancel_event: threading.Event | None,
    ) -> AcpTurnResult:
        bridge = _SdkClientBridge(permission_handler=permission_handler, event_handler=event_handler)
        stderr_buffer = bytearray()

        if self._stream_opener is not None:
            async with self._stream_opener() as (reader, writer):
                conn = connect_to_agent(bridge, writer, reader)
                try:
                    return await self._execute_session(
                        conn=conn,
                        bridge=bridge,
                        request=request,
                        executable=self._profile.command[0],
                        stderr_tail=lambda: "",
                        cancel_event=cancel_event,
                    )
                finally:
                    with contextlib.suppress(Exception):
                        await conn.close()

        try:
            ctx = spawn_agent_process(
                bridge,
                executable,
                *self._profile.command[1:],
                env=resolved_env,
                cwd=request.cwd.resolve(),
            )
            async with ctx as (conn, process):
                stderr_task = asyncio.create_task(_drain_stderr(process.stderr, stderr_buffer))
                try:
                    return await self._execute_session(
                        conn=conn,
                        bridge=bridge,
                        request=request,
                        executable=executable,
                        stderr_tail=lambda: _redact_tail(stderr_buffer, secrets),
                        cancel_event=cancel_event,
                    )
                finally:
                    stderr_task.cancel()
                    await asyncio.gather(stderr_task, return_exceptions=True)
        except OSError as exc:
            raise AcpBlockedError(f"Failed to spawn ACP agent {self._profile.agent_id!r}: {exc}") from exc

    async def _initialize_connection(
        self,
        conn: Any,
        *,
        timeout: float,
        stderr_tail: Callable[[], str],
    ) -> Any:
        try:
            async def handshake() -> Any:
                init_res = await conn.initialize(
                    protocol_version=PROTOCOL_VERSION,
                    client_capabilities=ClientCapabilities(
                        fs=FileSystemCapabilities(read_text_file=False, write_text_file=False),
                        terminal=False,
                    ),
                    client_info=Implementation(name="deepheart", title="DeepHeart", version="0.1.0"),
                )
                if self._profile.auth_method:
                    await conn.authenticate(method_id=self._profile.auth_method)
                return init_res

            return await asyncio.wait_for(handshake(), timeout=timeout)
        except AcpError:
            raise
        except (RequestError, OSError, EOFError, ValueError, TimeoutError) as exc:
            tail = stderr_tail()
            suffix = f" ({tail})" if tail else ""
            raise AcpBlockedError(f"ACP agent {self._profile.agent_id!r} failed: {exc}{suffix}") from exc

    async def _execute_session(
        self,
        *,
        conn: Any,
        bridge: _SdkClientBridge,
        request: AcpSessionRequest,
        executable: str,
        stderr_tail: Callable[[], str],
        cancel_event: threading.Event | None,
    ) -> AcpTurnResult:
        timeout = request.timeout_seconds if request.timeout_seconds is not None else self._profile.timeout_seconds
        deadline = time.monotonic() + timeout
        init_res = await self._initialize_connection(conn, timeout=timeout, stderr_tail=stderr_tail)
        return await self._execute_turn_on_connection(
            conn=conn,
            init_res=init_res,
            bridge=bridge,
            request=request,
            executable=executable,
            stderr_tail=stderr_tail,
            cancel_event=cancel_event,
            deadline=deadline,
        )

    async def _execute_turn_on_connection(
        self,
        *,
        conn: Any,
        init_res: Any,
        bridge: _SdkClientBridge,
        request: AcpSessionRequest,
        executable: str,
        stderr_tail: Callable[[], str],
        cancel_event: threading.Event | None,
        deadline: float | None = None,
    ) -> AcpTurnResult:
        prompt_started = False
        bridge.prompt_started = False
        timeout = request.timeout_seconds if request.timeout_seconds is not None else self._profile.timeout_seconds
        if deadline is None:
            deadline = time.monotonic() + timeout
        try:
            async def open_session() -> str:
                sdk_mcp = [
                    McpServerStdio(
                        name=server.name,
                        command=server.command,
                        args=list(server.args),
                        env=[EnvVariable(name=k, value=v) for k, v in server.env],
                    )
                    for server in request.mcp_servers
                ]
                cwd_str = _acp_wire_path(request.cwd, executable)
                add_dirs = [
                    _acp_wire_path(path, executable) for path in request.additional_directories
                ] or None
                config_options = []

                if request.session_id is not None:
                    caps = init_res.agent_capabilities
                    if caps is not None and caps.load_session:
                        await conn.load_session(
                            cwd=cwd_str,
                            session_id=request.session_id,
                            mcp_servers=sdk_mcp,
                            additional_directories=add_dirs,
                        )
                    elif (
                        caps is not None
                        and caps.session_capabilities is not None
                        and caps.session_capabilities.resume is not None
                    ):
                        await conn.resume_session(
                            session_id=request.session_id,
                            cwd=cwd_str,
                            mcp_servers=sdk_mcp,
                            additional_directories=add_dirs,
                        )
                    else:
                        raise AcpBlockedError(
                            f"ACP agent {self._profile.agent_id!r} does not advertise session load/resume capability"
                        )
                    sid = request.session_id
                else:
                    new_sess = await conn.new_session(
                        cwd=cwd_str,
                        mcp_servers=sdk_mcp,
                        additional_directories=add_dirs,
                    )
                    config_options = getattr(new_sess, "config_options", None) or []
                    try:
                        sid = validate_acp_session_id(new_sess.session_id)
                    except ValueError as exc:
                        raise AcpExecutionError(str(exc)) from exc

                effective_mode = request.mode or self._profile.mode
                if effective_mode:
                    await conn.set_session_mode(session_id=sid, mode_id=effective_mode)

                effective_model = request.model or self._profile.model
                if effective_model:
                    selected = await conn.set_config_option(config_id="model", session_id=sid, value=effective_model)
                    config_options = getattr(selected, "config_options", None) or []
                if request.reasoning_effort and request.session_id is None:
                    for option in config_options:
                        if getattr(option, "category", None) != "thought_level" or option.current_value == request.reasoning_effort:
                            continue
                        values = (item.value for group in getattr(option, "options", ())
                                  for item in getattr(group, "options", (group,)))
                        if request.reasoning_effort in values:
                            await conn.set_config_option(config_id=option.id, session_id=sid, value=request.reasoning_effort)
                            break
                return sid

            setup_remaining = max(0.01, deadline - time.monotonic())
            session_id = await asyncio.wait_for(open_session(), timeout=setup_remaining)

            if request.image_jpeg:
                caps = init_res.agent_capabilities.prompt_capabilities if init_res.agent_capabilities else None
                if not caps or not caps.image:
                    raise AcpBlockedError("The configured agent does not accept images")
            full_prompt = request.prompt
            if request.system_context and request.system_context.strip():
                full_prompt = (
                    f"Controller rules for this turn:\n{request.system_context.strip()}\n\n"
                    f"Task instructions:\n{request.prompt}"
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AcpTurnTimeout("ACP session setup exhausted the turn deadline")
            prompt_started = True
            bridge.prompt_started = True
            prompt_res = await self._await_prompt_with_cancel(
                conn=conn,
                session_id=session_id,
                prompt=full_prompt,
                **({"image_jpeg":request.image_jpeg} if request.image_jpeg else {}),
                timeout=remaining,
                cancel_event=cancel_event,
            )
        except AcpError:
            raise
        except (RequestError, OSError, EOFError, ValueError, TimeoutError) as exc:
            tail = stderr_tail()
            suffix = f" ({tail})" if tail else ""
            error_cls = AcpExecutionError if prompt_started else AcpBlockedError
            raise error_cls(f"ACP agent {self._profile.agent_id!r} failed: {exc}{suffix}") from exc

        if bridge.overflow_error:
            raise AcpExecutionError(bridge.overflow_error)

        usage = _merge_turn_usage(bridge, prompt_res)

        agent_info = init_res.agent_info
        return AcpTurnResult(
            session_id=session_id,
            text=bridge.text,
            final_message=bridge.final_message,
            stop_reason=prompt_res.stop_reason,
            agent_name=agent_info.name if agent_info is not None else None,
            agent_version=agent_info.version if agent_info is not None else None,
            updates=tuple(bridge.updates),
            usage=usage,
        )

    async def _await_prompt_with_cancel(
        self,
        *,
        conn: Any,
        session_id: str,
        prompt: str,
        timeout: float,
        cancel_event: threading.Event | None,
        image_jpeg: bytes | None = None,
    ) -> Any:
        blocks = [TextContentBlock(text=prompt)]
        if image_jpeg:
            blocks.append(ImageContentBlock(data=base64.b64encode(image_jpeg).decode("ascii"), mime_type="image/jpeg"))
        prompt_task = asyncio.create_task(
            conn.prompt(session_id=session_id, prompt=blocks)
        )
        deadline = time.monotonic() + timeout

        async def _send_cancel() -> None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.cancel(session_id=session_id), timeout=1.0)
            if not prompt_task.done():
                prompt_task.cancel()
                with contextlib.suppress(BaseException):
                    await prompt_task

        try:
            while not prompt_task.done():
                if cancel_event is not None and cancel_event.is_set():
                    await _send_cancel()
                    raise AcpExecutionError("ACP turn canceled during execution")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    await _send_cancel()
                    raise AcpTurnTimeout(f"ACP turn timed out after {timeout:.1f}s")
                wait_slice = min(remaining, _CANCEL_POLL_SECONDS) if cancel_event is not None else remaining
                try:
                    return await asyncio.wait_for(asyncio.shield(prompt_task), timeout=wait_slice)
                except asyncio.TimeoutError:
                    continue
            return await prompt_task
        except BaseException:
            if not prompt_task.done():
                prompt_task.cancel()
                with contextlib.suppress(BaseException):
                    await prompt_task
            raise


class SdkAcpClientFactory:
    """Default ``AcpClientFactory`` instantiating ``SdkAcpClient``."""

    def create(self, profile: AcpAgentProfile) -> SdkAcpClient:
        return SdkAcpClient(profile)


_POOL_IDLE_TTL_SECONDS = 600.0
_MAX_IDLE_PER_KEY = 2
_PoolKey = tuple[str, str, tuple[str, ...], tuple[tuple[str, str], ...], str, str]


def _merge_turn_usage(bridge: _SdkClientBridge, prompt_res: Any) -> dict[str, Any] | None:
    usage = dict(bridge.usage) if bridge.usage is not None else None
    raw_usage = getattr(prompt_res, "usage", None)
    if raw_usage is not None:
        turn_usage = {
            "input_tokens": raw_usage.input_tokens,
            "output_tokens": raw_usage.output_tokens,
            "total_tokens": raw_usage.total_tokens,
        }
        if usage is None:
            usage = turn_usage
        else:
            usage.update(turn_usage)
    return usage


def _pool_key_for_client(client: SdkAcpClient, executable: str, resolved_env: dict[str, str]) -> _PoolKey:
    auth = client._profile.authorization
    auth_stamp = (
        f"{auth.credential_id}|{auth.authorized_at}|{auth.verified_at}"
        if auth is not None
        else ""
    )
    return (
        client._profile.agent_id,
        executable,
        tuple(client._profile.command[1:]),
        tuple(sorted(resolved_env.items())),
        client._profile.auth_method or "",
        auth_stamp,
    )


@dataclass
class _PooledAcpEntry:
    key: _PoolKey
    pool_dir: tempfile.TemporaryDirectory[str]
    ctx: Any
    conn: Any
    process: Any
    bridge: _SdkClientBridge
    stderr_buffer: bytearray
    stderr_task: asyncio.Task[None]
    init_res: Any
    last_used: float


class _PersistentAcpPool:
    """Thread-safe stateless ACP process pool reusing connections via fresh sessions."""

    def __init__(self, *, idle_ttl: float = _POOL_IDLE_TTL_SECONDS, max_idle_per_key: int = _MAX_IDLE_PER_KEY) -> None:
        self._idle_ttl = idle_ttl
        self._max_idle_per_key = max_idle_per_key
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._idle: dict[_PoolKey, list[_PooledAcpEntry]] = {}
        self._in_use: set[int] = set()
        self._entries_by_id: dict[int, _PooledAcpEntry] = {}

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            ready = threading.Event()
            loop = asyncio.new_event_loop()

            def _loop_runner() -> None:
                asyncio.set_event_loop(loop)
                loop.call_soon(ready.set)
                loop.run_forever()

            thread = threading.Thread(target=_loop_runner, name="deepheart-acp-pool", daemon=True)
            thread.start()
            ready.wait()
            self._loop = loop
            self._thread = thread
            return loop

    @staticmethod
    async def _close_entry(entry: _PooledAcpEntry) -> None:
        entry.stderr_task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(entry.stderr_task, return_exceptions=True)
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(entry.ctx.__aexit__(None, None, None), timeout=2.0)
        if getattr(entry.process, "returncode", None) is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                entry.process.kill()
        with contextlib.suppress(OSError):
            entry.pool_dir.cleanup()

    async def _evict_expired(self) -> None:
        now = time.monotonic()
        stale: list[_PooledAcpEntry] = []
        for key in list(self._idle):
            kept: list[_PooledAcpEntry] = []
            for entry in self._idle[key]:
                if entry.process.returncode is not None or (now - entry.last_used) > self._idle_ttl:
                    stale.append(entry)
                else:
                    kept.append(entry)
            if kept:
                self._idle[key] = kept
            else:
                del self._idle[key]
        for entry in stale:
            self._entries_by_id.pop(id(entry), None)
            await self._close_entry(entry)

    async def _evict_key(self, key: _PoolKey) -> None:
        entries = self._idle.pop(key, [])
        for entry in entries:
            self._entries_by_id.pop(id(entry), None)
            await self._close_entry(entry)

    async def _evict_superseded_for_agent(self, agent_id: str, keep_key: _PoolKey) -> None:
        stale_keys = [k for k in self._idle if k[0] == agent_id and k != keep_key]
        for k in stale_keys:
            await self._evict_key(k)

    async def _invalidate_async(self, agent_id: str | None = None) -> None:
        keys = [k for k in self._idle if agent_id is None or k[0] == agent_id]
        for k in keys:
            await self._evict_key(k)

    def invalidate(self, agent_id: str | None = None) -> None:
        with self._lock:
            loop = self._loop
        if loop is None or loop.is_closed():
            return
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(self._invalidate_async(agent_id), loop).result(timeout=5.0)

    def _pop_idle(self, key: _PoolKey) -> _PooledAcpEntry | None:
        entries = self._idle.get(key)
        while entries:
            entry = entries.pop()
            if not entries:
                self._idle.pop(key, None)
            if entry.process.returncode is None:
                self._in_use.add(id(entry))
                return entry
            self._entries_by_id.pop(id(entry), None)
            asyncio.create_task(self._close_entry(entry))
        return None

    async def _spawn_entry(
        self,
        *,
        key: _PoolKey,
        client: SdkAcpClient,
        executable: str,
        resolved_env: dict[str, str],
        secrets: tuple[str, ...],
        permission_handler: AcpPermissionHandler,
        event_handler: AcpEventHandler | None,
        timeout: float,
    ) -> _PooledAcpEntry:
        pool_dir = tempfile.TemporaryDirectory(prefix="deepheart-acp-pool-")
        bridge = _SdkClientBridge(permission_handler=permission_handler, event_handler=event_handler)
        stderr_buffer = bytearray()
        try:
            ctx = spawn_agent_process(
                bridge,
                executable,
                *client._profile.command[1:],
                env=resolved_env,
                cwd=Path(pool_dir.name).resolve(),
            )
            conn, process = await ctx.__aenter__()
        except OSError as exc:
            with contextlib.suppress(OSError):
                pool_dir.cleanup()
            raise AcpBlockedError(f"Failed to spawn ACP agent {client._profile.agent_id!r}: {exc}") from exc
        except BaseException:
            with contextlib.suppress(OSError):
                pool_dir.cleanup()
            raise

        stderr_task = asyncio.create_task(_drain_stderr(process.stderr, stderr_buffer))
        try:
            init_res = await client._initialize_connection(
                conn,
                timeout=timeout,
                stderr_tail=lambda: _redact_tail(stderr_buffer, secrets),
            )
        except BaseException:
            stderr_task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(stderr_task, return_exceptions=True)
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(ctx.__aexit__(None, None, None), timeout=2.0)
            with contextlib.suppress(OSError):
                pool_dir.cleanup()
            raise

        entry = _PooledAcpEntry(
            key=key,
            pool_dir=pool_dir,
            ctx=ctx,
            conn=conn,
            process=process,
            bridge=bridge,
            stderr_buffer=stderr_buffer,
            stderr_task=stderr_task,
            init_res=init_res,
            last_used=time.monotonic(),
        )
        self._entries_by_id[id(entry)] = entry
        self._in_use.add(id(entry))
        return entry

    async def _release_entry(self, entry: _PooledAcpEntry, *, reusable: bool) -> None:
        self._in_use.discard(id(entry))
        entry.bridge.reset_turn(permission_handler=StaticPermissionPolicy("deny_all"), event_handler=None)
        entry.stderr_buffer.clear()
        if reusable and entry.process.returncode is None and id(entry) in self._entries_by_id:
            bucket = self._idle.setdefault(entry.key, [])
            if len(bucket) < self._max_idle_per_key:
                entry.last_used = time.monotonic()
                bucket.append(entry)
                return
        self._entries_by_id.pop(id(entry), None)
        await self._close_entry(entry)

    async def _execute_with_entry(
        self,
        entry: _PooledAcpEntry,
        *,
        client: SdkAcpClient,
        request: AcpSessionRequest,
        executable: str,
        secrets: tuple[str, ...],
        cancel_event: threading.Event | None,
        deadline: float,
    ) -> AcpTurnResult:
        reusable = False
        try:
            result = await client._execute_turn_on_connection(
                conn=entry.conn,
                init_res=entry.init_res,
                bridge=entry.bridge,
                request=request,
                executable=executable,
                stderr_tail=lambda: _redact_tail(entry.stderr_buffer, secrets),
                cancel_event=cancel_event,
                deadline=deadline,
            )
            turn_text = result.final_message if result.final_message is not None else result.text
            quota_hit = bool(detect_acp_quota_message(turn_text))
            reusable = (
                result.stop_reason == "end_turn"
                and not entry.bridge.overflow_error
                and not quota_hit
                and entry.process.returncode is None
                and (cancel_event is None or not cancel_event.is_set())
            )
            return result
        finally:
            await self._release_entry(entry, reusable=reusable)

    async def _run_turn_coro(
        self,
        *,
        client: SdkAcpClient,
        request: AcpSessionRequest,
        executable: str,
        resolved_env: dict[str, str],
        secrets: tuple[str, ...],
        permission_handler: AcpPermissionHandler,
        event_handler: AcpEventHandler | None,
        cancel_event: threading.Event | None,
    ) -> AcpTurnResult:
        await self._evict_expired()
        key = _pool_key_for_client(client, executable, resolved_env)
        await self._evict_superseded_for_agent(client._profile.agent_id, key)
        timeout = request.timeout_seconds if request.timeout_seconds is not None else client._profile.timeout_seconds
        deadline = time.monotonic() + timeout

        reused = self._pop_idle(key)
        if reused is not None:
            reused.bridge.reset_turn(permission_handler=permission_handler, event_handler=event_handler)
            reused.stderr_buffer.clear()
            try:
                reused_res = await self._execute_with_entry(
                    reused,
                    client=client,
                    request=request,
                    executable=executable,
                    secrets=secrets,
                    cancel_event=cancel_event,
                    deadline=deadline,
                )
                reused_text = reused_res.final_message if reused_res.final_message is not None else reused_res.text
                if detect_acp_quota_message(reused_text):
                    await self._evict_key(key)
                    if deadline - time.monotonic() <= 2.0 or (cancel_event is not None and cancel_event.is_set()):
                        return reused_res
                else:
                    return reused_res
            except AcpQuotaError:
                await self._evict_key(key)
                if deadline - time.monotonic() <= 2.0 or (cancel_event is not None and cancel_event.is_set()):
                    raise
            except AcpBlockedError as exc:
                if reused.bridge.prompt_started or "does not accept images" in str(exc):
                    raise

        fresh = await self._spawn_entry(
            key=key,
            client=client,
            executable=executable,
            resolved_env=resolved_env,
            secrets=secrets,
            permission_handler=permission_handler,
            event_handler=event_handler,
            timeout=max(0.01, deadline - time.monotonic()),
        )
        return await self._execute_with_entry(
            fresh,
            client=client,
            request=request,
            executable=executable,
            secrets=secrets,
            cancel_event=cancel_event,
            deadline=deadline,
        )

    def run_turn(
        self,
        *,
        client: SdkAcpClient,
        request: AcpSessionRequest,
        executable: str,
        resolved_env: dict[str, str],
        secrets: tuple[str, ...],
        permission_handler: AcpPermissionHandler,
        event_handler: AcpEventHandler | None,
        cancel_event: threading.Event | None,
    ) -> AcpTurnResult:
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(
            self._run_turn_coro(
                client=client,
                request=request,
                executable=executable,
                resolved_env=resolved_env,
                secrets=secrets,
                permission_handler=permission_handler,
                event_handler=event_handler,
                cancel_event=cancel_event,
            ),
            loop,
        )
        return future.result()

    async def _close_all(self) -> None:
        entries = list(self._entries_by_id.values())
        self._idle.clear()
        self._in_use.clear()
        self._entries_by_id.clear()
        for entry in entries:
            await self._close_entry(entry)

    def close(self) -> None:
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is None:
            return
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(self._close_all(), loop).result(timeout=5.0)
        with contextlib.suppress(Exception):
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        with contextlib.suppress(Exception):
            loop.close()


_ACP_POOL = _PersistentAcpPool()


class PinnedAcpSession:
    """Keep a single ACP subprocess + session_id alive across multiple turns of one task."""

    def __init__(
        self,
        *,
        client: SdkAcpClient,
        model: str | None = None,
        reasoning_effort: str | None = "low",
        permission_handler: AcpPermissionHandler | None = None,
        max_turns: int = 12,
    ) -> None:
        self._client = client
        self._model = model
        self._reasoning_effort = reasoning_effort
        self._permission_handler = permission_handler or StaticPermissionPolicy("deny_all")
        self._max_turns = max(1, min(32, int(max_turns)))
        self._entry: _PooledAcpEntry | None = None
        self._key: _PoolKey | None = None
        self._session_id: str | None = None
        self._active_model: str | None = None
        self._turns = 0
        self._closed = False

    def __enter__(self) -> PinnedAcpSession:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def has_active_session(self) -> bool:
        return (
            not self._closed
            and self._entry is not None
            and self._session_id is not None
            and self._turns < self._max_turns
            and self._entry.process.returncode is None
        )

    async def _release_current_async(self, *, reusable: bool) -> None:
        entry = self._entry
        self._entry = None
        self._session_id = None
        self._active_model = None
        self._turns = 0
        if entry is None:
            return
        env = os.environ if self._client._environ is None else self._client._environ
        pool_enabled = str(env.get("DEEPHEART_ACP_POOL", "")).strip().lower() in {"1", "true", "yes", "on"}
        await _ACP_POOL._release_entry(entry, reusable=bool(reusable and pool_enabled))

    async def _acquire_and_open_session(
        self,
        *,
        key: _PoolKey,
        executable: str,
        resolved_env: dict[str, str],
        secrets: tuple[str, ...],
        effective_model: str | None,
        deadline: float,
        from_pool_only: bool = False,
    ) -> tuple[_PooledAcpEntry, str, bool]:
        await _ACP_POOL._evict_expired()
        await _ACP_POOL._evict_superseded_for_agent(self._client._profile.agent_id, key)
        entry = _ACP_POOL._pop_idle(key) if not from_pool_only else None
        reused_proc = entry is not None
        if entry is None:
            entry = await _ACP_POOL._spawn_entry(
                key=key,
                client=self._client,
                executable=executable,
                resolved_env=resolved_env,
                secrets=secrets,
                permission_handler=self._permission_handler,
                event_handler=None,
                timeout=max(0.01, deadline - time.monotonic()),
            )
        else:
            entry.bridge.reset_turn(permission_handler=self._permission_handler, event_handler=None)
            entry.stderr_buffer.clear()

        try:
            wire_cwd = _acp_wire_path(Path(entry.pool_dir.name), executable)
            new_sess = await asyncio.wait_for(
                entry.conn.new_session(cwd=wire_cwd, mcp_servers=[]),
                timeout=max(0.01, deadline - time.monotonic()),
            )
            config_options = getattr(new_sess, "config_options", None) or []
            try:
                sid = validate_acp_session_id(new_sess.session_id)
            except ValueError as exc:
                raise AcpExecutionError(str(exc)) from exc
            effective_mode = self._client._profile.mode
            if effective_mode:
                await asyncio.wait_for(
                    entry.conn.set_session_mode(session_id=sid, mode_id=effective_mode),
                    timeout=max(0.01, deadline - time.monotonic()),
                )
            if effective_model:
                selected = await asyncio.wait_for(
                    entry.conn.set_config_option(config_id="model", session_id=sid, value=effective_model),
                    timeout=max(0.01, deadline - time.monotonic()),
                )
                config_options = getattr(selected, "config_options", None) or []
            if self._reasoning_effort:
                for option in config_options:
                    if getattr(option, "category", None) != "thought_level" or option.current_value == self._reasoning_effort:
                        continue
                    values = (
                        item.value
                        for group in getattr(option, "options", ())
                        for item in getattr(group, "options", (group,))
                    )
                    if self._reasoning_effort in values:
                        await asyncio.wait_for(
                            entry.conn.set_config_option(
                                config_id=option.id,
                                session_id=sid,
                                value=self._reasoning_effort,
                            ),
                            timeout=max(0.01, deadline - time.monotonic()),
                        )
                        break
            return entry, sid, reused_proc
        except BaseException:
            await _ACP_POOL._release_entry(entry, reusable=False)
            raise

    async def _run_turn_async(
        self,
        prompt: str,
        *,
        system_context: str | None,
        model: str | None,
        timeout_seconds: float | None,
        cancel_event: threading.Event | None,
    ) -> tuple[AcpTurnResult, bool]:
        if self._closed:
            raise AcpExecutionError("Pinned ACP session is closed")
        self._client.preflight()
        resolved_env = self._client._profile.resolved_env(self._client._environ)
        secrets = self._client._profile.secret_values(self._client._environ)
        executable = AcpAgentRegistry.resolve_executable(self._client._profile, self._client._environ)
        key = _pool_key_for_client(self._client, executable, resolved_env)
        effective_model = model or self._model or self._client._profile.model
        timeout = timeout_seconds if timeout_seconds is not None else self._client._profile.timeout_seconds
        deadline = time.monotonic() + timeout

        can_continue = (
            self.has_active_session
            and self._key == key
            and effective_model == self._active_model
        )
        if not can_continue:
            await self._release_current_async(reusable=True)

        session_reused = can_continue
        from_pooled_idle = False
        if can_continue:
            assert self._entry is not None and self._session_id is not None
            entry = self._entry
            sid = self._session_id
            entry.bridge.reset_turn(permission_handler=self._permission_handler, event_handler=None)
            entry.stderr_buffer.clear()
        else:
            entry, sid, from_pooled_idle = await self._acquire_and_open_session(
                key=key,
                executable=executable,
                resolved_env=resolved_env,
                secrets=secrets,
                effective_model=effective_model,
                deadline=deadline,
            )
            self._entry = entry
            self._key = key
            self._session_id = sid
            self._active_model = effective_model
            self._turns = 0

        full_prompt = prompt
        if not can_continue and system_context and system_context.strip():
            full_prompt = (
                f"Controller rules for this turn:\n{system_context.strip()}\n\n"
                f"Task instructions:\n{prompt}"
            )

        async def _send_prompt(target_entry: _PooledAcpEntry, target_sid: str, payload: str) -> AcpTurnResult:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AcpTurnTimeout("ACP session setup exhausted the turn deadline")
            target_entry.bridge.prompt_started = True
            prompt_res = await self._client._await_prompt_with_cancel(
                conn=target_entry.conn,
                session_id=target_sid,
                prompt=payload,
                timeout=remaining,
                cancel_event=cancel_event,
            )
            if target_entry.bridge.overflow_error:
                raise AcpExecutionError(target_entry.bridge.overflow_error)
            usage = _merge_turn_usage(target_entry.bridge, prompt_res)
            agent_info = target_entry.init_res.agent_info
            return AcpTurnResult(
                session_id=target_sid,
                text=target_entry.bridge.text,
                final_message=target_entry.bridge.final_message,
                stop_reason=prompt_res.stop_reason,
                agent_name=agent_info.name if agent_info is not None else None,
                agent_version=agent_info.version if agent_info is not None else None,
                updates=tuple(target_entry.bridge.updates),
                usage=usage,
            )

        try:
            res = await _send_prompt(entry, sid, full_prompt)
            turn_text = res.final_message if res.final_message is not None else res.text
            if detect_acp_quota_message(turn_text):
                await self._release_current_async(reusable=False)
                if not can_continue and from_pooled_idle and (deadline - time.monotonic()) > 2.0 and not (cancel_event and cancel_event.is_set()):
                    await _ACP_POOL._evict_key(key)
                    fresh_entry, fresh_sid, _ = await self._acquire_and_open_session(
                        key=key,
                        executable=executable,
                        resolved_env=resolved_env,
                        secrets=secrets,
                        effective_model=effective_model,
                        deadline=deadline,
                        from_pool_only=True,
                    )
                    self._entry = fresh_entry
                    self._key = key
                    self._session_id = fresh_sid
                    self._active_model = effective_model
                    self._turns = 0
                    res = await _send_prompt(fresh_entry, fresh_sid, full_prompt)
                    turn_text = res.final_message if res.final_message is not None else res.text
                    if detect_acp_quota_message(turn_text):
                        await self._release_current_async(reusable=False)
                        return res, False
                    if res.stop_reason == "end_turn" and fresh_entry.process.returncode is None:
                        self._turns = 1
                    else:
                        await self._release_current_async(reusable=False)
                    return res, False
                return res, session_reused
            if res.stop_reason != "end_turn" or entry.process.returncode is not None:
                await self._release_current_async(reusable=False)
            else:
                self._turns += 1
            return res, session_reused
        except AcpError:
            await self._release_current_async(reusable=False)
            raise
        except (RequestError, OSError, EOFError, ValueError, TimeoutError) as exc:
            tail = _redact_tail(entry.stderr_buffer, secrets)
            suffix = f" ({tail})" if tail else ""
            prompt_started = entry.bridge.prompt_started
            await self._release_current_async(reusable=False)
            error_cls = AcpExecutionError if prompt_started else AcpBlockedError
            raise error_cls(f"ACP agent {self._client._profile.agent_id!r} failed: {exc}{suffix}") from exc

    def run_turn(
        self,
        prompt: str,
        *,
        system_context: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[AcpTurnResult, bool]:
        loop = _ACP_POOL._ensure_loop()
        return asyncio.run_coroutine_threadsafe(
            self._run_turn_async(
                prompt,
                system_context=system_context,
                model=model,
                timeout_seconds=timeout_seconds,
                cancel_event=cancel_event,
            ),
            loop,
        ).result()

    def reset(self) -> None:
        if self._entry is None and self._session_id is None:
            return
        with _ACP_POOL._lock:
            loop = _ACP_POOL._loop
        if loop is None or loop.is_closed():
            self._entry = None
            self._session_id = None
            self._active_model = None
            self._turns = 0
            return
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(self._release_current_async(reusable=False), loop).result(timeout=3.0)

    def close(self) -> None:
        self._closed = True
        if self._entry is None:
            return
        with _ACP_POOL._lock:
            loop = _ACP_POOL._loop
        if loop is None or loop.is_closed():
            self._entry = None
            self._session_id = None
            return
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(self._release_current_async(reusable=True), loop).result(timeout=3.0)


def close_acp_process_pool() -> None:
    """Close any idle pooled ACP agent subprocesses and stop the pool loop."""
    _ACP_POOL.close()


def invalidate_acp_process_pool(agent_id: str | None = None) -> None:
    """Evict idle pooled ACP subprocesses for one agent (or all agents) without stopping the pool."""
    _ACP_POOL.invalidate(agent_id)


atexit.register(close_acp_process_pool)
