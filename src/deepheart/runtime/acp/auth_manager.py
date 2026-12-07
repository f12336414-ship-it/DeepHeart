"""Protocol-driven ACP authorization session orchestration & credential grant issuer."""

from __future__ import annotations

import codecs
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from deepheart.runtime.redaction import redact

from .protocol import (
    AcpAgentProfile,
    AcpAuthMethodSpec,
    AcpAuthorizationGrant,
    AcpBlockedError,
)
from .registry import AcpAgentRegistry
from .sdk_client import SdkAcpClient, invalidate_acp_process_pool
from .store import AcpConfigStore, BotExecutionBinding, GlobalAcpBinding


BindScope = Literal["all", "selected", "none"]
AuthSessionState = Literal[
    "starting",
    "running",
    "awaiting_input",
    "verifying",
    "completed",
    "failed",
    "canceled",
]

_MAX_LIVE_SESSIONS = 4
_SESSION_TTL_SECONDS = 300.0
_MAX_LOG_LINES = 80
_URL_RE = re.compile(r"https?://[^\s<>'\"`]+")
_PROMPT_HINT_RE = re.compile(
    r"(paste|authorization\s+code|auth\s+code|callback|full\s+url|press\s+enter|输入|粘贴|回车)",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_auth_url(raw: str) -> str | None:
    cleaned = raw.strip().rstrip(".,);]>\"'")
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    return cleaned


def _strip_explicit_secrets(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = text
    for secret in secrets:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _sanitize_output(text: str, secrets: tuple[str, ...]) -> str:
    return redact(_strip_explicit_secrets(text, secrets))


def _select_post_auth_agent_method(specs: Sequence[AcpAuthMethodSpec]) -> str | None:
    for spec in specs:
        if spec.kind == "agent" and not spec.is_api_key:
            return spec.id
    return None


@dataclass(slots=True)
class _AuthSessionRecord:
    session_id: str
    agent_id: str
    agent_name: str
    method_id: str
    method_name: str
    method_kind: Literal["agent", "terminal", "local"]
    bind_scope: BindScope
    created_at: str
    updated_at: str
    created_mono: float
    state: AuthSessionState = "starting"
    auth_url: str | None = None
    awaiting_input: bool = False
    input_prompt: str | None = None
    logs: list[str] = field(default_factory=list)
    error: str | None = None
    grant: dict[str, Any] | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    process: subprocess.Popen[bytes] | None = None
    secrets: tuple[str, ...] = ()
    partial_line: str = ""

    def append_log_line(self, line: str) -> None:
        cleaned = _sanitize_output(line, self.secrets).strip()
        if not cleaned:
            return
        self.logs.append(cleaned)
        if len(self.logs) > _MAX_LOG_LINES:
            del self.logs[: len(self.logs) - _MAX_LOG_LINES]

    def snapshot(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "method_id": self.method_id,
            "method_name": self.method_name,
            "method_kind": self.method_kind,
            "state": self.state,
            "auth_url": self.auth_url,
            "awaiting_input": self.awaiting_input,
            "input_prompt": self.input_prompt,
            "logs": list(self.logs),
            "error": self.error,
            "grant": dict(self.grant) if self.grant is not None else None,
            "bind_scope": self.bind_scope,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class AcpAuthSessionManager:
    """Manages official ACP OAuth / terminal logins and registers grants."""

    def __init__(
        self,
        state_dir: Path,
        *,
        client_factory: Callable[[AcpAgentProfile], SdkAcpClient] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.state_dir = state_dir
        self._client_factory = client_factory or (lambda p: SdkAcpClient(p, environ=environ))
        self._environ = environ
        self._lock = threading.RLock()
        self._sessions: dict[str, _AuthSessionRecord] = {}

    def _evict_expired_locked(self) -> None:
        now = time.monotonic()
        terminal_states = {"completed", "failed", "canceled"}
        stale_ids = [
            sid
            for sid, rec in self._sessions.items()
            if rec.state in terminal_states and (now - rec.created_mono) > _SESSION_TTL_SECONDS
        ]
        for sid in stale_ids:
            self._sessions.pop(sid, None)

    def _finalize_and_register(
        self,
        profile: AcpAgentProfile,
        *,
        executable: str,
        auth_method_id: str,
        auth_method_name: str,
        runtime_auth_method: str | None,
        agent_name: str | None,
        agent_version: str | None,
        bind_scope: BindScope,
        bot_ids: Sequence[str],
        reset_other_overrides: bool,
    ) -> AcpAuthorizationGrant:
        grant = AcpAuthorizationGrant.issue(
            agent_id=profile.agent_id,
            executable=executable,
            auth_method_id=auth_method_id,
            auth_method_name=auth_method_name,
            agent_name=agent_name,
            agent_version=agent_version,
        )
        updated_profile = replace(
            profile,
            auth_method=runtime_auth_method,
            authorization=grant,
        )
        store = AcpConfigStore(self.state_dir)
        store.upsert_agent(updated_profile, set_default=(bind_scope == "all"))
        invalidate_acp_process_pool(updated_profile.agent_id)
        registry = AcpAgentRegistry.from_environment(self._environ, state_dir=self.state_dir)
        known_ids = {p.agent_id for p in registry.list_profiles()}

        if bind_scope == "all":
            reset_patches: dict[str, BotExecutionBinding | None] | None = None
            if reset_other_overrides:
                current = store.load()
                reset_patches = {
                    bid: BotExecutionBinding(mode="inherit")
                    for bid, _ in current.bot_bindings
                }
            store.set_bindings(
                global_binding=GlobalAcpBinding(enabled=True, agent_id=updated_profile.agent_id),
                bot_bindings=reset_patches,
                default_agent=updated_profile.agent_id,
                update_default=True,
                known_agent_ids=known_ids,
            )
        elif bind_scope == "selected":
            cleaned_bots = [bid.strip() for bid in bot_ids if bid.strip()]
            if not cleaned_bots:
                raise AcpBlockedError("选择“仅绑定选中的 Bot”时至少勾选一个 Bot")
            bot_patches: dict[str, BotExecutionBinding | None] = {
                bid: BotExecutionBinding(mode="acp", agent_id=updated_profile.agent_id)
                for bid in cleaned_bots
            }
            store.set_bindings(
                bot_bindings=bot_patches,
                known_agent_ids=known_ids,
            )

        try:
            from deepheart.workflows.bot_health import resolve_acp_recovered_incidents
            resolve_acp_recovered_incidents(self.state_dir)
        except Exception:  # noqa: BLE001
            pass

        return grant

    def start_session(
        self,
        *,
        profile: AcpAgentProfile,
        method: AcpAuthMethodSpec | None = None,
        bind_scope: BindScope = "all",
        bot_ids: Sequence[str] = (),
        reset_other_overrides: bool = True,
        force_reauth: bool = False,
        timeout_seconds: float = 300.0,
    ) -> dict[str, Any]:
        cleaned_bots = tuple(bid.strip() for bid in bot_ids if bid.strip())
        if bind_scope == "selected" and not cleaned_bots:
            raise ValueError("选择“仅绑定选中的 Bot”时至少勾选一个 Bot")

        executable = AcpAgentRegistry.resolve_executable(profile, self._environ)
        client = self._client_factory(profile)
        secrets = profile.secret_values(self._environ)

        if not force_reauth and method is None:
            readiness = client.probe_readiness(
                timeout_seconds=12.0,
                check_session=True,
                prefer_terminal_auth=True,
            )
            if readiness["authenticated"]:
                grant = self._finalize_and_register(
                    profile,
                    executable=executable,
                    auth_method_id=profile.auth_method or "local-session",
                    auth_method_name="本机官方登录态",
                    runtime_auth_method=profile.auth_method,
                    agent_name=readiness["agent_name"],
                    agent_version=readiness["agent_version"],
                    bind_scope=bind_scope,
                    bot_ids=cleaned_bots,
                    reset_other_overrides=reset_other_overrides,
                )
                now = _utc_now()
                rec = _AuthSessionRecord(
                    session_id=uuid.uuid4().hex[:16],
                    agent_id=profile.agent_id,
                    agent_name=readiness["agent_name"] or profile.name,
                    method_id=grant.auth_method_id,
                    method_name=grant.auth_method_name,
                    method_kind="local",
                    bind_scope=bind_scope,
                    created_at=now,
                    updated_at=now,
                    created_mono=time.monotonic(),
                    state="completed",
                    logs=["本机 ACP 登录态已就绪，已签发 DeepHeart 凭证并完成绑定。"],
                    grant=grant.to_dict(),
                    secrets=secrets,
                )
                with self._lock:
                    self._evict_expired_locked()
                    self._sessions[rec.session_id] = rec
                    return rec.snapshot()

            specs: tuple[AcpAuthMethodSpec, ...] = readiness["auth_methods"]
            method = (
                next((m for m in specs if m.recommended and not m.is_api_key), None)
                or next((m for m in specs if not m.is_api_key), None)
            )
            if method is None:
                raise AcpBlockedError(
                    f"ACP agent {profile.agent_id!r} requires authentication but advertises no interactive OAuth method"
                )

        if method is None:
            readiness = client.probe_readiness(
                timeout_seconds=12.0,
                check_session=False,
                prefer_terminal_auth=True,
            )
            specs = readiness["auth_methods"]
            method = (
                next((m for m in specs if m.recommended and not m.is_api_key), None)
                or next((m for m in specs if not m.is_api_key), None)
            )
            if method is None:
                raise AcpBlockedError(
                    f"ACP agent {profile.agent_id!r} does not advertise an OAuth/interactive ACP authorization method"
                )

        now = _utc_now()
        session_id = uuid.uuid4().hex[:16]
        rec = _AuthSessionRecord(
            session_id=session_id,
            agent_id=profile.agent_id,
            agent_name=profile.name,
            method_id=method.id,
            method_name=method.name,
            method_kind=method.kind,
            bind_scope=bind_scope,
            created_at=now,
            updated_at=now,
            created_mono=time.monotonic(),
            state="starting",
            logs=[f"正在启动官方 ACP 授权（{method.name}）..."],
            secrets=secrets,
        )

        with self._lock:
            self._evict_expired_locked()
            live_count = sum(
                1
                for item in self._sessions.values()
                if item.state in {"starting", "running", "awaiting_input", "verifying"}
            )
            if live_count >= _MAX_LIVE_SESSIONS:
                raise AcpBlockedError("当前并发 ACP 授权会话过多，请先完成或取消现有授权")
            self._sessions[session_id] = rec

        worker = threading.Thread(
            target=self._run_auth_worker,
            kwargs={
                "rec": rec,
                "profile": profile,
                "executable": executable,
                "method": method,
                "bind_scope": bind_scope,
                "bot_ids": cleaned_bots,
                "reset_other_overrides": reset_other_overrides,
                "timeout_seconds": timeout_seconds,
            },
            daemon=True,
        )
        worker.start()
        return self.get_session(session_id)

    def _consume_output_text(self, rec: _AuthSessionRecord, text: str) -> None:
        secret_stripped = _strip_explicit_secrets(text, rec.secrets)
        combined = rec.partial_line + secret_stripped
        lines = combined.splitlines(keepends=True)
        next_partial = ""
        with self._lock:
            for item in lines:
                if item.endswith(("\n", "\r")):
                    line_text = item.rstrip("\r\n")
                    self._inspect_text_triggers_locked(rec, line_text)
                    rec.append_log_line(line_text)
                else:
                    next_partial = item
            rec.partial_line = next_partial
            if next_partial.strip():
                self._inspect_text_triggers_locked(rec, next_partial)
            rec.updated_at = _utc_now()

    def _inspect_text_triggers_locked(self, rec: _AuthSessionRecord, text: str) -> None:
        if rec.cancel_event.is_set() or rec.state in {"verifying", "completed", "failed", "canceled"}:
            return
        for match in _URL_RE.finditer(text):
            url = _sanitize_auth_url(match.group(0))
            if url is not None and rec.auth_url is None:
                rec.auth_url = url
        if _PROMPT_HINT_RE.search(text):
            rec.awaiting_input = True
            rec.state = "awaiting_input"
            prompt_line = redact(text).strip()
            if prompt_line:
                rec.input_prompt = prompt_line[:240]

    def _terminate_process(self, proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass

    def _run_auth_worker(
        self,
        *,
        rec: _AuthSessionRecord,
        profile: AcpAgentProfile,
        executable: str,
        method: AcpAuthMethodSpec,
        bind_scope: BindScope,
        bot_ids: tuple[str, ...],
        reset_other_overrides: bool,
        timeout_seconds: float,
    ) -> None:
        try:
            if method.kind == "terminal":
                self._run_terminal_auth(
                    rec=rec,
                    profile=profile,
                    executable=executable,
                    method=method,
                    bind_scope=bind_scope,
                    bot_ids=bot_ids,
                    reset_other_overrides=reset_other_overrides,
                    timeout_seconds=timeout_seconds,
                )
            else:
                self._run_protocol_auth(
                    rec=rec,
                    profile=profile,
                    executable=executable,
                    method=method,
                    bind_scope=bind_scope,
                    bot_ids=bot_ids,
                    reset_other_overrides=reset_other_overrides,
                    timeout_seconds=timeout_seconds,
                )
        except Exception as exc:  # pragma: no cover - defensive final safety net
            with self._lock:
                if rec.state not in {"completed", "canceled"}:
                    rec.state = "failed"
                    rec.awaiting_input = False
                    rec.error = _sanitize_output(str(exc), rec.secrets) or "ACP 授权失败"
                    rec.updated_at = _utc_now()

    def _run_protocol_auth(
        self,
        *,
        rec: _AuthSessionRecord,
        profile: AcpAgentProfile,
        executable: str,
        method: AcpAuthMethodSpec,
        bind_scope: BindScope,
        bot_ids: tuple[str, ...],
        reset_other_overrides: bool,
        timeout_seconds: float,
    ) -> None:
        with self._lock:
            rec.state = "running"
            rec.updated_at = _utc_now()

        client = self._client_factory(profile)

        def on_line(line: str) -> None:
            self._consume_output_text(rec, line + "\n")

        try:
            auth_info = client.authenticate_agent(
                method.id,
                timeout_seconds=timeout_seconds,
                on_stderr_line=on_line,
                cancel_event=rec.cancel_event,
            )
        except AcpBlockedError as exc:
            with self._lock:
                if rec.cancel_event.is_set():
                    rec.state = "canceled"
                    rec.error = None
                else:
                    rec.state = "failed"
                    rec.error = _sanitize_output(str(exc), rec.secrets)
                rec.awaiting_input = False
                rec.updated_at = _utc_now()
            return

        grant = self._finalize_and_register(
            profile,
            executable=executable,
            auth_method_id=method.id,
            auth_method_name=method.name,
            runtime_auth_method=method.id,
            agent_name=auth_info.get("agent_name"),
            agent_version=auth_info.get("agent_version"),
            bind_scope=bind_scope,
            bot_ids=bot_ids,
            reset_other_overrides=reset_other_overrides,
        )
        with self._lock:
            rec.state = "completed"
            rec.awaiting_input = False
            rec.grant = grant.to_dict()
            rec.append_log_line(f"官方授权验证通过，已签发凭证 {grant.credential_id} 并绑定到指定 Bot。")
            rec.updated_at = _utc_now()

    def _run_terminal_auth(
        self,
        *,
        rec: _AuthSessionRecord,
        profile: AcpAgentProfile,
        executable: str,
        method: AcpAuthMethodSpec,
        bind_scope: BindScope,
        bot_ids: tuple[str, ...],
        reset_other_overrides: bool,
        timeout_seconds: float,
    ) -> None:
        merged_env = profile.resolved_env(self._environ)
        for key, value in method.env:
            merged_env[key] = value
        cmd = [executable, *profile.command[1:], *method.args]

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=merged_env,
                cwd=tempfile.gettempdir(),
                shell=False,
                bufsize=0,
            )
        except OSError as exc:
            with self._lock:
                rec.state = "failed"
                rec.error = _sanitize_output(f"启动官方授权命令失败: {exc}", rec.secrets)
                rec.updated_at = _utc_now()
            return

        with self._lock:
            rec.process = proc
            rec.state = "running"
            rec.updated_at = _utc_now()

        def read_loop() -> None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            stdout = proc.stdout
            if stdout is None:
                return
            try:
                while True:
                    chunk = stdout.read(1024)
                    if not chunk:
                        break
                    text = decoder.decode(chunk, final=False)
                    if text:
                        self._consume_output_text(rec, text)
                tail = decoder.decode(b"", final=True)
                if tail:
                    self._consume_output_text(rec, tail)
            except OSError:
                return

        reader = threading.Thread(target=read_loop, daemon=True)
        reader.start()

        deadline = time.monotonic() + timeout_seconds
        try:
            while proc.poll() is None:
                if rec.cancel_event.is_set():
                    self._terminate_process(proc)
                    reader.join(timeout=2.0)
                    with self._lock:
                        rec.state = "canceled"
                        rec.awaiting_input = False
                        rec.process = None
                        rec.append_log_line("已取消此次 ACP 授权。")
                        rec.updated_at = _utc_now()
                    return
                if time.monotonic() > deadline:
                    self._terminate_process(proc)
                    reader.join(timeout=2.0)
                    with self._lock:
                        rec.state = "failed"
                        rec.awaiting_input = False
                        rec.process = None
                        rec.error = "ACP 授权等待超时，请重新发起授权"
                        rec.updated_at = _utc_now()
                    return
                time.sleep(0.1)

            reader.join(timeout=2.0)
            returncode = proc.returncode
        finally:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            with self._lock:
                rec.process = None

        with self._lock:
            if rec.partial_line.strip():
                rec.append_log_line(rec.partial_line)
                rec.partial_line = ""
            if rec.cancel_event.is_set():
                rec.state = "canceled"
                rec.awaiting_input = False
                rec.updated_at = _utc_now()
                return
            if returncode != 0:
                tail_err = rec.logs[-1] if rec.logs else f"授权进程退出码 {returncode}"
                rec.state = "failed"
                rec.awaiting_input = False
                rec.error = tail_err
                rec.updated_at = _utc_now()
                return
            rec.state = "verifying"
            rec.awaiting_input = False
            rec.append_log_line("官方授权已提交，正在验证 ACP 会话并自动签发凭证...")
            rec.updated_at = _utc_now()

        client = self._client_factory(replace(profile, auth_method=None))
        try:
            readiness = client.probe_readiness(
                timeout_seconds=15.0,
                check_session=True,
                auth_method_override=None,
                prefer_terminal_auth=True,
            )
            chosen_runtime_auth: str | None = None
            if not readiness["authenticated"] and readiness["auth_required"]:
                candidate_id = _select_post_auth_agent_method(readiness["auth_methods"])
                if candidate_id:
                    readiness = client.probe_readiness(
                        timeout_seconds=15.0,
                        check_session=True,
                        auth_method_override=candidate_id,
                        prefer_terminal_auth=True,
                    )
                    if readiness["authenticated"]:
                        chosen_runtime_auth = candidate_id
        except AcpBlockedError as exc:
            with self._lock:
                rec.state = "failed"
                rec.error = _sanitize_output(str(exc), rec.secrets)
                rec.updated_at = _utc_now()
            return

        if not readiness["authenticated"]:
            with self._lock:
                rec.state = "failed"
                rec.error = readiness["auth_error"] or "授权完成但 ACP 会话仍需登录认证，请重试"
                rec.updated_at = _utc_now()
            return

        grant = self._finalize_and_register(
            profile,
            executable=executable,
            auth_method_id=method.id,
            auth_method_name=method.name,
            runtime_auth_method=chosen_runtime_auth,
            agent_name=readiness["agent_name"],
            agent_version=readiness["agent_version"],
            bind_scope=bind_scope,
            bot_ids=bot_ids,
            reset_other_overrides=reset_other_overrides,
        )
        with self._lock:
            rec.state = "completed"
            rec.grant = grant.to_dict()
            rec.append_log_line(f"已验证连接并注册凭证 {grant.credential_id}，绑定配置已生效。")
            rec.updated_at = _utc_now()

    def get_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._sessions.get(session_id)
            if rec is None:
                raise KeyError(f"ACP auth session not found: {session_id}")
            return rec.snapshot()

    def submit_input(self, session_id: str, value: str) -> dict[str, Any]:
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError("授权回执内容不能为空")
        cleaned = value.strip()
        with self._lock:
            rec = self._sessions.get(session_id)
            if rec is None:
                raise KeyError(f"ACP auth session not found: {session_id}")
            if rec.state not in {"running", "awaiting_input"} or rec.process is None or rec.process.stdin is None:
                raise ValueError("当前授权会话不处于可输入回调的状态")
            if rec.process.poll() is not None:
                raise ValueError("授权进程已结束")
            proc = rec.process
            stdin = proc.stdin

        try:
            stdin.write((cleaned + "\n").encode("utf-8"))
            stdin.flush()
        except OSError as exc:
            raise ValueError(f"写入授权回调失败: {exc}") from exc

        with self._lock:
            rec.awaiting_input = False
            rec.state = "running"
            # Never store or echo the submitted callback/code in logs.
            rec.append_log_line("已提交授权回执，正在向官方服务交换凭证...")
            rec.updated_at = _utc_now()
            return rec.snapshot()

    def cancel_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._sessions.get(session_id)
            if rec is None:
                raise KeyError(f"ACP auth session not found: {session_id}")
            rec.cancel_event.set()
            proc = rec.process
            if rec.state in {"starting", "running", "awaiting_input", "verifying"}:
                rec.state = "canceled"
                rec.awaiting_input = False
                rec.updated_at = _utc_now()
        if proc is not None:
            self._terminate_process(proc)
        return self.get_session(session_id)

    def close(self) -> None:
        with self._lock:
            recs = list(self._sessions.values())
        for rec in recs:
            rec.cancel_event.set()
            if rec.process is not None:
                self._terminate_process(rec.process)
