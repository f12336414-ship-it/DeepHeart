"""Vendor-neutral ACP (Agent Client Protocol) contracts and security policies.

This module intentionally has zero dependencies on the third-party ``acp`` SDK
or higher architectural layers so bots, adapters, and tests can program against
stable DeepHeart interfaces.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any, Literal, Protocol, runtime_checkable

from deepheart.runtime.sandbox import ToolBlockedError, ToolExecutionError


ACP_AGENT_ID_PATTERN = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}\Z")
ACP_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_CREDENTIAL_ID_PATTERN = re.compile(r"(?:acpcred_[a-f0-9]{16}|[A-Za-z0-9_.-]{6,64})\Z")
_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_ENV_VAR_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

AcpPermissionPolicyName = Literal["deny_all", "allow_read", "allow_all"]
_VALID_PERMISSION_POLICIES = frozenset({"deny_all", "allow_read", "allow_all"})
_READ_ONLY_TOOL_KINDS = frozenset({"read", "search", "think"})

_POSIX_SAFE_ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR")
_WINDOWS_SAFE_ENV_KEYS = (
    *_POSIX_SAFE_ENV_KEYS,
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
)


class AcpError(RuntimeError):
    """Base error for DeepHeart ACP operations."""


class AcpBlockedError(ToolBlockedError, AcpError):
    """ACP configuration, executable, environment, or handshake precondition failed."""


class AcpExecutionError(ToolExecutionError, AcpError):
    """An ACP turn failed, timed out, was canceled, or returned invalid output."""


class AcpTurnTimeout(AcpExecutionError):
    """The prompt exceeded its deadline after the session started."""


class AcpQuotaError(AcpExecutionError):
    """The upstream ACP agent/model reported quota or rate-limit exhaustion."""


_QUOTA_SIGNAL_RE = re.compile(
    r"(?i)\b(?:individual\s+quota\s+reached|quota\s+(?:exceeded|reached|exhausted|limit)|insufficient_quota|usage\s+limit(?:\s+reached)?|credit\s+balance\s+is\s+too\s+low|out\s+of\s+credits?|rate\s+limit\s+exceeded|too\s+many\s+requests|resource_exhausted)\b|额度已用尽|配额已用尽|配额不足|余额不足"
)
_QUOTA_RESET_RE = re.compile(r"(?i)resets?\s+in\s+([0-9a-zA-Z\s:]+?)(?:[.,!]|$)")


def detect_acp_quota_message(raw_text: str) -> str | None:
    """Detect upstream ACP quota/rate-limit notices and translate to a clear user-facing error."""
    candidate = str(raw_text or "").strip()
    if not candidate or len(candidate) > 1200:
        return None
    if candidate.startswith("{"):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict) and not (
                parsed.get("error") or parsed.get("code") in {"quota_exceeded", "insufficient_quota", "rate_limit_exceeded"}
            ):
                return None
        except json.JSONDecodeError:
            pass
    if not _QUOTA_SIGNAL_RE.search(candidate):
        return None
    m_reset = _QUOTA_RESET_RE.search(candidate)
    if m_reset:
        reset_str = re.sub(r"\s+", " ", m_reset.group(1)).strip()
        if reset_str:
            return f"模型额度已用尽（预计 {reset_str} 后重置），请等待重置或在控制台切换其他模型/账号。"
    return "模型额度已用尽或触发上游限流，请稍后重试或在控制台切换其他模型/账号。"


def validate_acp_agent_id(agent_id: str) -> str:
    """Validate and return a safe ACP agent identifier."""
    if not isinstance(agent_id, str) or not ACP_AGENT_ID_PATTERN.fullmatch(agent_id) or ".." in agent_id:
        raise AcpBlockedError(f"Invalid ACP agent identifier: {agent_id!r}")
    return agent_id


def validate_acp_session_id(session_id: str) -> str:
    """Validate an ACP session identifier, rejecting slashes and path traversal."""
    if not isinstance(session_id, str) or ".." in session_id or not ACP_SESSION_ID_PATTERN.fullmatch(session_id):
        raise ValueError(f"Invalid ACP session identifier: {session_id!r}")
    return session_id


def _normalize_env_pairs(raw: Mapping[str, str] | Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    items = raw.items() if isinstance(raw, Mapping) else raw
    pairs: dict[str, str] = {}
    for entry in items:
        if not isinstance(entry, tuple) or len(entry) != 2:
            raise AcpBlockedError("ACP environment entries must be (key, value) pairs")
        key, value = entry
        if (
            not isinstance(key, str)
            or not _ENV_VAR_NAME.fullmatch(key)
            or not isinstance(value, str)
            or "\x00" in value
        ):
            raise AcpBlockedError(f"Invalid ACP environment setting for {key!r}")
        pairs[key] = value
    return tuple(pairs.items())


def _normalize_passthrough_env(names: Iterable[str]) -> tuple[str, ...]:
    if isinstance(names, str):
        raise AcpBlockedError("ACP passthrough_env must be a list of environment variable names")
    seen: dict[str, None] = {}
    for name in names:
        if not isinstance(name, str) or not _ENV_VAR_NAME.fullmatch(name):
            raise AcpBlockedError(f"Invalid ACP passthrough_env variable name: {name!r}")
        seen[name] = None
    return tuple(seen)


def _optional_nonempty_str(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise AcpBlockedError(f"ACP {label} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True, slots=True)
class AcpAuthMethodSpec:
    """Normalized ACP authentication method advertised during ``initialize``."""

    id: str
    name: str
    description: str | None = None
    kind: Literal["agent", "terminal"] = "agent"
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    is_api_key: bool = False
    recommended: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip() or "\x00" in self.id:
            raise AcpBlockedError("ACP auth method id must be a non-empty string")
        object.__setattr__(self, "id", self.id.strip())
        if not isinstance(self.name, str) or not self.name.strip() or "\x00" in self.name:
            raise AcpBlockedError("ACP auth method name must be a non-empty string")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(
            self, "description", _optional_nonempty_str(self.description, "auth method description")
        )
        if self.kind not in {"agent", "terminal"}:
            raise AcpBlockedError(f"Unsupported ACP auth method kind: {self.kind!r}")
        if isinstance(self.args, str):
            raise AcpBlockedError("ACP auth method args must be a sequence of strings")
        args_tuple = tuple(self.args)
        if any(not isinstance(part, str) or "\x00" in part for part in args_tuple):
            raise AcpBlockedError("ACP auth method args must be clean strings")
        object.__setattr__(self, "args", args_tuple)
        object.__setattr__(self, "env", _normalize_env_pairs(self.env))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "kind": self.kind,
            "args": list(self.args),
            "has_env": bool(self.env),
            "is_api_key": self.is_api_key,
            "recommended": self.recommended,
        }


@dataclass(frozen=True, slots=True)
class AcpAuthorizationGrant:
    """Non-secret DeepHeart credential registration record issued after verified ACP auth."""

    credential_id: str
    auth_method_id: str
    auth_method_name: str
    authorized_at: str
    verified_at: str
    fingerprint: str
    agent_name: str | None = None
    agent_version: str | None = None
    status: Literal["authorized", "revoked"] = "authorized"

    def __post_init__(self) -> None:
        if not isinstance(self.credential_id, str) or not _CREDENTIAL_ID_PATTERN.fullmatch(self.credential_id):
            raise AcpBlockedError(f"Invalid ACP credential_id: {self.credential_id!r}")
        for label, val in (
            ("auth_method_id", self.auth_method_id),
            ("auth_method_name", self.auth_method_name),
            ("authorized_at", self.authorized_at),
            ("verified_at", self.verified_at),
        ):
            if not isinstance(val, str) or not val.strip() or "\x00" in val:
                raise AcpBlockedError(f"ACP authorization {label} must be a non-empty string")
            object.__setattr__(self, label, val.strip())
        if not isinstance(self.fingerprint, str) or not self.fingerprint.strip() or "\x00" in self.fingerprint:
            raise AcpBlockedError("ACP authorization fingerprint must be a non-empty string")
        object.__setattr__(self, "fingerprint", self.fingerprint.strip())
        object.__setattr__(self, "agent_name", _optional_nonempty_str(self.agent_name, "agent_name"))
        object.__setattr__(self, "agent_version", _optional_nonempty_str(self.agent_version, "agent_version"))
        if self.status not in {"authorized", "revoked"}:
            raise AcpBlockedError(f"Unsupported ACP authorization status: {self.status!r}")

    @classmethod
    def issue(
        cls,
        *,
        agent_id: str,
        executable: str,
        auth_method_id: str,
        auth_method_name: str,
        agent_name: str | None = None,
        agent_version: str | None = None,
    ) -> AcpAuthorizationGrant:
        """Issue a fresh non-secret DeepHeart credential registration after verified auth."""
        now = datetime.now(timezone.utc).isoformat()
        credential_id = f"acpcred_{secrets.token_hex(8)}"
        fingerprint = hashlib.sha256(
            f"{agent_id}|{executable}|{auth_method_id}|{now}".encode("utf-8")
        ).hexdigest()[:16]
        return cls(
            credential_id=credential_id,
            auth_method_id=auth_method_id,
            auth_method_name=auth_method_name,
            agent_name=agent_name,
            agent_version=agent_version,
            authorized_at=now,
            verified_at=now,
            fingerprint=fingerprint,
            status="authorized",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "credential_id": self.credential_id,
            "auth_method_id": self.auth_method_id,
            "auth_method_name": self.auth_method_name,
            "agent_name": self.agent_name,
            "agent_version": self.agent_version,
            "authorized_at": self.authorized_at,
            "verified_at": self.verified_at,
            "fingerprint": self.fingerprint,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class AcpAgentProfile:
    """Declared launch configuration and permission defaults for one ACP agent."""

    agent_id: str
    name: str
    command: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    passthrough_env: tuple[str, ...] = ()
    auth_method: str | None = None
    mode: str | None = None
    model: str | None = None
    permission_policy: AcpPermissionPolicyName = "allow_read"
    timeout_seconds: float = 600.0
    authorization: AcpAuthorizationGrant | None = None

    def __post_init__(self) -> None:
        validate_acp_agent_id(self.agent_id)
        if not isinstance(self.name, str) or not self.name.strip() or "\x00" in self.name:
            raise AcpBlockedError("ACP agent name must be a non-empty string")
        object.__setattr__(self, "name", self.name.strip())

        if isinstance(self.command, str) or not isinstance(self.command, Sequence):
            raise AcpBlockedError("ACP command must be a non-empty argument list")
        cmd = tuple(self.command)
        if not cmd or any(not isinstance(part, str) or not part.strip() or "\x00" in part for part in cmd):
            raise AcpBlockedError("ACP command parts must be non-empty strings")
        object.__setattr__(self, "command", cmd)

        object.__setattr__(self, "env", _normalize_env_pairs(self.env))
        object.__setattr__(self, "passthrough_env", _normalize_passthrough_env(self.passthrough_env))
        object.__setattr__(self, "auth_method", _optional_nonempty_str(self.auth_method, "auth_method"))
        object.__setattr__(self, "mode", _optional_nonempty_str(self.mode, "mode"))
        object.__setattr__(self, "model", _optional_nonempty_str(self.model, "model"))

        if self.permission_policy not in _VALID_PERMISSION_POLICIES:
            raise AcpBlockedError(f"Unsupported ACP permission policy: {self.permission_policy!r}")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise AcpBlockedError("ACP timeout_seconds must be a positive finite number")
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))
        if self.authorization is not None and not isinstance(self.authorization, AcpAuthorizationGrant):
            raise AcpBlockedError("ACP agent authorization must be an AcpAuthorizationGrant or None")

    def resolved_env(self, base_environ: Mapping[str, str] | None = None) -> dict[str, str]:
        """Build a child process environment without mutating ``os.environ``."""
        base = os.environ if base_environ is None else base_environ
        safe_keys = _WINDOWS_SAFE_ENV_KEYS if os.name == "nt" else _POSIX_SAFE_ENV_KEYS
        resolved: dict[str, str] = {key: base[key] for key in safe_keys if key in base}
        for key in self.passthrough_env:
            if key in base:
                resolved[key] = base[key]

        def expand(match: re.Match[str]) -> str:
            var_name = match.group(1)
            val = base.get(var_name, "")
            if not val:
                raise AcpBlockedError(f"ACP agent {self.agent_id!r} requires environment variable {var_name}")
            return val

        for key, raw_value in self.env:
            expanded = _ENV_VAR_REF.sub(expand, raw_value)
            if "\x00" in expanded:
                raise AcpBlockedError(f"ACP environment value for {key!r} contains invalid NUL bytes")
            resolved[key] = expanded
        return resolved

    def secret_values(self, base_environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
        """Return expanded configured secret values for diagnostic redaction."""
        base = os.environ if base_environ is None else base_environ
        secrets: set[str] = set()
        for key, raw_value in self.env:
            expanded = _ENV_VAR_REF.sub(lambda match: base.get(match.group(1), ""), raw_value)
            for candidate in (expanded, raw_value):
                if len(candidate) >= 6 and not candidate.startswith("${"):
                    secrets.add(candidate)
        for key in self.passthrough_env:
            val = base.get(key, "")
            if len(val) >= 6:
                secrets.add(val)
        return tuple(sorted(secrets, key=len, reverse=True))

    def public_summary(self, *, available: bool | None = None) -> dict[str, Any]:
        """Return a safe, secret-free summary suitable for API and UI display."""
        return {
            "agent_id": self.agent_id,
            "name": self.name,
            "executable": Path(self.command[0]).name,
            "auth_method": self.auth_method,
            "mode": self.mode,
            "model": self.model,
            "permission_policy": self.permission_policy,
            "timeout_seconds": self.timeout_seconds,
            "available": available,
            "authorization": self.authorization.to_dict() if self.authorization is not None else None,
        }


@dataclass(frozen=True, slots=True)
class AcpMcpServer:
    """Stdio MCP server descriptor passed into an ACP session."""

    name: str
    command: str
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise AcpBlockedError("ACP MCP server name must be a non-empty string")
        if not isinstance(self.command, str) or not self.command.strip():
            raise AcpBlockedError("ACP MCP server command must be a non-empty string")
        if isinstance(self.args, str):
            raise AcpBlockedError("ACP MCP server args must be a sequence of strings")
        args_tuple = tuple(self.args)
        if any(not isinstance(item, str) for item in args_tuple):
            raise AcpBlockedError("ACP MCP server args must be strings")
        object.__setattr__(self, "args", args_tuple)
        object.__setattr__(self, "env", _normalize_env_pairs(self.env))


@dataclass(frozen=True, slots=True)
class AcpPermissionOption:
    option_id: str
    name: str
    kind: Literal["allow_once", "allow_always", "reject_once", "reject_always"]


@dataclass(frozen=True, slots=True)
class AcpPermissionRequest:
    session_id: str
    tool_call_id: str
    title: str
    kind: str | None
    options: tuple[AcpPermissionOption, ...]


@dataclass(frozen=True, slots=True)
class AcpPermissionDecision:
    allowed: bool
    option_id: str | None = None


@dataclass(frozen=True, slots=True)
class AcpUpdateEvent:
    session_id: str
    kind: Literal[
        "message_chunk",
        "thought_chunk",
        "tool_call",
        "tool_call_update",
        "mode_update",
        "usage_update",
        "other",
    ]
    text: str = ""
    tool_call_id: str | None = None
    title: str | None = None
    status: str | None = None


@dataclass(frozen=True, slots=True)
class AcpSessionRequest:
    """Inputs needed to execute one prompt turn inside an ACP session."""

    cwd: Path
    prompt: str
    session_id: str | None = None
    additional_directories: tuple[Path, ...] = ()
    mcp_servers: tuple[AcpMcpServer, ...] = ()
    mode: str | None = None
    model: str | None = None
    system_context: str | None = None
    timeout_seconds: float | None = None
    image_jpeg: bytes | None = field(default=None, repr=False)
    reasoning_effort: Literal["low"] | None = None

    def __post_init__(self) -> None:
        if self.image_jpeg is not None and (not isinstance(self.image_jpeg, bytes)
                or not self.image_jpeg.startswith(b"\xff\xd8") or len(self.image_jpeg) > 1024 * 1024):
            raise AcpBlockedError("Expected one normalized JPEG of at most 1 MiB")
        object.__setattr__(self, "cwd", Path(self.cwd))
        object.__setattr__(self, "additional_directories", tuple(Path(p) for p in self.additional_directories))
        object.__setattr__(self, "mcp_servers", tuple(self.mcp_servers))
        if self.session_id is not None:
            validate_acp_session_id(self.session_id)
        if (
            self.timeout_seconds is not None
            and (
                isinstance(self.timeout_seconds, bool)
                or not isinstance(self.timeout_seconds, (int, float))
                or not math.isfinite(self.timeout_seconds)
                or self.timeout_seconds <= 0
            )
        ):
            raise AcpBlockedError("ACP session timeout_seconds must be positive and finite")


@dataclass(frozen=True, slots=True)
class AcpTurnResult:
    session_id: str
    text: str
    stop_reason: str
    agent_name: str | None = None
    agent_version: str | None = None
    updates: tuple[AcpUpdateEvent, ...] = ()
    usage: dict[str, Any] | None = None
    final_message: str | None = None


@runtime_checkable
class AcpPermissionHandler(Protocol):
    """Policy hook invoked when an ACP agent requests tool permission."""

    def decide(self, request: AcpPermissionRequest) -> AcpPermissionDecision: ...


@runtime_checkable
class AcpEventHandler(Protocol):
    """Observer hook invoked for streamed ACP session updates."""

    def on_update(self, event: AcpUpdateEvent) -> None: ...


@runtime_checkable
class AcpAgentClient(Protocol):
    """Transport-agnostic interface for running ACP agent turns."""

    @property
    def profile(self) -> AcpAgentProfile: ...

    def preflight(self) -> None: ...

    def run_turn(
        self,
        request: AcpSessionRequest,
        *,
        permission_handler: AcpPermissionHandler | None = None,
        event_handler: AcpEventHandler | None = None,
        cancel_event: Event | None = None,
    ) -> AcpTurnResult: ...


@runtime_checkable
class AcpClientFactory(Protocol):
    """Factory creating concrete ``AcpAgentClient`` instances from profiles."""

    def create(self, profile: AcpAgentProfile) -> AcpAgentClient: ...


class StaticPermissionPolicy:
    """Deterministic permission policy enforcing deny_all, allow_read, or allow_all."""

    def __init__(self, policy: AcpPermissionPolicyName = "allow_read") -> None:
        if policy not in _VALID_PERMISSION_POLICIES:
            raise AcpBlockedError(f"Unsupported ACP permission policy: {policy!r}")
        self.policy = policy

    def decide(self, request: AcpPermissionRequest) -> AcpPermissionDecision:
        if self.policy == "deny_all":
            return AcpPermissionDecision(allowed=False)
        if self.policy == "allow_read" and request.kind not in _READ_ONLY_TOOL_KINDS:
            return AcpPermissionDecision(allowed=False)
        for preferred_kind in ("allow_once", "allow_always"):
            for option in request.options:
                if option.kind == preferred_kind:
                    return AcpPermissionDecision(allowed=True, option_id=option.option_id)
        return AcpPermissionDecision(allowed=False)
