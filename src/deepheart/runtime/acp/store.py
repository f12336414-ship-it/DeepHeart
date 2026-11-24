"""Persistent atomic storage for UI-managed ACP agent profiles and bot bindings."""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from filelock import FileLock

from deepheart.runtime.storage.store import _json

from .protocol import (
    AcpAgentProfile,
    AcpAuthorizationGrant,
    AcpBlockedError,
    validate_acp_agent_id,
)


_AGENT_KEYS = frozenset({
    "agent_id",
    "name",
    "command",
    "env",
    "passthrough_env",
    "auth_method",
    "mode",
    "model",
    "permission_policy",
    "timeout_seconds",
    "authorization",
})
_AUTH_GRANT_KEYS = frozenset({
    "credential_id",
    "auth_method_id",
    "auth_method_name",
    "agent_name",
    "agent_version",
    "authorized_at",
    "verified_at",
    "fingerprint",
    "status",
})
_STORE_TOP_KEYS = frozenset({"agents", "default_agent", "global_binding", "bot_bindings", "role_bindings"})
_ROLE_TOOLS = frozenset({"codex", "claude", "agy", "acp"})
_ROLES = frozenset({"coder", "reviewer"})
_CODING_ONLY_MODES = frozenset({"codex", "claude", "agy"})
_VALID_BOT_MODES = frozenset({"inherit", "acp", "codex", "claude", "agy", "direct"})
_BOT_ID_PATTERN = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,63}\Z")

RoleToolKind = Literal["codex", "claude", "agy", "acp"]
RoleKind = Literal["coder", "reviewer"]
BotBindingMode = Literal["inherit", "acp", "codex", "claude", "agy", "direct"]


def acp_state_root(state_dir: Path) -> Path:
    """Resolve controller root even when a caller passes ``state_dir / 'runner'``."""
    resolved = Path(state_dir).resolve()
    return resolved.parent if resolved.name == "runner" else resolved


def _validate_bot_id(bot_id: str) -> str:
    if not isinstance(bot_id, str) or not _BOT_ID_PATTERN.fullmatch(bot_id):
        raise AcpBlockedError(f"Invalid bot identifier for binding: {bot_id!r}")
    return bot_id


def _parse_authorization_grant(raw: object) -> AcpAuthorizationGrant | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise AcpBlockedError("ACP agent 'authorization' must be a JSON object")
    unknown = set(raw) - _AUTH_GRANT_KEYS
    if unknown:
        raise AcpBlockedError(f"Unsupported ACP authorization fields: {', '.join(sorted(unknown))}")
    for required in (
        "credential_id",
        "auth_method_id",
        "auth_method_name",
        "authorized_at",
        "verified_at",
        "fingerprint",
    ):
        if required not in raw:
            raise AcpBlockedError(f"ACP authorization requires {required!r}")
    return AcpAuthorizationGrant(
        credential_id=raw["credential_id"],
        auth_method_id=raw["auth_method_id"],
        auth_method_name=raw["auth_method_name"],
        agent_name=raw.get("agent_name"),
        agent_version=raw.get("agent_version"),
        authorized_at=raw["authorized_at"],
        verified_at=raw["verified_at"],
        fingerprint=raw["fingerprint"],
        status=raw.get("status", "authorized"),
    )


def parse_agent_entry(raw: object) -> AcpAgentProfile:
    """Validate and construct an ``AcpAgentProfile`` from decoded JSON."""
    if not isinstance(raw, Mapping):
        raise AcpBlockedError("Each ACP agent entry must be a JSON object")
    unknown = set(raw) - _AGENT_KEYS
    if unknown:
        raise AcpBlockedError(f"Unsupported ACP agent fields: {', '.join(sorted(unknown))}")
    for required in ("agent_id", "command"):
        if required not in raw:
            raise AcpBlockedError(f"ACP agent entry requires {required!r}")
    command = raw["command"]
    if isinstance(command, str) or not isinstance(command, list):
        raise AcpBlockedError("ACP agent 'command' must be a list of arguments")
    env = raw.get("env")
    if env is None:
        env = {}
    elif not isinstance(env, Mapping):
        raise AcpBlockedError("ACP agent 'env' must be a key/value object")
    passthrough = raw.get("passthrough_env")
    if passthrough is None:
        passthrough = []
    elif isinstance(passthrough, str) or not isinstance(passthrough, list):
        raise AcpBlockedError("ACP agent 'passthrough_env' must be a list of strings")
    return AcpAgentProfile(
        agent_id=raw["agent_id"],
        name=raw.get("name", raw["agent_id"]),
        command=tuple(command),
        env=env,
        passthrough_env=tuple(passthrough),
        auth_method=raw.get("auth_method"),
        mode=raw.get("mode"),
        model=raw.get("model"),
        permission_policy=raw.get("permission_policy", "allow_read"),
        timeout_seconds=raw.get("timeout_seconds", 600.0),
        authorization=_parse_authorization_grant(raw.get("authorization")),
    )


