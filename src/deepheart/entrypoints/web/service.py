"""Control-plane application service backing the local DeepHeart Web UI."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from threading import Lock
from typing import Any

from deepheart.capabilities.documents.office_files import MAX_DELIVERABLE_BYTES
from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.bots.recipes import approve_import, export_recipe, import_recipe, inspect_import
from deepheart.bots.registry import BotCard, BotRegistry
from deepheart.bots import community
from deepheart.capabilities.coding.runner import (
    ToolBlockedError,
    role_tool_overridden_by_env,
)
from deepheart.entrypoints.channels import ApprovalRequest, LocalChannels
from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.runtime.acp import (
    AcpAgentProfile,
    AcpAgentRegistry,
    AcpAuthMethodSpec,
    AcpAuthSessionManager,
    AcpBlockedError,
    AcpConfigStore,
    BotExecutionBinding,
    GlobalAcpBinding,
    SdkAcpClient,
    discover_acp_providers,
    find_discovered_provider,
    resolve_bot_execution,
)
from deepheart.runtime.contracts import DEEPSEEK_RESEARCH_URL
from deepheart.runtime.errors import RelayError
from deepheart.runtime.redaction import redact
from deepheart.runtime.risk_policy import ApprovalNeeded
from deepheart.runtime.sandbox import LinuxSandbox
from deepheart.runtime.storage.store import Artifact
from deepheart.runtime.state import private_state_directory, relay_thread
from deepheart.runtime.workspace import repository_root
from deepheart.scheduling.scheduler import Task, TaskEvent
from deepheart.scheduling.conversations import Conversations
from deepheart.workflows.engine import RelayEngine, direct_task_mode
from deepheart.workflows.runtime_gc import collect_runtime
from deepheart.workflows.runtime_stores import RuntimeStoreExtensions, RuntimeStoreProvider, SQLiteRuntimeStores
from deepheart.workflows.worker import submit_publication_approval
from deepheart.bots.profiles import AVATAR_COLORS, AVATAR_SHAPES, UiProfile, UiProfileStore
from .schemas import (
    ApproveImportRequest,
    ApproveTaskRequest,
    BrowserContinueRequest,
    CancelTaskRequest,
    CapabilityGrantRequest,
    CapabilityStateRequest,
    ConfirmCandidateRequest,
    CreateBotRequest,
    CreateRuleRequest,
    DiscoverCapabilityRequest,
    GcRequest,
    ImportRecipeRequest,
    InspectAcpRequest,
    ProbeAcpAgentRequest,
    ProposeVersionRequest,
    PublishTaskRequest,
    QuickSetupAcpRequest,
    RejectCandidateRequest,
    ResumeTaskRequest,
    StartAcpAuthRequest,
    SteerTaskRequest,
    SubmitAcpAuthInputRequest,
    SubmitBrowserRequest,
    SubmitCodingRequest,
    SubmitReadonlyRequest,
    UiProfilePatch,
    UpdateAcpBindingsRequest,
    UpsertAcpAgentRequest,
    VersionActionRequest,
)


def _card_dict(card: BotCard, registry: BotRegistry) -> dict[str, Any]:
    return {
        "bot_id": card.bot_id,
        "name": card.name,
        "duty": card.duty,
        "system_prompt": card.system_prompt,
        "tools": list(card.tools),
        "effective_tools": list(registry.effective_tools(card.bot_id)),
        "permissions": sorted(card.permissions),
        "lifecycle": card.lifecycle,
        "status": card.status,
        "version": card.version,
        "model_tier": card.model_tier,
        "routing_tier": card.routing_tier,
    }


def _task_dict(task: Task) -> dict[str, Any]:
    data = asdict(task)
    return data


def _event_dict(event: TaskEvent) -> dict[str, Any]:
    return asdict(event)


def _involves_bot(bot_id: str, task: Task, relay_report: dict[str, Any] | None) -> bool:
    if relay_report is not None:
        if relay_report.get("next_role") == bot_id:
            return True
        if any(hop.get("role") == bot_id for hop in relay_report.get("trace", [])):
            return True
    payload = task.payload if isinstance(task.payload, dict) else {}
    kind = payload.get("kind")
    if kind == "coding":
        return bot_id in {"coder", "reviewer"}
    if kind in {"assistance", "browser", "connection"}:
        return bot_id in (payload.get("bot_id", "analyst"), payload.get("routed_from"))
    return False


def _prefer_terminal_auth() -> bool:
    if sys.platform != "linux":
        return False
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def _clean_env_without_missing_refs(profile: AcpAgentProfile) -> tuple[tuple[str, str], ...]:
    kept: list[tuple[str, str]] = []
    for key, raw_value in profile.env:
        test_profile = replace(profile, env=((key, raw_value),))
        try:
            test_profile.resolved_env()
        except AcpBlockedError:
            continue
        kept.append((key, raw_value))
    return tuple(kept)


class WebControlService:
    """Thin facade orchestrating existing DeepHeart control-plane services for HTTP/SSE."""

    def __init__(self, state_dir: Path, *, stores: RuntimeStoreProvider | None = None) -> None:
        self.state_dir = state_dir.resolve()
        private_state_directory(self.state_dir)
        self._stores = stores if stores is not None else SQLiteRuntimeStores(self.state_dir)
        self._extensions = RuntimeStoreExtensions(self.state_dir, self._stores)
        self._channels = LocalChannels(self.state_dir, stores=self._stores)
        self._engine = RelayEngine(self.state_dir, stores=self._stores)
        self._profiles = UiProfileStore(self.state_dir)
        self._acp_auth = AcpAuthSessionManager(self.state_dir)
        self._preflight_lock = Lock()
        self._preflight_until = 0.0
        self._preflight_result = {}

    def close(self) -> None:
        self._acp_auth.close()

    def _queue(self):
        return self._channels.queue

    def _registry(self) -> BotRegistry:
        return self._engine._registry

    def _capability_targets(self, web_binding: str) -> list[dict[str, str]]:
        bots = {card.bot_id for card in self._registry().list_all()
                if card.status == "active" and card.is_readonly_role}
        targets = [(bot, "local", "local") for bot in bots]
        targets.extend((bot, web_binding, "web") for bot in bots)
        for endpoint in Conversations(self.state_dir).bindings():
            if endpoint["channel"] in {"qq", "weixin"}:
                targets.extend((bot, endpoint["id"], endpoint["channel"])
                               for bot in bots.intersection(json.loads(endpoint["bots"])))
        return [{"bot_id": bot, "binding": binding, "channel": channel}
                for bot, binding, channel in sorted(targets)]

    def capability_inventory(self, web_binding: str) -> dict:
        data = CapabilityRegistry(self.state_dir).inventory()
        entries = [
            {**entry, "grants": [grant for grant in entry["grants"]
                                 if not grant["binding"].startswith("web:") or grant["binding"] == web_binding]}
            for entry in data["entries"]
        ]
        return {**data, "entries": entries, "targets": self._capability_targets(web_binding)}

    def discover_capabilities(self, web_binding: str, req: DiscoverCapabilityRequest) -> dict:
        CapabilityRegistry(self.state_dir).discover(req.service, req.requires)
        return self.capability_inventory(web_binding)

    def set_capability_state(self, web_binding: str, entry_id: str, req: CapabilityStateRequest) -> dict:
        CapabilityRegistry(self.state_dir).set_state(entry_id, req.version, req.status, generation=req.generation)
        return self.capability_inventory(web_binding)

    def set_capability_grant(self, web_binding: str, entry_id: str, req: CapabilityGrantRequest) -> dict:
        if req.binding.startswith("web:") and req.binding != web_binding:
            raise PermissionError("只能管理当前网页用户的授权。")
        if req.enabled and not any(
            target["bot_id"] == req.bot_id and target["binding"] == req.binding
            for target in self._capability_targets(web_binding)
        ):
            raise PermissionError("当前 Bot 与此渠道没有有效绑定，或 Bot 已停用。")
        CapabilityRegistry(self.state_dir).set_grant(entry_id, req.version, req.bot_id, req.binding, req.enabled,
                                                    generation=req.generation)
        return self.capability_inventory(web_binding)

    def _relay_reports(self, tasks):
        candidates = {task.task_id: (relay_thread(task.task_id), task.task_id) for task in tasks}
        reports = self._engine.statuses([thread for options in candidates.values() for thread in options])
        return {key: reports.get(scoped) or reports.get(raw) for key, (scoped, raw) in candidates.items()}

    def _bot_summary(self, card: BotCard, registry: BotRegistry, profile: UiProfile, task_counts: Counter[str]) -> dict[str, Any]:
        usage = registry.usage(card.bot_id)
        try:
            quarantined = inspect_import(registry, card.bot_id)
        except KeyError:
            quarantined = None
        return {
            **_card_dict(card, registry),
            "direct_task_mode": direct_task_mode(card),
            "usage": asdict(usage),
            "ui_profile": asdict(profile),
            "active_tasks_count": task_counts.get(card.bot_id, 0),
            "quarantined_import": quarantined,
        }

    def _acp_agent_view(self, registry: AcpAgentRegistry, profile: AcpAgentProfile) -> dict[str, Any]:
        has_broken_env = False
        try:
            profile.resolved_env()
            available = registry.is_available(profile)
        except AcpBlockedError as exc:
            available = False
            has_broken_env = "requires environment variable" in str(exc)
        source = registry.source_for(profile.agent_id)
        summary = profile.public_summary(available=available)
        authorized = bool(profile.authorization is not None and profile.authorization.status == "authorized")
        summary.update(
            {
                "source": source,
                "editable": source == "ui",
                "command_argv": [redact(part) for part in profile.command],
                "env_keys": [key for key, _ in profile.env],
                "passthrough_env": list(profile.passthrough_env),
                "authorized": authorized,
                "has_broken_env": has_broken_env,
            }
        )
        return summary

    def acp_status(self) -> dict[str, Any]:
        coder_tool: str | None = None
        coder_agent: str | None = None
        coder_overridden = role_tool_overridden_by_env("coder")
        reviewer_tool: str | None = None
        reviewer_agent: str | None = None
        reviewer_overridden = role_tool_overridden_by_env("reviewer")
        default_agent: str | None = None
        agents: list[dict[str, Any]] = []
        global_info: dict[str, Any] = {
            "enabled": False,
            "agent_id": None,
            "effective_agent_id": None,
            "overridden_by_env": bool(os.getenv("DEEPHEART_DEFAULT_TOOL", "").strip()),
        }
        bot_bindings: dict[str, dict[str, Any]] = {}
        error: str | None = None
        try:
            stored = AcpConfigStore(self.state_dir).load()
            registry = AcpAgentRegistry.from_environment(state_dir=self.state_dir)
            profiles = registry.list_profiles()
            default_agent = registry.default_agent_id
            agents = [self._acp_agent_view(registry, profile) for profile in profiles]

            coder_res = resolve_bot_execution("coder", state_dir=self.state_dir, registry=registry, stored=stored)
            reviewer_res = resolve_bot_execution("reviewer", state_dir=self.state_dir, registry=registry, stored=stored)
            coder_tool = coder_res.engine
            coder_agent = coder_res.agent_id
            coder_overridden = coder_res.overridden_by_env
            reviewer_tool = reviewer_res.engine
            reviewer_agent = reviewer_res.agent_id
            reviewer_overridden = reviewer_res.overridden_by_env

            global_effective: str | None = None
            if stored.global_binding.enabled:
                global_effective = (
                    stored.global_binding.agent_id
                    or registry.default_agent_id
                    or (profiles[0].agent_id if len(profiles) == 1 else None)
                )
            global_info = {
                "enabled": stored.global_binding.enabled,
                "agent_id": stored.global_binding.agent_id,
                "effective_agent_id": global_effective,
                "overridden_by_env": bool(os.getenv("DEEPHEART_DEFAULT_TOOL", "").strip()),
            }

            ordered_ids: list[str] = ["analyst", "coder", "reviewer"]
            for card in self._registry().list_all():
                if card.bot_id not in ordered_ids:
                    ordered_ids.append(card.bot_id)
            for bot_id, _ in stored.bot_bindings:
                if bot_id not in ordered_ids:
                    ordered_ids.append(bot_id)

            for bot_id in ordered_ids:
                resolved = resolve_bot_execution(bot_id, state_dir=self.state_dir, registry=registry, stored=stored)
                bot_bindings[bot_id] = {
                    "mode": resolved.explicit_mode,
                    "agent_id": resolved.explicit_agent_id,
                    "effective_engine": resolved.engine,
                    "effective_agent_id": resolved.agent_id,
                    "source": resolved.source,
                    "overridden_by_env": resolved.overridden_by_env,
                }
        except (AcpBlockedError, ToolBlockedError) as exc:
            error = str(exc)
        return {
            "configured": bool(agents),
            "default_agent": default_agent,
            "coder_tool": coder_tool,
            "coder_acp_agent": coder_agent,
            "coder_overridden_by_env": coder_overridden,
            "reviewer_tool": reviewer_tool,
            "reviewer_acp_agent": reviewer_agent,
            "reviewer_overridden_by_env": reviewer_overridden,
            "global_binding": global_info,
            "bot_bindings": bot_bindings,
            "agents": agents,
            "error": error,
        }

    def upsert_acp_agent(self, req: UpsertAcpAgentRequest) -> dict[str, Any]:
        env_only_ids = {p.agent_id for p in AcpAgentRegistry.from_environment().list_profiles()}
        if req.agent_id in env_only_ids:
            raise ValueError("Agent is managed by environment config and cannot be overwritten from UI")
        stored_existing = AcpConfigStore(self.state_dir).load().agent_map().get(req.agent_id)
        kept_auth = (
            stored_existing.authorization
            if stored_existing is not None and list(stored_existing.command) == list(req.command)
            else None
        )
        profile = AcpAgentProfile(
            agent_id=req.agent_id,
            name=req.name,
            command=tuple(req.command),
            env=req.env,
            passthrough_env=tuple(req.passthrough_env),
            auth_method=req.auth_method,
            mode=req.mode,
            model=req.model,
            permission_policy=req.permission_policy,
            timeout_seconds=req.timeout_seconds,
            authorization=kept_auth,
        )
        AcpConfigStore(self.state_dir).upsert_agent(
            profile,
            preserve_env_keys=req.preserve_env_keys,
            set_default=req.set_default,
        )
        return self.acp_status()

    def delete_acp_agent(self, agent_id: str) -> dict[str, Any]:
        AcpConfigStore(self.state_dir).delete_agent(agent_id)
        return self.acp_status()

    def update_acp_bindings(self, req: UpdateAcpBindingsRequest) -> dict[str, Any]:
        registry = AcpAgentRegistry.from_environment(state_dir=self.state_dir)
        known_ids = {p.agent_id for p in registry.list_profiles()}
        global_patch = (
            GlobalAcpBinding(enabled=req.global_binding.enabled, agent_id=req.global_binding.agent_id)
            if req.global_binding is not None
            else None
        )
        bot_patches: dict[str, BotExecutionBinding | None] = {
            bot_id: BotExecutionBinding(mode=patch.mode, agent_id=patch.agent_id)
            for bot_id, patch in (req.bot_bindings or {}).items()
        }
        if req.coder is not None:
            bot_patches["coder"] = BotExecutionBinding(mode=req.coder.tool, agent_id=req.coder.agent_id)
        if req.reviewer is not None:
            bot_patches["reviewer"] = BotExecutionBinding(mode=req.reviewer.tool, agent_id=req.reviewer.agent_id)
        AcpConfigStore(self.state_dir).set_bindings(
            global_binding=global_patch,
            bot_bindings=bot_patches or None,
            default_agent=req.default_agent,
            update_default=req.update_default,
            known_agent_ids=known_ids,
        )
        return self.acp_status()

    def discover_acp_providers(self) -> dict[str, Any]:
        return {"providers": [provider.to_dict() for provider in discover_acp_providers()]}

    def probe_acp_agent(
        self,
        agent_id: str,
        *,
        handshake: bool = False,
        timeout_seconds: float = 8.0,
    ) -> dict[str, Any]:
        registry = AcpAgentRegistry.from_environment(state_dir=self.state_dir)
        profile = registry.get(agent_id)
        client = SdkAcpClient(profile)
        fallback_exe = Path(profile.command[0]).name

        def _redact_error(exc: BaseException) -> str:
            detail = str(exc)
            for secret in profile.secret_values():
                detail = detail.replace(secret, "[REDACTED]")
            return redact(detail)

        try:
            profile.resolved_env()
        except AcpBlockedError as exc:
            msg = _redact_error(exc)
            match = re.search(r"requires environment variable ([A-Za-z_][A-Za-z0-9_]*)", str(exc))
            return {
                "agent_id": profile.agent_id,
                "ok": False,
                "executable": fallback_exe,
                "handshake_checked": False,
                "agent_name": None,
                "agent_version": None,
                "detail": msg,
                "reason_code": "missing_env",
                "missing_env_var": match.group(1) if match else None,
                "authenticated": False,
                "auth_required": False,
                "auth_methods": [],
            }

        try:
            resolved = AcpAgentRegistry.resolve_executable(profile)
            exe_name = Path(resolved).name
        except AcpBlockedError as exc:
            return {
                "agent_id": profile.agent_id,
                "ok": False,
                "executable": fallback_exe,
                "handshake_checked": False,
                "agent_name": None,
                "agent_version": None,
                "detail": _redact_error(exc),
                "reason_code": "missing_executable",
                "missing_env_var": None,
                "authenticated": False,
                "auth_required": False,
                "auth_methods": [],
            }

        if not handshake:
            return {
                "agent_id": profile.agent_id,
                "ok": True,
                "executable": exe_name,
                "handshake_checked": False,
                "agent_name": None,
                "agent_version": None,
                "detail": None,
                "reason_code": "ok",
                "missing_env_var": None,
                "authenticated": False,
                "auth_required": False,
                "auth_methods": [],
            }

        try:
            readiness = client.probe_readiness(
                timeout_seconds=timeout_seconds,
                check_session=True,
                prefer_terminal_auth=_prefer_terminal_auth(),
            )
            serialized_methods = [m.to_dict() for m in readiness["auth_methods"]]
            if readiness["auth_required"]:
                return {
                    "agent_id": profile.agent_id,
                    "ok": False,
                    "executable": exe_name,
                    "handshake_checked": True,
                    "agent_name": readiness["agent_name"],
                    "agent_version": readiness["agent_version"],
                    "detail": readiness["auth_error"] or "Authentication required",
                    "reason_code": "auth_required",
                    "missing_env_var": None,
                    "authenticated": False,
                    "auth_required": True,
                    "auth_methods": serialized_methods,
                }
            return {
                "agent_id": profile.agent_id,
                "ok": True,
                "executable": exe_name,
                "handshake_checked": True,
                "agent_name": readiness["agent_name"],
                "agent_version": readiness["agent_version"],
                "detail": None,
                "reason_code": "ok",
                "missing_env_var": None,
                "authenticated": bool(readiness["authenticated"]),
                "auth_required": False,
                "auth_methods": serialized_methods,
            }
        except AcpBlockedError as exc:
            return {
                "agent_id": profile.agent_id,
                "ok": False,
                "executable": exe_name,
                "handshake_checked": True,
                "agent_name": None,
                "agent_version": None,
                "detail": _redact_error(exc),
                "reason_code": "handshake_failed",
                "missing_env_var": None,
                "authenticated": False,
                "auth_required": False,
                "auth_methods": [],
            }

    def _resolve_clean_profile_for_auth(
        self,
        *,
        agent_id: str,
        name: str | None = None,
        command: list[str] | None = None,
        permission_policy: str | None = None,
        mode: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        allow_env_managed: bool = False,
    ) -> AcpAgentProfile:
        env_only_ids = {p.agent_id for p in AcpAgentRegistry.from_environment().list_profiles()}
        if not allow_env_managed and agent_id in env_only_ids:
            raise ValueError("Agent is managed by environment config and cannot be authorized from UI")

        registry = AcpAgentRegistry.from_environment(state_dir=self.state_dir)
        stored_existing = AcpConfigStore(self.state_dir).load().agent_map().get(agent_id)
        existing = stored_existing or (registry.get(agent_id) if agent_id in {p.agent_id for p in registry.list_profiles()} else None)
        discovered = find_discovered_provider(agent_id)

        cleaned_cmd = tuple(part.strip() for part in (command or ()) if isinstance(part, str) and part.strip())
        if cleaned_cmd:
            final_cmd = cleaned_cmd
        elif existing is not None:
            if AcpAgentRegistry.is_available(existing):
                final_cmd = existing.command
            elif discovered is not None and discovered.detected:
                final_cmd = discovered.recommended_command
            else:
                final_cmd = existing.command
        elif discovered is not None:
            final_cmd = discovered.recommended_command
        else:
            raise ValueError(f"Cannot resolve ACP command for agent {agent_id!r}")

        clean_env = _clean_env_without_missing_refs(existing) if existing is not None else ()
        resolved_name = (
            name.strip()
            if isinstance(name, str) and name.strip()
            else (existing.name if existing is not None else (discovered.name if discovered is not None else agent_id))
        )
        resolved_policy = permission_policy or (
            existing.permission_policy
            if existing is not None
            else (discovered.recommended_policy if discovered is not None else "allow_all")
        )
        return AcpAgentProfile(
            agent_id=agent_id,
            name=resolved_name,
            command=final_cmd,
            env=clean_env,
            passthrough_env=existing.passthrough_env if existing is not None else (),
            auth_method=existing.auth_method if existing is not None else None,
            mode=mode if mode is not None else (existing.mode if existing is not None else None),
            model=model if model is not None else (existing.model if existing is not None else None),
            permission_policy=resolved_policy,  # type: ignore[arg-type]
            timeout_seconds=timeout_seconds if timeout_seconds is not None else (existing.timeout_seconds if existing is not None else 600.0),
            authorization=existing.authorization if existing is not None else None,
        )

    def inspect_acp(self, req: InspectAcpRequest) -> dict[str, Any]:
        target_id = (req.agent_id or "").strip() or "custom"
        profile = self._resolve_clean_profile_for_auth(
            agent_id=target_id,
            command=req.command,
            allow_env_managed=True,
        )
        try:
            resolved_exe = AcpAgentRegistry.resolve_executable(profile)
            resolved_cmd = [resolved_exe, *profile.command[1:]]
        except AcpBlockedError as exc:
            return {
                "agent_id": profile.agent_id,
                "resolved_command": list(profile.command),
                "executable_ok": False,
                "handshake_ok": False,
                "authenticated": False,
                "auth_required": False,
                "agent_name": None,
                "agent_version": None,
                "load_session": False,
                "supports_logout": False,
                "auth_methods": [],
                "recommended_method_id": None,
                "detail": redact(str(exc)),
            }

        try:
            readiness = SdkAcpClient(profile).probe_readiness(
                timeout_seconds=req.timeout_seconds,
                check_session=True,
                prefer_terminal_auth=_prefer_terminal_auth(),
            )
        except AcpBlockedError as exc:
            return {
                "agent_id": profile.agent_id,
                "resolved_command": resolved_cmd,
                "executable_ok": True,
                "handshake_ok": False,
                "authenticated": False,
                "auth_required": False,
                "agent_name": None,
                "agent_version": None,
                "load_session": False,
                "supports_logout": False,
                "auth_methods": [],
                "recommended_method_id": None,
                "detail": redact(str(exc)),
            }

        specs: tuple[AcpAuthMethodSpec, ...] = readiness["auth_methods"]
        recommended_id = (
            next((m.id for m in specs if m.recommended and not m.is_api_key), None)
            or next((m.id for m in specs if not m.is_api_key), None)
        )
        return {
            "agent_id": profile.agent_id,
            "resolved_command": resolved_cmd,
            "executable_ok": True,
            "handshake_ok": True,
            "authenticated": bool(readiness["authenticated"]),
            "auth_required": bool(readiness["auth_required"]),
            "agent_name": readiness["agent_name"],
            "agent_version": readiness["agent_version"],
            "load_session": bool(readiness["load_session"]),
            "supports_logout": bool(readiness["supports_logout"]),
            "auth_methods": [m.to_dict() for m in specs],
            "recommended_method_id": recommended_id,
            "detail": readiness["auth_error"],
        }

    def start_acp_auth(self, req: StartAcpAuthRequest) -> dict[str, Any]:
        profile = self._resolve_clean_profile_for_auth(
            agent_id=req.agent_id,
            name=req.name,
            command=req.command,
            permission_policy=req.permission_policy,
            mode=req.mode,
            model=req.model,
            timeout_seconds=req.timeout_seconds,
            allow_env_managed=False,
        )
        chosen_method: AcpAuthMethodSpec | None = None
        if req.method_id and req.method_id.strip() and req.method_id.strip() != "local-session":
            target_method = req.method_id.strip()
            readiness = SdkAcpClient(profile).probe_readiness(
                timeout_seconds=12.0,
                check_session=False,
                prefer_terminal_auth=_prefer_terminal_auth(),
            )
            chosen_method = next((m for m in readiness["auth_methods"] if m.id == target_method), None)
            if chosen_method is None:
                raise ValueError(
                    f"ACP agent {profile.agent_id!r} does not advertise auth method {target_method!r}"
                )
        snapshot = self._acp_auth.start_session(
            profile=profile,
            method=chosen_method,
            bind_scope=req.bind_scope,
            bot_ids=req.bot_ids,
            reset_other_overrides=req.reset_other_overrides,
            force_reauth=req.force_reauth,
        )
        if snapshot["state"] == "completed":
            snapshot["status"] = self.acp_status()
        return snapshot

    def get_acp_auth_session(self, session_id: str) -> dict[str, Any]:
        snapshot = self._acp_auth.get_session(session_id)
        if snapshot["state"] == "completed":
            snapshot["status"] = self.acp_status()
        return snapshot

    def submit_acp_auth_input(self, session_id: str, req: SubmitAcpAuthInputRequest) -> dict[str, Any]:
        return self._acp_auth.submit_input(session_id, req.value)

    def cancel_acp_auth_session(self, session_id: str) -> dict[str, Any]:
        return self._acp_auth.cancel_session(session_id)

    def revoke_acp_agent(self, agent_id: str) -> dict[str, Any]:
        env_only_ids = {p.agent_id for p in AcpAgentRegistry.from_environment().list_profiles()}
        if agent_id in env_only_ids:
            raise ValueError("Agent is managed by environment config and cannot be revoked from UI")
        store = AcpConfigStore(self.state_dir)
        profile = store.load().agent_map().get(agent_id)
        if profile is None:
            raise KeyError(f"ACP agent not found in UI config: {agent_id}")
        try:
            SdkAcpClient(profile).logout_agent(timeout_seconds=8.0)
        except AcpBlockedError:
            pass
        store.upsert_agent(replace(profile, auth_method=None, authorization=None))
        return self.acp_status()

    def quick_setup_acp(self, req: QuickSetupAcpRequest) -> dict[str, Any]:
        agent_req = (
            req.agent.model_copy(update={"set_default": True})
            if req.bind_scope == "all"
            else req.agent
        )
        if req.bind_scope == "selected" and not [b for b in req.bot_ids if b.strip()]:
            raise ValueError("选择“仅绑定选中的 Bot”时至少勾选一个 Bot")

        self.upsert_acp_agent(agent_req)
        store = AcpConfigStore(self.state_dir)
        registry = AcpAgentRegistry.from_environment(state_dir=self.state_dir)
        known_ids = {p.agent_id for p in registry.list_profiles()}

        if req.bind_scope == "all":
            reset_patches: dict[str, BotExecutionBinding | None] | None = None
            if req.reset_other_overrides:
                current = store.load()
                reset_patches = {
                    bot_id: BotExecutionBinding(mode="inherit")
                    for bot_id, _ in current.bot_bindings
                }
            store.set_bindings(
                global_binding=GlobalAcpBinding(enabled=True, agent_id=agent_req.agent_id),
                bot_bindings=reset_patches,
                default_agent=agent_req.agent_id,
                update_default=True,
                known_agent_ids=known_ids,
            )
        elif req.bind_scope == "selected":
            bot_patches: dict[str, BotExecutionBinding | None] = {
                bot_id.strip(): BotExecutionBinding(mode="acp", agent_id=agent_req.agent_id)
                for bot_id in req.bot_ids
                if bot_id.strip()
            }
            store.set_bindings(
                bot_bindings=bot_patches,
                known_agent_ids=known_ids,
            )

        probe = self.probe_acp_agent(agent_req.agent_id, handshake=req.verify_handshake)
        return {"status": self.acp_status(), "probe": probe}

    def _sandbox_health(self):
        with self._preflight_lock:
            if time.monotonic() >= self._preflight_until:
                bwrap = Path(os.getenv("DEEPHEART_BWRAP_BIN", "/usr/bin/bwrap"))
                try:
                    LinuxSandbox(bwrap=bwrap).preflight()
                    detail = None
                except (ToolBlockedError, OSError, ValueError) as exc:
                    detail = str(exc)
                self._preflight_result = {"ok": detail is None, "bubblewrap": str(bwrap),
                                          "cgroup": "v2" if detail is None else None, "detail": detail}
                self._preflight_until = time.monotonic() + 30
            return self._preflight_result

    def health(self, web_owner: str = "") -> dict[str, Any]:

        router = self._extensions.model_router()
        models = [
            {
                "id": spec.id,
                "name": spec.name,
                "provider": spec.provider,
                "protocol": spec.protocol,
                "tier": spec.tier,
                "capabilities": sorted(spec.capabilities),
                "context_tokens": spec.context_tokens,
                "max_output_tokens": spec.max_output_tokens,
            }
            for spec in (router.models if router is not None else ())
        ]

        queue = self._queue().queue_summary(web_owner)
        spaces = self._stores.memory().list_spaces() if self._stores.has_memory() else []
        return {
            "status": "degraded" if any((p["queued"] or p["expired_leases"]) and not p["online"]
                                       for p in queue["workers"].values()) else "ok",
            "state_dir": str(self.state_dir),
            "platform": sys.platform,
            "preflight": self._sandbox_health(),
            "models_configured": router is not None,
            "models": models,
            "queue_summary": queue,
            "known_spaces": spaces,
            "avatar_options": {"shapes": list(AVATAR_SHAPES), "colors": list(AVATAR_COLORS)},
            "acp": self.acp_status(),
        }

    def list_bots(self) -> list[dict[str, Any]]:
        registry = self._registry()
        cards = registry.list_all()
        profiles = self._profiles.resolve_map(cards)
        active_counts: Counter[str] = Counter()
        tasks = self._queue().active_tasks()
        reports = self._relay_reports(tasks)
        for task in tasks:
            report = reports[task.task_id]
            if report and isinstance(report.get("next_role"), str):
                active_counts[report["next_role"]] += 1
            elif isinstance(task.payload, dict):
                kind = task.payload.get("kind")
                if kind == "coding":
                    active_counts["coder"] += 1
                elif kind in {"assistance", "browser", "connection"}:
                    active_counts[task.payload.get("bot_id", "analyst")] += 1
        return [
            self._bot_summary(card, registry, profiles[card.bot_id], active_counts)
            for card in cards
        ]

    def get_bot(self, bot_id: str) -> dict[str, Any]:
        registry = self._registry()
        card = registry.get(bot_id)
        profile = self._profiles.resolve_map(registry.list_all())[bot_id]
        active_counts: Counter[str] = Counter()
        tasks = self._queue().active_tasks()
        reports = self._relay_reports(tasks)
        for task in tasks:
            if _involves_bot(bot_id, task, reports[task.task_id]):
                active_counts[bot_id] += 1
        summary = self._bot_summary(card, registry, profile, active_counts)
        versions = [
            {
                "version": ver.card.version,
                "name": ver.card.name,
                "duty": ver.card.duty,
                "system_prompt": ver.card.system_prompt,
                "model_tier": ver.card.model_tier,
                "routing_tier": ver.card.routing_tier,
                "based_on": ver.based_on,
                "evidence": ver.evidence,
            }
            for ver in registry.list_versions(bot_id)
        ]
        perf = (
            [asdict(item) for item in self._extensions.performance().recent_for_role(bot_id)]
            if (self.state_dir / "reflection.sqlite").is_file()
            else []
        )
        trials = (
            self._extensions.optimization().trials_for_role(bot_id)
            if self._extensions.has_optimization()
            else []
        )
        skills = (
            self._extensions.skills().list_bindings(bot_id=bot_id)
            if self._extensions.has_skills()
            else []
        )
        return {
            **summary,
            "community_source": community.source_for(registry, bot_id),
            "versions": versions,
            "performance": perf,
            "optimization_trials": trials,
            "skills": skills,
        }

    def create_bot(self, req: CreateBotRequest) -> dict[str, Any]:
        registry = self._registry()
        card = BotCard(
            bot_id=req.bot_id,
            name=req.name,
            duty=req.duty,
            system_prompt=req.system_prompt,
            tools=tuple(req.tools),
            permissions=frozenset(req.permissions),
            model_tier=req.model_tier,
        )
        if req.primary and direct_task_mode(card) != "readonly":
            raise ValueError("默认入口需要能够接收只读对话的 Bot。")
        registered = registry.register(card)
        if req.shape is not None or req.color is not None or req.primary:
            self._profiles.update(
                registered.bot_id,
                shape=req.shape,
                color=req.color,
                primary=True if req.primary else None,
            )
        return self.get_bot(registered.bot_id)

    def update_bot_profile(self, bot_id: str, patch: UiProfilePatch) -> dict[str, Any]:
        registry = self._registry()
        card = registry.get(bot_id)
        if patch.primary and direct_task_mode(card) != "readonly":
            raise ValueError("默认入口需要已启用且能够接收只读对话的 Bot。")
        self._profiles.update(bot_id, shape=patch.shape, color=patch.color, primary=patch.primary)
        profile = self._profiles.resolve_map(registry.list_all())[bot_id]
        return {"bot_id": bot_id, "ui_profile": asdict(profile)}

    def propose_bot_version(self, bot_id: str, req: ProposeVersionRequest) -> dict[str, Any]:
        registry = self._registry()
        current = registry.get(bot_id)
        model_tier = req.model_tier if "model_tier" in req.model_fields_set else current.model_tier
        candidate = replace(
            current,
            name=req.name if req.name is not None else current.name,
            duty=req.duty if req.duty is not None else current.duty,
            system_prompt=req.system_prompt,
            model_tier=model_tier,
        )
        staged = registry.propose_version(candidate, expected_version=req.expected_version)
        if req.promote_immediately:
            evidence = req.evidence.strip() or "ui:operator-edit"
            registry.promote_version(
                bot_id,
                staged.card.version,
                expected_version=req.expected_version,
                evidence=evidence,
            )
        return self.get_bot(bot_id)

    def promote_bot_version(self, bot_id: str, version: int, req: VersionActionRequest) -> dict[str, Any]:
        self._registry().promote_version(bot_id, version, expected_version=req.expected_version, evidence=req.evidence)
        return self.get_bot(bot_id)

    def rollback_bot_version(self, bot_id: str, version: int, req: VersionActionRequest) -> dict[str, Any]:
        self._registry().rollback_version(bot_id, version, expected_version=req.expected_version, evidence=req.evidence)
        return self.get_bot(bot_id)

    def archive_bot(self, bot_id: str) -> dict[str, Any]:
        self._registry().set_archived(bot_id, True)
        return self.get_bot(bot_id)

    def revive_bot(self, bot_id: str) -> dict[str, Any]:
        registry = self._registry()
        try:
            imported = inspect_import(registry, bot_id)
        except KeyError:
            imported = None
        if imported is not None and imported["reviewer"] is None:
            raise PermissionError("Review the imported recipe before activating the bot")
        registry.set_archived(bot_id, False)
        return self.get_bot(bot_id)

    def export_bot_recipe(self, bot_id: str) -> dict[str, Any]:
        card = self._registry().get(bot_id)
        return export_recipe(card, skill_root=self.state_dir, approved_skills={})

    def community_package(self, web_binding, req):
        public_skills = []
        if req.skills:
            bindings = self._extensions.skills().list_bindings(bot_id=req.bot_id)
            public_skills = [{"name": b["name"], "text": b["body"], "sha256": b["sha256"]} for b in bindings
                             if b["task_id"] == "" and b["sha256"] in req.skills]
            if {b["sha256"] for b in public_skills} != set(req.skills):
                raise ValueError("所选助手技能已变化，请重新预览。")
        dependencies = []
        if req.dependencies:
            for entry in self.capability_inventory(web_binding)["entries"]:
                if (entry["status"] == "registered" and req.dependencies.get(entry["id"]) == entry["version"]
                        and any(grant["bot_id"] == req.bot_id for grant in entry["grants"])):
                    dependencies.append({k: entry[k] for k in ("id", "version", "kind", "name")})
            if len(dependencies) != len(req.dependencies):
                raise ValueError("助手依赖已发生变化，请重新打开打包预览。")
        return community.make_package(self._registry(), self.state_dir, req, public_skills, dependencies)

    def install_community_bot(self, req):
        return community.install(self._registry(), req.ticket, req.sha256)

    def flush_community_receipts(self):
        return community.flush_receipts(self._registry())

    def import_bot_recipe(self, req: ImportRecipeRequest) -> dict[str, Any]:
        card = import_recipe(self._registry(), req.recipe, bot_id=req.bot_id)
        return self.get_bot(card.bot_id)

    def approve_bot_import(self, bot_id: str, req: ApproveImportRequest) -> dict[str, Any]:
        approve_import(
            self._registry(),
            bot_id,
            digest=req.sha256,
            reviewer=req.reviewer,
            approval_reference=req.evidence,
        )
        return self.get_bot(bot_id)

    @staticmethod
    def _task_summary(task, control, report):
        approval = ApprovalRequest.from_task(task)
        return {
            **_task_dict(task),
            "control": asdict(control),
            "pending_approval": asdict(approval) if approval is not None else None,
            "relay": report,
        }

    def _enrich_task(self, task: Task, *, include_details: bool = False) -> dict[str, Any]:
        queue = self._queue()
        task, control = queue.inspect_control(task.task_id)
        payload = self._task_summary(task, control, self._relay_reports([task])[task.task_id])
        if include_details:
            artifacts: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            if self._stores.has_artifacts():
                artifact_store = self._stores.artifacts()
                scopes = [relay_thread(task.task_id), task.task_id]
                if isinstance(task.payload, dict) and isinstance(task.payload.get("browser_task_id"), str):
                    scopes.append(task.payload["browser_task_id"])
                for scope in dict.fromkeys(scopes):
                    for item in artifact_store.list_task_artifacts(scope):
                        if item["artifact_id"] not in seen_ids:
                            seen_ids.add(str(item["artifact_id"]))
                            artifacts.append({**item, "scope": scope})
            delivery = queue.delivery(task.task_id)
            events = [_event_dict(ev) for ev in self._channels.events(0, task_id=task.task_id, limit=200)]
            payload.update(
                artifacts=artifacts,
                reserved_publication=delivery,
                events=events,
            )
        return payload

    def list_tasks(
        self,
        *,
        status: str | None = None,
        pool: str | None = None,
        bot_id: str | None = None,
        web_owner: str | None = None,
        limit: int = 50,
        before: str | None = None,
        dialog_id: str | None = None,
        ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        while True:
            rows = self._queue().web_page(web_owner or "", before=before, limit=limit, status=status, pool=pool,
                                          dialog_id=dialog_id, ids=ids)
            reports = self._relay_reports([task for task, _ in rows])
            for task, control in rows:
                report = reports[task.task_id]
                if bot_id is None or _involves_bot(bot_id, task, report):
                    results.append(self._task_summary(task, control, report))
                    if len(results) == limit:
                        return results
            if len(rows) < limit:
                return results
            before = rows[-1][0].task_id

    def check_web_owner(self, task_id, owner, form=None):
        if self._queue().visible_on_web(task_id, owner or ""):
            return
        if form and len(form) == 43:
            from deepheart.scheduling.conversations import Conversations
            if Conversations(self.state_dir).can_open_form(task_id, form, self._queue().get(task_id).pause_version):
                return
        raise KeyError("找不到该任务")

    def notification_access(self, task_id, owner, method):
        from deepheart.scheduling.notification_access import NotificationAccess
        from deepheart.workflows.notifications import delivery_report
        task = self._queue().get(task_id)
        if (not owner or task.payload.get("web_dialog", {}).get("owner") != owner
                or task.status != "completed" or (task.result or {}).get("tool") != "notifications.status"
                or (task.payload.get("tool_call") or {}).get("tool") != "notifications.status"):
            raise PermissionError("请在自己的网页通知查询结果中操作。")
        bot = task.payload["bot_id"]
        self._engine.require_readonly_bot(bot)
        card = self._registry().get(bot)
        binding = "web:" + owner
        if method == "POST":
            return NotificationAccess(self.state_dir).issue(binding, bot)
        if method == "DELETE":
            NotificationAccess(self.state_dir).revoke(binding, bot)
        return delivery_report(self.state_dir, bot, binding, card=card)

    def get_task(self, task_id: str) -> dict[str, Any]:
        task = self._queue().get(task_id)
        return self._enrich_task(task, include_details=True)

    def dispatch_task(self, req: SubmitReadonlyRequest, *, web_dialog=None) -> dict[str, Any]:
        return self.submit_readonly(req, choose_tool=True, web_dialog=web_dialog)

    def identify_connection(self, task_id: str, version: int, account: str) -> dict[str, Any]:
        from deepheart.workflows.connections import identify_connection
        task = identify_connection(self._queue(), task_id, version, account)
        return self._enrich_task(task, include_details=False)

    def authorize_connection(self, task_id: str, version: int, account: str, secret: str) -> dict[str, Any]:
        from deepheart.workflows.connections import authorize_connection
        task = self._queue().get(task_id)
        self._engine.require_readonly_bot(task.payload["bot_id"])
        verified = authorize_connection(self._queue(), self.state_dir, task_id, version, account, secret)
        return self._enrich_task(verified, include_details=False)

    def submit_browser_login(
        self,
        task_id: str,
        pause_version: int,
        *,
        mode: str,
        username: str = "",
        password: str = "",
        cookies: str = "",
    ) -> dict[str, Any]:
        from deepheart.workflows.muse import submit_browser_login
        task = self._queue().get(task_id)
        self._engine.require_readonly_bot(task.payload["bot_id"])
        resumed = submit_browser_login(
            self._queue(),
            self.state_dir,
            task_id,
            pause_version,
            mode=mode,
            username=username,
            password=password,
            cookies=cookies,
        )
        return self._enrich_task(resumed, include_details=False)

    def submit_readonly(self, req: SubmitReadonlyRequest, *, choose_tool: bool = False, web_dialog=None) -> dict[str, Any]:
        task = self._channels.submit_readonly(
            req.request,
            [Path(item) for item in req.inputs], choose_tool=choose_tool,
            bot_id=req.bot_id,
            task_id=req.task_id,
            max_hops=req.max_hops,
            priority=req.priority,
            memory_repo=Path(req.memory_repo) if req.memory_repo else None,
            documents=Path(req.documents) if req.documents else None,
            model_overrides=req.model_overrides,
            web_dialog=web_dialog,
        )
        return self._enrich_task(task, include_details=True)

    def submit_coding(self, req: SubmitCodingRequest) -> dict[str, Any]:
        task = self._channels.submit_coding(
            Path(req.repo),
            req.request,
            req.test_command,
            task_id=req.task_id,
            max_hops=req.max_hops,
            priority=req.priority,
            follow_up=req.follow_up,
            publish_remote=req.publish_remote,
            publish_branch=req.publish_branch,
            require_publish_approval=req.require_publish_approval,
            model_overrides=req.model_overrides,
        )
        return self._enrich_task(task, include_details=True)

    def submit_browser(self, req: SubmitBrowserRequest) -> dict[str, Any]:
        url = DEEPSEEK_RESEARCH_URL if req.attended and req.url is None else (req.url or "")
        if not url:
            raise RelayError("A browser URL is required unless attended DeepSeek mode is selected")
        task = self._channels.submit_browser(
            url,
            req.request,
            task_id=req.task_id,
            allow_loopback=req.allow_loopback,
            max_hops=req.max_hops,
            priority=req.priority,
            model_overrides=req.model_overrides,
            attended=req.attended,
            login_only=req.login_only,
            chat_check=req.chat_check,
        )
        return self._enrich_task(task, include_details=True)

    def steer_task(self, task_id: str, req: SteerTaskRequest) -> dict[str, Any]:
        control = self._channels.steer(
            task_id,
            req.instruction,
            operation_id=req.operation_id,
            expected_version=req.expected_version,
        )
        return {"task": self.get_task(task_id), "control": asdict(control)}

    def cancel_task(self, task_id: str, req: CancelTaskRequest) -> dict[str, Any]:
        self._channels.cancel(task_id, operation_id=req.operation_id, expected_version=req.expected_version)
        return self.get_task(task_id)

    def resume_task(self, task_id: str, req: ResumeTaskRequest) -> dict[str, Any]:
        if req.clarification is None:
            self._channels.resume(task_id, pause_version=req.pause_version)
        else:
            if req.pause_version is None:
                raise ValueError("请提供当前问题的版本。")
            self._queue().resume(task_id, {"kind": "clarification", "answer": req.clarification},
                                 pause_version=req.pause_version)
        return self.get_task(task_id)

    def approve_task(self, task_id: str, req: ApproveTaskRequest) -> dict[str, Any]:
        self._channels.approve(task_id, **req.model_dump(exclude_defaults=True))
        return self.get_task(task_id)

    def continue_browser(self, task_id: str, req: BrowserContinueRequest) -> dict[str, Any]:
        self._channels.continue_browser(
            task_id,
            pause_version=req.pause_version,
            browser_version=req.browser_version,
            fields=req.fields,
            skip_interaction=req.skip_interaction,
        )
        return self.get_task(task_id)

    def get_task_patch(self, task_id: str) -> dict[str, Any]:
        task = self._queue().get(task_id)
        if task.status != "completed":
            raise RelayError(f"Task {task_id!r} has no approved patch")
        patch_bytes = self._engine.approved_patch(relay_thread(task_id))
        return {
            "task_id": task_id,
            "patch": patch_bytes.decode("utf-8", errors="replace"),
            "size_bytes": len(patch_bytes),
        }

    def result_file(self, task_id: str) -> Artifact:
        task = self._queue().get(task_id)
        artifact_id = (task.result or {}).get("file_artifact")
        if task.status != "completed" or not isinstance(artifact_id, str) or not artifact_id:
            raise KeyError("这项任务没有可下载的文件。")
        return self._stores.artifacts().read(relay_thread(task_id), artifact_id, max_bytes=MAX_DELIVERABLE_BYTES)

    def read_task_artifact(self, task_id: str, artifact_id: str, *, max_bytes: int = 256 * 1024) -> dict[str, Any]:
        task = self._queue().get(task_id)
        artifacts = self._stores.artifacts()
        scopes = [relay_thread(task_id), task_id]
        if isinstance(task.payload, dict) and isinstance(task.payload.get("browser_task_id"), str):
            scopes.append(task.payload["browser_task_id"])
        for scope in dict.fromkeys(scopes):
            try:
                artifact = artifacts.read(scope, artifact_id, max_bytes=max_bytes)
                try:
                    text = artifact.content.decode("utf-8")
                    is_binary = False
                except UnicodeDecodeError:
                    text = ""
                    is_binary = True
                return {
                    "task_id": task_id,
                    "scope": scope,
                    "artifact_id": artifact.artifact_id,
                    "filename": artifact.filename,
                    "size_bytes": len(artifact.content),
                    "is_binary": is_binary,
                    "text": text,
                }
            except KeyError:
                continue
        raise KeyError(f"Artifact {artifact_id!r} does not exist in task {task_id!r}")

    def publish_task(self, task_id: str, req: PublishTaskRequest) -> dict[str, Any]:
        task = self._queue().get(task_id)
        if task.status != "completed":
            raise RelayError(f"Task {task_id!r} has no approved patch")
        thread = relay_thread(task_id)
        try:
            published = self._engine.publish(thread, req.remote, req.branch)
            return {"status": "published", "task_id": task_id, **published}
        except ApprovalNeeded as exc:
            approval_task = submit_publication_approval(self.state_dir, exc.approval, stores=self._stores)
            return {
                "status": "approval_required",
                "source_task": task_id,
                "approval_task": self._enrich_task(approval_task, include_details=True),
            }

    def list_events(self, *, after: int = 0, task_id: str | None = None, limit: int = 100,
                    web_owner: str | None = None, recent: bool = False) -> dict[str, Any]:
        page = self._queue().events(after, task_id=task_id, limit=limit, web_owner=web_owner or "", recent=recent)
        next_cursor = page[-1].cursor if page else after
        return {"events": [_event_dict(item) for item in page], "next_cursor": next_cursor}

    def list_memory_rules(
        self,
        *,
        scope: str | None = None,
        space_id: str | None = None,
        bot_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        store = self._stores.memory()
        if scope is not None and scope not in {"global", "space", "bot"}:
            raise ValueError("Memory scope must be global, space, or bot")
        rules = store.list_rules_all(scope=scope, space_id=space_id, bot_id=bot_id, limit=limit)  # type: ignore[arg-type]
        return {"rules": rules, "spaces": store.list_spaces()}

    def search_memory(
        self,
        *,
        query: str = "",
        scope: str | None = None,
        space_id: str | None = None,
        bot_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        store = self._stores.memory()
        if scope is not None and scope not in {"global", "space", "bot"}:
            raise ValueError("Memory scope must be global, space, or bot")
        entries = store.list_entries_all(
            query=query, scope=scope, space_id=space_id, bot_id=bot_id, limit=limit  # type: ignore[arg-type]
        )
        return {"entries": entries, "spaces": store.list_spaces()}

    def put_memory_rule(self, req: CreateRuleRequest) -> dict[str, Any]:
        store = self._stores.memory()
        space_id = ""
        bot_id = ""
        if req.scope in {"space", "bot"}:
            if not req.repo:
                raise ValueError("Space and bot rules require a repository path")
            space_id = MemoryStore.space_for_repo(repository_root(Path(req.repo)))
        if req.scope == "bot":
            if not req.bot_id:
                raise ValueError("Bot rules require a bot_id")
            bot_id = req.bot_id
        return store.put_rule(
            req.key,
            req.text,
            verifier=req.verifier,
            source_ref=req.source_ref,
            scope=req.scope,
            space_id=space_id,
            bot_id=bot_id,
            supersedes=req.supersedes,
        )

    def list_memory_candidates(self, *, repo: str | None = None, space_id: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        store = self._stores.memory()
        resolved_space = space_id
        if resolved_space is None and repo:
            resolved_space = MemoryStore.space_for_repo(repository_root(Path(repo)))
        spaces = store.list_spaces()
        if resolved_space:
            candidates = store.pending_candidates(space_id=resolved_space, limit=limit, offset=offset)
            return {"candidates": candidates, "spaces": spaces}
        aggregated: list[dict[str, Any]] = []
        for sp in spaces:
            aggregated.extend(store.pending_candidates(space_id=sp, limit=limit, offset=offset))
            if len(aggregated) >= limit:
                break
        return {"candidates": aggregated[:limit], "spaces": spaces}

    def confirm_memory_candidate(self, candidate_id: str, req: ConfirmCandidateRequest) -> dict[str, Any]:
        return self._stores.memory().confirm_candidate(
            candidate_id, verifier=req.verifier, evidence=req.evidence, supersedes=req.supersedes
        )

    def reject_memory_candidate(self, candidate_id: str, req: RejectCandidateRequest) -> dict[str, Any]:
        return self._stores.memory().reject_candidate(candidate_id, reviewer=req.reviewer, reason=req.reason)

    def run_gc(self, req: GcRequest) -> dict[str, Any]:
        return asdict(collect_runtime(self.state_dir, retention_seconds=req.retention_seconds, stores=self._stores))
