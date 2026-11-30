"""Registry and role resolution for configured external ACP agents."""

from __future__ import annotations

import json
import os
import shlex
import shutil
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from .protocol import AcpAgentProfile, AcpBlockedError, validate_acp_agent_id
from .store import AcpConfigStore, parse_agent_entry


_TOP_LEVEL_KEYS = frozenset({"default_agent", "agents"})
_QUICK_ENV_DEFINITIONS = (
    ("default", "DEEPHEART_ACP_CMD"),
    ("coder", "DEEPHEART_ACP_CODER_CMD"),
    ("reviewer", "DEEPHEART_ACP_REVIEWER_CMD"),
)
AgentSource = Literal["ui", "env"]


def _split_command(raw: str) -> tuple[str, ...]:
    try:
        tokens = shlex.split(raw, posix=os.name != "nt")
    except ValueError as exc:
        raise AcpBlockedError(f"Invalid ACP command line: {exc}") from exc
    if os.name == "nt":
        cleaned: list[str] = []
        for token in tokens:
            if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
                cleaned.append(token[1:-1])
            else:
                cleaned.append(token)
        tokens = cleaned
    if not tokens or any(not part.strip() for part in tokens):
        raise AcpBlockedError("ACP command cannot be empty")
    return tuple(tokens)