def _serialize_agent(profile: AcpAgentProfile) -> dict[str, Any]:
    return {
        "agent_id": profile.agent_id,
        "name": profile.name,
        "command": list(profile.command),
        "env": dict(profile.env),
        "passthrough_env": list(profile.passthrough_env),
        "auth_method": profile.auth_method,
        "mode": profile.mode,
        "model": profile.model,
        "permission_policy": profile.permission_policy,
        "timeout_seconds": profile.timeout_seconds,
        "authorization": profile.authorization.to_dict() if profile.authorization is not None else None,
    }


@dataclass(frozen=True, slots=True)
class GlobalAcpBinding:
    """Cluster-wide default binding allowing one ACP agent to power all Bots."""

    enabled: bool = False
    agent_id: str | None = None

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise AcpBlockedError("global_binding.enabled must be a boolean")
        if self.agent_id is not None:
            if not isinstance(self.agent_id, str):
                raise AcpBlockedError("global_binding.agent_id must be a string or null")
            cleaned = self.agent_id.strip() or None
            if cleaned is not None:
                validate_acp_agent_id(cleaned)
            object.__setattr__(self, "agent_id", cleaned)


@dataclass(frozen=True, slots=True)
class BotExecutionBinding:
    """Per-Bot execution engine override (or explicit inheritance)."""

    mode: BotBindingMode = "inherit"
    agent_id: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in _VALID_BOT_MODES:
            raise AcpBlockedError(f"Unsupported bot binding mode: {self.mode!r}")
        if self.agent_id is not None:
            if not isinstance(self.agent_id, str):
                raise AcpBlockedError("bot binding agent_id must be a string or null")
            cleaned = self.agent_id.strip() or None
            if cleaned is not None:
                if self.mode != "acp":
                    raise AcpBlockedError("agent_id can only be specified when mode is 'acp'")
                validate_acp_agent_id(cleaned)
            object.__setattr__(self, "agent_id", cleaned)


@dataclass(frozen=True, slots=True)
class RoleToolBinding:
    """Legacy persisted execution engine binding for coder/reviewer roles."""

    tool: RoleToolKind
    agent_id: str | None = None

    def __post_init__(self) -> None:
        if self.tool not in _ROLE_TOOLS:
            raise AcpBlockedError(f"Unsupported role tool: {self.tool!r}")
        if self.agent_id is not None:
            if self.tool != "acp":
                raise AcpBlockedError("agent_id can only be specified when tool is 'acp'")
            cleaned = self.agent_id.strip()
            if not cleaned:
                object.__setattr__(self, "agent_id", None)
            else:
                validate_acp_agent_id(cleaned)
                object.__setattr__(self, "agent_id", cleaned)


