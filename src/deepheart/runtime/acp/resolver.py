"""Unified bot execution engine resolver (env > bot override > global ACP > default)."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .protocol import AcpBlockedError, validate_acp_agent_id
from .registry import AcpAgentRegistry
from .store import AcpConfigStore, AcpStoredConfig, BotBindingMode


ExecutionEngine = Literal["acp", "codex", "claude", "agy", "direct"]
BindingSource = Literal["env", "bot", "global", "default"]

_CODING_ROLES = frozenset({"coder", "reviewer"})


@dataclass(frozen=True, slots=True)
class ResolvedBotExecution:
    """Effective execution backend and source precedence for a single Bot."""

    bot_id: str
    engine: ExecutionEngine
    agent_id: str | None
    source: BindingSource
    overridden_by_env: bool
    explicit_mode: BotBindingMode
    explicit_agent_id: str | None


def parse_tool_spec(
    raw: str,
    *,
    allowed_engines: Iterable[ExecutionEngine] = ("codex", "claude", "agy", "acp"),
) -> tuple[ExecutionEngine, str | None]:
    """Parse ``engine`` or ``acp:<agent_id>`` strings cleanly."""
    cleaned = raw.strip()
    allowed = set(allowed_engines)
    if cleaned in {"codex", "claude", "agy", "direct"} and cleaned in allowed:
        return cleaned, None  # type: ignore[return-value]
    if "acp" in allowed:
        if cleaned == "acp":
            return "acp", None
        if cleaned.startswith("acp:"):
            agent_id = cleaned[4:].strip()
            validate_acp_agent_id(agent_id)
            return "acp", agent_id
    choices = ", ".join(sorted(allowed))
    raise AcpBlockedError(f"external tool must be one of: {choices}")


def _effective_acp_agent(
    bot_id: str,
    requested_agent_id: str | None,
    *,
    registry: AcpAgentRegistry,
    environ: Mapping[str, str],
) -> str | None:
    if requested_agent_id is not None:
        return requested_agent_id
    if bot_id in _CODING_ROLES:
        role_override = environ.get(f"DEEPHEART_ACP_{bot_id.upper()}_AGENT", "").strip()
        if role_override:
            return validate_acp_agent_id(role_override)
    if registry.default_agent_id is not None:
        return registry.default_agent_id
    profiles = registry.list_profiles()
    if bot_id in _CODING_ROLES and any(p.agent_id == bot_id for p in profiles):
        return bot_id
    if len(profiles) == 1:
        return profiles[0].agent_id
    return None


def resolve_bot_execution(
    bot_id: str,
    *,
    state_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    registry: AcpAgentRegistry | None = None,
    stored: AcpStoredConfig | None = None,
) -> ResolvedBotExecution:
    """Resolve effective execution backend for ``bot_id``.

    Precedence:
      1. Environment variable (``DEEPHEART_CODER_TOOL`` / ``DEEPHEART_REVIEWER_TOOL`` for
         coding roles, ``DEEPHEART_ASSISTANT_TOOL`` for assistant/custom bots, else global
         ``DEEPHEART_DEFAULT_TOOL``).
      2. UI per-Bot override stored in ``AcpConfigStore``.
      3. UI global ACP default stored in ``AcpConfigStore``.
      4. Built-in defaults (``codex`` for coder/reviewer, ``direct`` otherwise).
    """
    base = os.environ if environ is None else environ
    active_stored = stored if stored is not None else (AcpConfigStore(state_dir).load() if state_dir is not None else AcpStoredConfig())
    active_registry = registry if registry is not None else AcpAgentRegistry.from_environment(base, state_dir=state_dir)

    stored_binding = active_stored.bot_binding_for(bot_id)
    explicit_mode: BotBindingMode = stored_binding.mode if stored_binding is not None else "inherit"
    explicit_agent_id = stored_binding.agent_id if stored_binding is not None else None

    is_coding = bot_id in _CODING_ROLES
    specific_env_key = f"DEEPHEART_{bot_id.upper()}_TOOL" if is_coding else "DEEPHEART_ASSISTANT_TOOL"
    specific_raw = base.get(specific_env_key, "").strip()
    default_raw = base.get("DEEPHEART_DEFAULT_TOOL", "").strip()

    engine: ExecutionEngine
    raw_agent_id: str | None = None
    source: BindingSource
    overridden_by_env = False

    if specific_raw:
        allowed = ("codex", "claude", "agy", "acp") if is_coding else ("direct", "acp")
        engine, raw_agent_id = parse_tool_spec(specific_raw, allowed_engines=allowed)
        source = "env"
        overridden_by_env = True
    elif default_raw:
        engine, raw_agent_id = parse_tool_spec(default_raw, allowed_engines=("acp",))
        source = "env"
        overridden_by_env = True
    elif stored_binding is not None and stored_binding.mode != "inherit":
        engine = stored_binding.mode
        raw_agent_id = stored_binding.agent_id
        source = "bot"
    elif active_stored.global_binding.enabled:
        engine = "acp"
        raw_agent_id = active_stored.global_binding.agent_id
        source = "global"
    else:
        engine = "codex" if is_coding else "direct"
        source = "default"

    effective_agent: str | None = None
    if engine == "acp":
        effective_agent = _effective_acp_agent(
            bot_id,
            raw_agent_id,
            registry=active_registry,
            environ=base,
        )

    return ResolvedBotExecution(
        bot_id=bot_id,
        engine=engine,
        agent_id=effective_agent,
        source=source,
        overridden_by_env=overridden_by_env,
        explicit_mode=explicit_mode,
        explicit_agent_id=explicit_agent_id,
    )