class AcpAgentRegistry:
    """Validated collection of ACP agent profiles loaded from UI store, config, or env."""

    def __init__(
        self,
        profiles: Iterable[AcpAgentProfile] = (),
        *,
        default_agent_id: str | None = None,
        sources: Mapping[str, AgentSource] | None = None,
    ) -> None:
        indexed: dict[str, AcpAgentProfile] = {}
        for profile in profiles:
            if profile.agent_id in indexed:
                raise AcpBlockedError(f"Duplicate ACP agent ID: {profile.agent_id!r}")
            indexed[profile.agent_id] = profile
        if default_agent_id is not None:
            validate_acp_agent_id(default_agent_id)
            if default_agent_id not in indexed:
                raise AcpBlockedError(f"Default ACP agent {default_agent_id!r} is not configured")
        self._profiles = indexed
        self.default_agent_id = default_agent_id
        self._sources: dict[str, AgentSource] = {
            agent_id: (sources[agent_id] if sources and agent_id in sources else "env")
            for agent_id in indexed
        }

    def source_for(self, agent_id: str) -> AgentSource:
        return self._sources.get(agent_id, "env")

    @classmethod
    def from_file(cls, path: Path) -> AcpAgentRegistry:
        try:
            with path.open(encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AcpBlockedError(f"Could not load ACP agents configuration {path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise AcpBlockedError("ACP agents configuration must be a JSON object")
        unknown = set(payload) - _TOP_LEVEL_KEYS
        if unknown:
            raise AcpBlockedError(f"Unsupported ACP config fields: {', '.join(sorted(unknown))}")
        raw_agents = payload.get("agents", [])
        if not isinstance(raw_agents, list):
            raise AcpBlockedError("ACP agents configuration 'agents' must be a list")
        profiles = [parse_agent_entry(item) for item in raw_agents]
        default_agent = payload.get("default_agent")
        if default_agent is not None and not isinstance(default_agent, str):
            raise AcpBlockedError("ACP config 'default_agent' must be a string")
        return cls(profiles, default_agent_id=default_agent)

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        state_dir: Path | None = None,
    ) -> AcpAgentRegistry:
        base = os.environ if environ is None else environ
        profiles: dict[str, AcpAgentProfile] = {}
        sources: dict[str, AgentSource] = {}
        env_file_ids: set[str] = set()
        default_agent_id: str | None = None

        if state_dir is not None:
            stored = AcpConfigStore(state_dir).load()
            for profile in stored.agents:
                profiles[profile.agent_id] = profile
                sources[profile.agent_id] = "ui"
            default_agent_id = stored.default_agent

        config_raw = base.get("DEEPHEART_ACP_AGENTS_CONFIG", "").strip()
        if config_raw:
            file_registry = cls.from_file(Path(config_raw))
            for profile in file_registry.list_profiles():
                profiles[profile.agent_id] = profile
                sources[profile.agent_id] = "env"
                env_file_ids.add(profile.agent_id)
            if file_registry.default_agent_id is not None:
                default_agent_id = file_registry.default_agent_id

        auth_method = base.get("DEEPHEART_ACP_AUTH_METHOD") or None
        mode = base.get("DEEPHEART_ACP_MODE") or None
        model = base.get("DEEPHEART_ACP_MODEL") or None
        for agent_id, env_var in _QUICK_ENV_DEFINITIONS:
            raw_cmd = base.get(env_var, "").strip()
            if raw_cmd and agent_id not in env_file_ids:
                profiles[agent_id] = AcpAgentProfile(
                    agent_id=agent_id,
                    name=f"ACP {agent_id}",
                    command=_split_command(raw_cmd),
                    auth_method=auth_method,
                    mode=mode,
                    model=model,
                )
                sources[agent_id] = "env"

        if default_agent_id is None and "default" in profiles:
            default_agent_id = "default"
        return cls(profiles.values(), default_agent_id=default_agent_id, sources=sources)

    @staticmethod
    def resolve_executable(profile: AcpAgentProfile, base_environ: Mapping[str, str] | None = None) -> str:
        exe = profile.command[0]
        base = os.environ if base_environ is None else base_environ
        search_path = profile.resolved_env(base).get("PATH") or base.get("PATH")
        has_separator = os.sep in exe or (bool(os.altsep) and os.altsep in exe) or Path(exe).is_absolute()
        if has_separator:
            candidate = Path(exe)
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                # A virtualenv interpreter must be launched at its own path to load its SDK.
                return str(candidate.absolute())
            located = shutil.which(exe, path=search_path) if os.name == "nt" else None
            if located:
                return os.path.abspath(located)
            raise AcpBlockedError(f"ACP agent {profile.agent_id!r} executable is unavailable: {exe}")
        located = shutil.which(exe, path=search_path)
        if not located:
            raise AcpBlockedError(f"ACP agent {profile.agent_id!r} executable not found on PATH: {exe}")
        return os.path.abspath(located)

    @classmethod
    def is_available(cls, profile: AcpAgentProfile, base_environ: Mapping[str, str] | None = None) -> bool:
        try:
            cls.resolve_executable(profile, base_environ)
            return True
        except AcpBlockedError:
            return False

    def get(self, agent_id: str | None = None) -> AcpAgentProfile:
        if agent_id is not None:
            validate_acp_agent_id(agent_id)
            if agent_id not in self._profiles:
                raise AcpBlockedError(f"Unknown ACP agent: {agent_id!r}")
            return self._profiles[agent_id]
        if self.default_agent_id is not None:
            return self._profiles[self.default_agent_id]
        if len(self._profiles) == 1:
            return next(iter(self._profiles.values()))
        if not self._profiles:
            raise AcpBlockedError(
                "No ACP agents configured; configure them in the UI or set DEEPHEART_ACP_AGENTS_CONFIG / DEEPHEART_ACP_CMD"
            )
        raise AcpBlockedError("Multiple ACP agents configured; specify an agent ID or default_agent")

    def resolve_for_role(
        self,
        role: Literal["coder", "reviewer"],
        explicit_agent_id: str | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> AcpAgentProfile:
        if explicit_agent_id is not None:
            return self.get(explicit_agent_id)
        base = os.environ if environ is None else environ
        role_override = base.get(f"DEEPHEART_ACP_{role.upper()}_AGENT", "").strip()
        if role_override:
            return self.get(role_override)
        if role in self._profiles:
            return self._profiles[role]
        return self.get(None)

    def list_profiles(self) -> tuple[AcpAgentProfile, ...]:
        return tuple(self._profiles.values())

    def public_summaries(self, base_environ: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for profile in self._profiles.values():
            try:
                profile.resolved_env(base_environ)
                available = self.is_available(profile, base_environ)
            except AcpBlockedError:
                available = False
            summaries.append(profile.public_summary(available=available))
        return summaries