@dataclass(frozen=True, slots=True)
class AcpStoredConfig:
    """UI-persisted ACP agent catalog, global default, and per-Bot overrides."""

    agents: tuple[AcpAgentProfile, ...] = ()
    default_agent: str | None = None
    global_binding: GlobalAcpBinding = GlobalAcpBinding()
    bot_bindings: tuple[tuple[str, BotExecutionBinding], ...] = ()

    def bot_binding_for(self, bot_id: str) -> BotExecutionBinding | None:
        for name, binding in self.bot_bindings:
            if name == bot_id:
                return binding
        return None

    def binding_for(self, role: RoleKind) -> RoleToolBinding | None:
        binding = self.bot_binding_for(role)
        if binding is None or binding.mode not in _ROLE_TOOLS:
            return None
        return RoleToolBinding(tool=binding.mode, agent_id=binding.agent_id)  # type: ignore[arg-type]

    @property
    def role_bindings(self) -> tuple[tuple[str, RoleToolBinding], ...]:
        items: list[tuple[str, RoleToolBinding]] = []
        for role in ("coder", "reviewer"):
            binding = self.binding_for(role)
            if binding is not None:
                items.append((role, binding))
        return tuple(items)

    def agent_map(self) -> dict[str, AcpAgentProfile]:
        return {profile.agent_id: profile for profile in self.agents}


class AcpConfigStore:
    """Thread/process-safe JSON store for UI-configured ACP agents and bindings."""

    def __init__(self, state_dir: Path) -> None:
        self.root = acp_state_root(state_dir)
        self.path = self.root / "acp_config.json"
        self._lock = FileLock(str(self.root / ".acp_config.lock"), timeout=5)

    def _ensure_root(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _load_unlocked(self) -> AcpStoredConfig:
        if self.path.is_symlink():
            raise AcpBlockedError("ACP config file must not be a symbolic link")
        if not self.path.exists():
            return AcpStoredConfig()
        try:
            with self.path.open(encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AcpBlockedError(f"Could not read ACP config {self.path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise AcpBlockedError("Stored ACP config must be a JSON object")
        unknown = set(payload) - _STORE_TOP_KEYS
        if unknown:
            raise AcpBlockedError(f"Unsupported stored ACP config keys: {', '.join(sorted(unknown))}")

        raw_agents = payload.get("agents", [])
        if not isinstance(raw_agents, list):
            raise AcpBlockedError("Stored ACP config 'agents' must be a list")
        agents: list[AcpAgentProfile] = []
        seen_ids: set[str] = set()
        for entry in raw_agents:
            profile = parse_agent_entry(entry)
            if profile.agent_id in seen_ids:
                raise AcpBlockedError(f"Duplicate ACP agent ID in stored config: {profile.agent_id!r}")
            seen_ids.add(profile.agent_id)
            agents.append(profile)

        default_agent = payload.get("default_agent")
        if default_agent is not None:
            validate_acp_agent_id(default_agent)

        raw_global = payload.get("global_binding")
        if raw_global is None:
            global_binding = GlobalAcpBinding()
        else:
            if not isinstance(raw_global, Mapping) or set(raw_global) - {"enabled", "agent_id"}:
                raise AcpBlockedError("Invalid stored global_binding configuration")
            global_binding = GlobalAcpBinding(
                enabled=raw_global.get("enabled", False),
                agent_id=raw_global.get("agent_id"),
            )

        binding_map: dict[str, BotExecutionBinding] = {}
        raw_bot_bindings = payload.get("bot_bindings", {})
        if not isinstance(raw_bot_bindings, Mapping):
            raise AcpBlockedError("Stored ACP config 'bot_bindings' must be an object")
        for bot_id, item in raw_bot_bindings.items():
            _validate_bot_id(bot_id)
            if not isinstance(item, Mapping) or set(item) - {"mode", "agent_id"} or "mode" not in item:
                raise AcpBlockedError(f"Invalid stored bot binding for {bot_id!r}")
            binding = BotExecutionBinding(mode=item["mode"], agent_id=item.get("agent_id"))
            if binding.mode != "inherit":
                binding_map[bot_id] = binding

        raw_legacy_roles = payload.get("role_bindings", {})
        if not isinstance(raw_legacy_roles, Mapping):
            raise AcpBlockedError("Stored ACP config 'role_bindings' must be an object")
        for role, item in raw_legacy_roles.items():
            if role not in _ROLES or not isinstance(item, Mapping):
                raise AcpBlockedError(f"Invalid stored role binding for {role!r}")
            if set(item) - {"tool", "agent_id"} or "tool" not in item:
                raise AcpBlockedError(f"Invalid role binding fields for {role!r}")
            legacy = RoleToolBinding(tool=item["tool"], agent_id=item.get("agent_id"))
            if role not in binding_map:
                binding_map[role] = BotExecutionBinding(mode=legacy.tool, agent_id=legacy.agent_id)

        ordered = tuple((bot_id, binding_map[bot_id]) for bot_id in sorted(binding_map))
        return AcpStoredConfig(
            agents=tuple(agents),
            default_agent=default_agent,
            global_binding=global_binding,
            bot_bindings=ordered,
        )

    def load(self) -> AcpStoredConfig:
        if self.path.is_symlink():
            raise AcpBlockedError("ACP config file must not be a symbolic link")
        if not self.path.exists():
            return AcpStoredConfig()
        with self._lock:
            return self._load_unlocked()

    def _save_unlocked(self, config: AcpStoredConfig) -> None:
        self._ensure_root()
        serialized = _json(
            {
                "default_agent": config.default_agent,
                "global_binding": {
                    "enabled": config.global_binding.enabled,
                    "agent_id": config.global_binding.agent_id,
                },
                "agents": [_serialize_agent(profile) for profile in config.agents],
                "bot_bindings": {
                    bot_id: {"mode": binding.mode, "agent_id": binding.agent_id}
                    for bot_id, binding in config.bot_bindings
                    if binding.mode != "inherit"
                },
            }
        )
        tmp_path = self.root / f".acp_config.{uuid.uuid4().hex}.tmp"
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.replace(tmp_path, self.path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def save(self, config: AcpStoredConfig) -> None:
        self._ensure_root()
        with self._lock:
            self._save_unlocked(config)

    def upsert_agent(
        self,
        profile: AcpAgentProfile,
        *,
        preserve_env_keys: Iterable[str] = (),
        set_default: bool = False,
    ) -> AcpStoredConfig:
        self._ensure_root()
        with self._lock:
            current = self._load_unlocked()
            prev_map = current.agent_map()
            effective_profile = profile
            if profile.agent_id in prev_map and preserve_env_keys:
                prev_env = dict(prev_map[profile.agent_id].env)
                merged_env = dict(profile.env)
                for key in preserve_env_keys:
                    if key in prev_env and key not in merged_env:
                        merged_env[key] = prev_env[key]
                effective_profile = replace(profile, env=tuple(merged_env.items()))

            next_agents: list[AcpAgentProfile] = []
            replaced = False
            for existing in current.agents:
                if existing.agent_id == effective_profile.agent_id:
                    next_agents.append(effective_profile)
                    replaced = True
                else:
                    next_agents.append(existing)
            if not replaced:
                next_agents.append(effective_profile)

            next_default = current.default_agent
            if set_default or (next_default is None and len(next_agents) == 1):
                next_default = effective_profile.agent_id

            updated = AcpStoredConfig(
                agents=tuple(next_agents),
                default_agent=next_default,
                global_binding=current.global_binding,
                bot_bindings=current.bot_bindings,
            )
            self._save_unlocked(updated)
            return updated

    def set_authorization(self, agent_id: str, grant: AcpAuthorizationGrant | None) -> AcpStoredConfig:
        validate_acp_agent_id(agent_id)
        self._ensure_root()
        with self._lock:
            current = self._load_unlocked()
            found = False
            next_agents: list[AcpAgentProfile] = []
            for existing in current.agents:
                if existing.agent_id == agent_id:
                    next_agents.append(replace(existing, authorization=grant))
                    found = True
                else:
                    next_agents.append(existing)
            if not found:
                raise KeyError(f"ACP agent not found in UI config: {agent_id}")
            updated = AcpStoredConfig(
                agents=tuple(next_agents),
                default_agent=current.default_agent,
                global_binding=current.global_binding,
                bot_bindings=current.bot_bindings,
            )
            self._save_unlocked(updated)
            return updated

    def delete_agent(self, agent_id: str) -> AcpStoredConfig:
        validate_acp_agent_id(agent_id)
        self._ensure_root()
        with self._lock:
            current = self._load_unlocked()
            if agent_id not in current.agent_map():
                raise KeyError(f"ACP agent not found in UI config: {agent_id}")
            if current.global_binding.enabled and current.global_binding.agent_id == agent_id:
                raise ValueError(
                    f"ACP agent {agent_id!r} is currently bound as global default; change or disable global binding first"
                )
            for bot_id, binding in current.bot_bindings:
                if binding.mode == "acp" and binding.agent_id == agent_id:
                    raise ValueError(
                        f"ACP agent {agent_id!r} is currently bound to role {bot_id!r}; unbind it first"
                    )
            next_agents = tuple(p for p in current.agents if p.agent_id != agent_id)
            next_default = None if current.default_agent == agent_id else current.default_agent
            updated = AcpStoredConfig(
                agents=next_agents,
                default_agent=next_default,
                global_binding=current.global_binding,
                bot_bindings=current.bot_bindings,
            )
            self._save_unlocked(updated)
            return updated

    def set_bindings(
        self,
        *,
        global_binding: GlobalAcpBinding | None = None,
        bot_bindings: Mapping[str, BotExecutionBinding | None] | None = None,
        default_agent: str | None = None,
        update_default: bool = False,
        known_agent_ids: Iterable[str] = (),
    ) -> AcpStoredConfig:
        self._ensure_root()
        with self._lock:
            current = self._load_unlocked()
            valid_ids = {p.agent_id for p in current.agents} | set(known_agent_ids)

            next_global = current.global_binding
            if global_binding is not None:
                if global_binding.enabled:
                    if global_binding.agent_id is not None:
                        if global_binding.agent_id not in valid_ids:
                            raise ValueError(f"Unknown ACP agent {global_binding.agent_id!r} for global binding")
                    elif not valid_ids:
                        raise ValueError("Configure at least one ACP agent before enabling global ACP binding")
                next_global = global_binding

            binding_map = dict(current.bot_bindings)
            for bot_id, binding in (bot_bindings or {}).items():
                _validate_bot_id(bot_id)
                if binding is None or binding.mode == "inherit":
                    binding_map.pop(bot_id, None)
                    continue
                is_coding_role = bot_id in _ROLES
                if is_coding_role and binding.mode == "direct":
                    raise ValueError(f"Coding role {bot_id!r} cannot use 'direct' assistant mode")
                if not is_coding_role and binding.mode in _CODING_ONLY_MODES:
                    raise ValueError(f"Assistant bot {bot_id!r} cannot use coding CLI tool {binding.mode!r}")
                if binding.mode == "acp":
                    if binding.agent_id is not None:
                        if binding.agent_id not in valid_ids:
                            raise ValueError(f"Unknown ACP agent {binding.agent_id!r} for bot {bot_id!r}")
                    elif not valid_ids:
                        raise ValueError(f"Configure at least one ACP agent before binding {bot_id!r} to acp")
                binding_map[bot_id] = binding

            next_default = current.default_agent
            if update_default:
                if default_agent is not None:
                    validate_acp_agent_id(default_agent)
                    if default_agent not in valid_ids:
                        raise ValueError(f"Unknown default ACP agent: {default_agent!r}")
                next_default = default_agent

            ordered_bindings = tuple((name, binding_map[name]) for name in sorted(binding_map))
            updated = AcpStoredConfig(
                agents=current.agents,
                default_agent=next_default,
                global_binding=next_global,
                bot_bindings=ordered_bindings,
            )
            self._save_unlocked(updated)
            return updated

    def set_role_bindings(
        self,
        *,
        coder: RoleToolBinding | None = None,
        reviewer: RoleToolBinding | None = None,
        default_agent: str | None = None,
        update_default: bool = False,
        known_agent_ids: Iterable[str] = (),
    ) -> AcpStoredConfig:
        patches: dict[str, BotExecutionBinding | None] = {}
        if coder is not None:
            patches["coder"] = BotExecutionBinding(mode=coder.tool, agent_id=coder.agent_id)
        if reviewer is not None:
            patches["reviewer"] = BotExecutionBinding(mode=reviewer.tool, agent_id=reviewer.agent_id)
        return self.set_bindings(
            bot_bindings=patches,
            default_agent=default_agent,
            update_default=update_default,
            known_agent_ids=known_agent_ids,
        )
