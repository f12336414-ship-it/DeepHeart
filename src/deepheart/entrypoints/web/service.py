"""Control-plane application service backing the local DeepHeart Web UI."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from deepheart.capabilities.documents.office_files import MAX_DELIVERABLE_BYTES
from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.bots.recipes import approve_import, export_recipe, import_recipe, inspect_import
from deepheart.bots.registry import BotCard, BotRegistry, RegistryConflict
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
from deepheart.scheduling.muse_store import MuseStore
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
    DispatchDelegationRequest,
    GcRequest,
    ImportRecipeRequest,
    IngestWebhookRequest,
    InspectAcpRequest,
    OfficeHealthCheckRequest,
    OfficeHealthRepairRequest,
    ProbeAcpAgentRequest,
    ProposeVersionRequest,
    PublishTaskRequest,
    QuickSetupAcpRequest,
    RejectCandidateRequest,
    ResumeTaskRequest,
    RollbackPlaybookRequest,
    RunProbeRequest,
    StartAcpAuthRequest,
    SteerTaskRequest,
    SubmitAcpAuthInputRequest,
    SubmitBrowserRequest,
    SubmitCodingRequest,
    SubmitReadonlyRequest,
    ToggleProbeRequest,
    UiProfilePatch,
    UpdateAcpBindingsRequest,
    UpdateOfficeScheduleRequest,
    UpdatePlaybookRequest,
    UpsertAcpAgentRequest,
    UpsertChannelProbeRequest,
    VersionActionRequest,
)


def _card_dict(card: BotCard, registry: BotRegistry) -> dict[str, Any]:
    is_builtin = registry.is_builtin(card.bot_id)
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
        "is_builtin": is_builtin,
        "can_delete": not is_builtin,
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
    if kind in {"assistance", "browser", "connection", "muse_heartbeat", "bot_event"}:
        return bot_id in (payload.get("bot_id", "analyst"), payload.get("routed_from"))
    return False


def _primary_bot_for_task(task: Task, relay_report: dict[str, Any] | None) -> str | None:
    if relay_report and isinstance(relay_report.get("next_role"), str):
        return relay_report["next_role"]
    payload = task.payload if isinstance(task.payload, dict) else {}
    kind = payload.get("kind")
    if kind == "coding":
        return "coder"
    if kind in {"assistance", "browser", "connection", "muse_heartbeat", "bot_event"}:
        bot = payload.get("bot_id")
        return bot if isinstance(bot, str) and bot.strip() else "analyst"
    return None


def _in_active_hours(hour: int, start_hour: int, end_hour: int) -> bool:
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def _safe_office_text(text: str | None, *, limit: int = 160) -> str:
    cleaned = re.sub(r"\s+", " ", redact(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


_TASK_PRIORITY = {"paused": 3, "running": 2, "queued": 1}

_PROGRESS_ACTION_LABELS: dict[str, str] = {
    "started": "已启动",
    "web_search": "联网搜索",
    "browser_act": "交互操作网页",
    "browser_read": "浏览网页",
    "sandbox_code": "编写脚本",
    "draft_article": "撰写长文",
    "run_script": "执行脚本",
    "install_deps": "安装依赖",
    "manage_backlog": "更新待办",
    "manage_experiment": "记录实验",
    "update_playbook": "升级规范",
    "evolve_tool": "优化工具",
    "register_tool": "注册工具",
    "delegate": "派发协作",
    "request_approval": "发起审批",
}


def _format_elapsed_zh(seconds: int) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}秒"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}分{rem}秒"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}小时{rem_m}分"


def _describe_pause_state(pause_detail: dict[str, Any] | None) -> tuple[str, str]:
    kind = str((pause_detail or {}).get("kind") or "")
    mapping = {
        "browser_login": ("等你扫码/登录", "需要老板扫码或提供网页登录态才能继续干活～"),
        "browser_authentication": ("等你网页认证", "网页触发了登录或验证，等老板接管一下～"),
        "browser_handoff": ("等你接管网页", "浏览器需要老板手动点一下才能继续～"),
        "approval_required": ("等你审批拍板", "有个关键动作正在等蟹老板点头批准！"),
        "clarification": ("等你补充说明", "需求里有个细节想先和老板确认一下～"),
        "connection_authorization": ("等你账号授权", "需要老板提供连接授权码才能继续～"),
        "connection_identification": ("等你确认账号", "想请老板确认一下要连接的账号～"),
    }
    label, fallback = mapping.get(kind, ("等你确认", "老板快来看一眼，卡在这步等你拍板啦！"))
    summary = _safe_office_text((pause_detail or {}).get("summary"))
    return label, (summary or fallback)


def _describe_running_task(bot_id: str, payload: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return (state, zone, activity_label, speech_bubble) for a running task."""
    kind = str(payload.get("kind") or "")
    tool_call = payload.get("tool_call") if isinstance(payload.get("tool_call"), dict) else {}
    tool_name = str(tool_call.get("tool") or "")
    is_private_chat = bool(payload.get("chat_context"))

    if "evolve" in tool_name or "build_tool" in tool_name:
        return "evolving", "workshop", "改造升级工具中", "正在维修间打磨脚本、跑自测提升战斗力…"
    if kind == "coding":
        if bot_id == "reviewer":
            req_txt = "" if is_private_chat else _safe_office_text(payload.get("request"), limit=90)
            return "working", "workstation", "审查代码补丁", req_txt or "正在逐行挑刺审查补丁和单测…"
        req_txt = "" if is_private_chat else _safe_office_text(payload.get("request"), limit=90)
        return "working", "workstation", "敲代码改 bug", req_txt or "戴上耳机狂敲键盘实现需求中…"
    if kind == "browser":
        return "working", "workstation", "开浏览器调研中", "正在打开网页实地查资料、截图取证…"
    if kind == "muse_heartbeat":
        prompt_txt = _safe_office_text(payload.get("request"), limit=90)
        return "working", "workstation", "自主巡航干活中", prompt_txt or "定时闹钟响了，正在按 Playbook 自主调研发帖中！"
    if kind == "bot_event":
        ev_kind = str(payload.get("event_kind") or "signal")
        ch = str(payload.get("channel") or "event")
        req_txt = _safe_office_text(payload.get("request") or payload.get("title"), limit=90)
        if ev_kind == "delegated_task":
            sender = str(payload.get("delegated_by") or "总管")
            return "working", "workstation", f"执行派单 · {ch}", req_txt or f"正在处理 @{sender} 派发的专职任务单…"
        if ev_kind == "delegation_result":
            sender = str(payload.get("delegated_by") or "专职助手")
            return "working", "workstation", f"验收回执 · {ch}", req_txt or f"正在复核 @{sender} 提交的任务回执…"
        return "working", "workstation", f"事件唤醒 · {ch}", req_txt or f"收到 {ch} 新事件信号，已主动醒来响应！"
    if is_private_chat:
        return "working", "workstation", "回复老板私聊中", "正在专心回复老板刚刚发来的消息…"
    req_txt = _safe_office_text(payload.get("request"), limit=90)
    return "working", "workstation", "埋头处理任务中", req_txt or "正在全神贯注处理当前任务…"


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
        self._pause_sweep_lock = Lock()
        self._next_pause_sweep = 0.0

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
        try:
            from deepheart.workflows.bot_health import resolve_acp_recovered_incidents
            resolve_acp_recovered_incidents(self.state_dir)
        except Exception:  # noqa: BLE001
            pass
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
            is_authed = bool(readiness["authenticated"])
            if is_authed:
                try:
                    from deepheart.workflows.bot_health import resolve_acp_recovered_incidents
                    resolve_acp_recovered_incidents(self.state_dir)
                except Exception:  # noqa: BLE001
                    pass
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
                "authenticated": is_authed,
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
            primary = _primary_bot_for_task(task, reports[task.task_id])
            if primary:
                active_counts[primary] += 1
        return [
            self._bot_summary(card, registry, profiles[card.bot_id], active_counts)
            for card in cards
        ]

    def office_live(self, *, now: float | None = None) -> dict[str, Any]:
        from deepheart.workflows.pause_hygiene import pause_ttl_policy, sweep_paused_tasks

        if now is None:
            with self._pause_sweep_lock:
                mono = time.monotonic()
                if mono >= self._next_pause_sweep:
                    self._next_pause_sweep = mono + 30.0
                    sweep_paused_tasks(self.state_dir, stores=self._stores)
        ts = time.time() if now is None else float(now)
        local_dt = datetime.fromtimestamp(ts)
        registry = self._registry()
        cards = registry.list_all()
        profiles = self._profiles.resolve_map(cards)
        active_tasks = self._queue().active_tasks()
        latest_progress_fn = getattr(self._queue(), "latest_progress", None)
        progress_by_task = (
            latest_progress_fn([t.task_id for t in active_tasks])
            if (active_tasks and callable(latest_progress_fn))
            else {}
        )
        recent_progress_fn = getattr(self._queue(), "recent_progress", None)
        reports = self._relay_reports(active_tasks)
        queue_workers = self._queue().queue_summary("")["workers"]

        tasks_by_bot: dict[str, list[tuple[Task, dict[str, Any] | None]]] = {}
        for task in active_tasks:
            primary = _primary_bot_for_task(task, reports[task.task_id])
            if primary:
                tasks_by_bot.setdefault(primary, []).append((task, reports[task.task_id]))

        has_muse_db = (self.state_dir / "muse.sqlite").is_file()
        from deepheart.workflows.bot_health import (
            _is_acp_or_model_failure,
            _is_quota_failure,
            _latest_acp_verified_at,
        )
        acp_verified_at = _latest_acp_verified_at(self.state_dir)
        muse_store = MuseStore(self.state_dir) if has_muse_db else None
        heartbeats_by_bot: dict[str, dict[str, Any]] = {}
        custom_tool_counts: Counter[str] = Counter()
        recent_feed: list[dict[str, Any]] = []
        office_probes: list[dict[str, Any]] = []
        office_delegations: list[dict[str, Any]] = []
        open_incidents_by_bot: dict[str, list[dict[str, Any]]] = {}
        bot_names = {card.bot_id: card.name for card in cards}

        if muse_store is not None:
            open_incidents_by_bot = muse_store.open_incidents_by_bot()
            for hb in muse_store.list_heartbeats():
                bid = hb["bot_id"]
                existing = heartbeats_by_bot.get(bid)
                rank = (int(hb.get("enabled") or 0), 1 if hb.get("mode") == "autonomous" else 0, float(hb.get("created_at") or 0))
                if existing is None or rank > existing["_rank"]:
                    heartbeats_by_bot[bid] = {**hb, "_rank": rank}
            for tool in muse_store.list_custom_tools():
                custom_tool_counts[str(tool.get("bot_id") or "")] += 1
            for item in muse_store.recent_activities_all(limit=24):
                bid = str(item.get("bot_id") or "")
                recent_feed.append(
                    {
                        "id": int(item["id"]),
                        "bot_id": bid,
                        "bot_name": bot_names.get(bid, bid),
                        "action_type": str(item.get("action_type") or ""),
                        "goal": _safe_office_text(item.get("goal"), limit=120),
                        "status": str(item.get("status") or ""),
                        "summary": _safe_office_text(item.get("summary"), limit=180),
                        "day": str(item.get("day") or ""),
                        "created_at": float(item.get("created_at") or 0.0),
                    }
                )
            for p in muse_store.list_probes():
                office_probes.append(self._sanitize_probe(p, muse_store=muse_store, bot_names=bot_names, ts=ts))
            for d in muse_store.list_delegations(limit=15):
                from_id = str(d.get("from_bot_id") or "")
                to_id = str(d.get("to_bot_id") or "")
                office_delegations.append(
                    {
                        "delegation_id": str(d["delegation_id"]),
                        "parent_task_id": str(d["parent_task_id"]),
                        "child_task_id": str(d["child_task_id"]),
                        "callback_task_id": d.get("callback_task_id"),
                        "from_bot_id": from_id,
                        "from_bot_name": bot_names.get(from_id, from_id),
                        "to_bot_id": to_id,
                        "to_bot_name": bot_names.get(to_id, to_id),
                        "channel": str(d.get("channel") or ""),
                        "goal": _safe_office_text(d.get("goal"), limit=140),
                        "status": str(d.get("status") or "queued"),
                        "result_summary": _safe_office_text(d.get("result_summary"), limit=160) if d.get("result_summary") else None,
                        "created_at": float(d.get("created_at") or 0.0),
                        "updated_at": float(d.get("updated_at") or 0.0),
                    }
                )

        summary_counts: Counter[str] = Counter()
        office_bots: list[dict[str, Any]] = []
        for card in cards:
            usage = registry.usage(card.bot_id)
            profile = profiles[card.bot_id]
            bot_tasks = tasks_by_bot.get(card.bot_id, [])
            bot_tasks.sort(key=lambda pair: _TASK_PRIORITY.get(pair[0].status, 0), reverse=True)
            top_task, _top_report = bot_tasks[0] if bot_tasks else (None, None)
            paused_pairs = sorted(
                (pair for pair in bot_tasks if pair[0].status == "paused"),
                key=lambda pair: (pair[0].pause_version, pair[0].task_id),
                reverse=True,
            )
            pending_tasks: list[dict[str, Any]] = []
            for p_task, _p_report in paused_pairs:
                p_detail = p_task.pause_detail if isinstance(p_task.pause_detail, dict) else {}
                approval = (
                    ApprovalRequest.from_task(p_task)
                    if isinstance(p_detail.get("action_sha256"), str) and isinstance(p_detail.get("action"), dict)
                    else None
                )
                pause_kind = str(p_detail.get("kind") or "")
                action_obj = approval.action if approval is not None and isinstance(approval.action, dict) else {}
                action_kind = str(action_obj.get("kind") or "") or None
                registry_approval = bool(action_obj.get("registry")) and action_kind in {
                    "enable_capability",
                    "grant_capability",
                }
                p_is_chat = bool(isinstance(p_task.payload, dict) and p_task.payload.get("chat_context"))
                p_summary = _safe_office_text(p_detail.get("summary"), limit=220) or _describe_pause_state(p_detail)[1]
                pending_tasks.append(
                    {
                        "task_id": p_task.task_id,
                        "pause_version": p_task.pause_version,
                        "pause_kind": pause_kind,
                        "action_kind": action_kind,
                        "action_sha256": approval.action_sha256 if approval is not None else None,
                        "registry_approval": registry_approval,
                        "summary": p_summary,
                        "source_channel": "chat" if p_is_chat else "web",
                        "can_approve": approval is not None,
                        "can_clarify": pause_kind == "clarification",
                        "can_resume": approval is None
                        and pause_kind
                        not in {
                            "clarification",
                            "browser_login",
                            "connection_authorization",
                            "connection_identification",
                        },
                        "needs_form_auth": pause_kind
                        in {
                            "browser_login",
                            "connection_authorization",
                            "connection_identification",
                        },
                    }
                )
            hb = heartbeats_by_bot.get(card.bot_id)

            recent_acts: list[dict[str, Any]] = []
            playbook_info: dict[str, Any] | None = None
            today_stats = {
                "day": local_dt.strftime("%Y-%m-%d"),
                "posts": 0,
                "engagements": 0,
                "browses": 0,
                "reviews": 0,
                "rests": 0,
                "total": 0,
                "minutes_since_last_post": None,
            }
            if muse_store is not None:
                today_stats = muse_store.today_activity_stats(card.bot_id, now=ts)
                pb = muse_store.get_playbook(card.bot_id)
                if pb is not None:
                    playbook_info = {
                        "version": int(pb["version"]),
                        "source": str(pb["source"]),
                        "reason": _safe_office_text(pb.get("reason"), limit=120),
                        "created_at": float(pb["created_at"]),
                    }
                for act in muse_store.recent_activities(card.bot_id, limit=8):
                    recent_acts.append(
                        {
                            "id": int(act["id"]),
                            "action_type": str(act.get("action_type") or ""),
                            "goal": _safe_office_text(act.get("goal"), limit=120),
                            "status": str(act.get("status") or ""),
                            "summary": _safe_office_text(act.get("summary"), limit=180),
                            "day": str(act.get("day") or ""),
                            "created_at": float(act.get("created_at") or 0.0),
                        }
                    )

            hb_info: dict[str, Any] | None = None
            if hb is not None:
                next_run_at = float(hb.get("next_run_at") or ts)
                hb_info = {
                    "id": str(hb["id"]),
                    "mode": str(hb.get("mode") or "chat"),
                    "enabled": bool(hb.get("enabled")),
                    "interval_minutes": int(hb["interval_minutes"]) if hb.get("interval_minutes") is not None else 60,
                    "active_start_hour": int(hb["active_start_hour"]) if hb.get("active_start_hour") is not None else 9,
                    "active_end_hour": int(hb["active_end_hour"]) if hb.get("active_end_hour") is not None else 23,
                    "next_run_at": next_run_at,
                    "next_run_in_seconds": max(0, int(round(next_run_at - ts))) if hb.get("enabled") else None,
                    "last_run_at": float(hb["last_run_at"]) if hb.get("last_run_at") is not None else None,
                    "last_status": str(hb["last_status"]) if hb.get("last_status") else None,
                    "last_summary": _safe_office_text(hb.get("last_summary"), limit=140) if hb.get("last_summary") else None,
                    "run_count": int(hb.get("run_count") or 0),
                }

            current_task_info: dict[str, Any] | None = None
            if top_task is not None:
                top_payload = top_task.payload if isinstance(top_task.payload, dict) else {}
                is_chat = bool(top_payload.get("chat_context"))
                if top_task.status == "paused":
                    t_summary = _safe_office_text((top_task.pause_detail or {}).get("summary"), limit=120)
                elif is_chat:
                    t_summary = "正在处理私聊对话"
                else:
                    t_summary = _safe_office_text(top_payload.get("request"), limit=120)
                t_kind = str(top_payload.get("kind") or "task")
                ev_kind = str(top_payload.get("event_kind") or "")
                if t_kind == "bot_event":
                    wake_source = "delegation" if ev_kind in {"delegated_task", "delegation_result"} else "event"
                elif t_kind == "muse_heartbeat":
                    wake_source = "heartbeat"
                elif is_chat:
                    wake_source = "chat"
                else:
                    wake_source = "task"
                live_progress_info: dict[str, Any] | None = None
                recent_steps_info: list[dict[str, Any]] = []
                if top_task.status == "running":
                    raw_prog = progress_by_task.get(top_task.task_id)
                    if isinstance(raw_prog, dict):
                        live_progress_info = {
                            "steps_completed": int(raw_prog.get("steps_completed") or 0),
                            "last_action": str(raw_prog.get("last_action") or ""),
                            "last_thought": _safe_office_text(raw_prog.get("last_thought"), limit=140),
                            "last_observation": _safe_office_text(raw_prog.get("last_observation"), limit=140),
                            "elapsed_seconds": int(raw_prog.get("elapsed_seconds") or 0),
                            "seconds_without_progress": int(raw_prog.get("seconds_without_progress") or 0),
                        }
                    if callable(recent_progress_fn):
                        for entry in recent_progress_fn(top_task.task_id, limit=6):
                            recent_steps_info.append({
                                "steps_completed": int(entry.get("steps_completed") or 0),
                                "last_action": str(entry.get("last_action") or ""),
                                "last_thought": _safe_office_text(entry.get("last_thought"), limit=120),
                                "last_observation": _safe_office_text(entry.get("last_observation"), limit=120),
                                "elapsed_seconds": int(entry.get("elapsed_seconds") or 0),
                                "seconds_without_progress": int(entry.get("seconds_without_progress") or 0),
                                **({"recorded_at": str(entry["recorded_at"])} if entry.get("recorded_at") else {}),
                            })
                current_task_info = {
                    "task_id": top_task.task_id,
                    "kind": t_kind,
                    "status": top_task.status,
                    "pool": top_task.pool,
                    "started_by_chat": is_chat,
                    "wake_source": wake_source,
                    **({"channel": str(top_payload["channel"])} if top_payload.get("channel") else {}),
                    **({"delegated_by": str(top_payload["delegated_by"])} if top_payload.get("delegated_by") else {}),
                    "summary": t_summary,
                    **({"live_progress": live_progress_info} if live_progress_info is not None else {}),
                    **({"recent_steps": recent_steps_info} if recent_steps_info else {}),
                }

            # State machine derivation
            if card.status != "active":
                state = "archived"
                zone = "archived"
                is_working = False
                activity_label = "已归档休假"
                speech_bubble = "已休长假，需要时可以从花名册一键复活～"
            elif top_task is not None and top_task.status == "paused":
                state = "needs_boss"
                zone = "meeting"
                is_working = False
                activity_label, speech_bubble = _describe_pause_state(
                    top_task.pause_detail if isinstance(top_task.pause_detail, dict) else None
                )
            elif top_task is not None and top_task.status == "running":
                top_payload = top_task.payload if isinstance(top_task.payload, dict) else {}
                state, zone, activity_label, speech_bubble = _describe_running_task(card.bot_id, top_payload)
                lp = (current_task_info or {}).get("live_progress")
                if isinstance(lp, dict):
                    steps_n = int(lp.get("steps_completed") or 0)
                    raw_act = str(lp.get("last_action") or "")
                    act_zh = _PROGRESS_ACTION_LABELS.get(raw_act, raw_act or "处理中")
                    elapsed_zh = _format_elapsed_zh(int(lp.get("elapsed_seconds") or 0))
                    activity_label = f"第 {steps_n} 步 · {act_zh}" if steps_n > 0 else f"已开工 · {act_zh}"
                    detail_txt = str(lp.get("last_thought") or lp.get("last_observation") or "").strip()
                    speech_bubble = _safe_office_text(
                        f"已推进 {steps_n} 步（已耗时 {elapsed_zh}）：{detail_txt}"
                        if detail_txt
                        else f"已推进 {steps_n} 步（已耗时 {elapsed_zh}），持续执行中…",
                        limit=150,
                    )
                is_working = True
            elif top_task is not None and top_task.status == "queued":
                state = "queued"
                zone = "workstation"
                is_working = True
                activity_label = "接单准备开工"
                speech_bubble = "刚接到新活，正在工位热身排队等执行槽位…"
            elif hb is not None and bool(hb.get("enabled")):
                start_h = int(hb["active_start_hour"]) if hb.get("active_start_hour") is not None else 9
                end_h = int(hb["active_end_hour"]) if hb.get("active_end_hour") is not None else 23
                last_status = str(hb.get("last_status") or "")
                last_run_at = float(hb["last_run_at"]) if hb.get("last_run_at") is not None else None
                hb_sum = str(hb.get("last_summary") or "")
                hb_resolved_inc = muse_store.get_health_incident(f"hb:{card.bot_id}") if muse_store is not None else None
                has_open_hb_inc = any(
                    inc.get("source_kind") == "heartbeat"
                    for inc in open_incidents_by_bot.get(card.bot_id, [])
                )
                hb_recovered_by_act = any(
                    act.get("status") == "ok"
                    and act.get("action_type") in {"evolve", "health_ok"}
                    and float(act.get("created_at") or 0.0) >= (last_run_at or 0.0)
                    for act in recent_acts
                )
                hb_recovered_by_acp = bool(
                    (_is_quota_failure(hb_sum) or _is_acp_or_model_failure(hb_sum))
                    and acp_verified_at is not None
                    and (last_run_at is None or acp_verified_at >= last_run_at)
                )
                hb_recovered_by_resolve = bool(
                    hb_resolved_inc is not None
                    and hb_resolved_inc.get("status") == "resolved"
                    and float(hb_resolved_inc.get("resolved_at") or 0.0) >= (last_run_at or 0.0)
                )
                hb_error_cleared = (not has_open_hb_inc) and (
                    hb_recovered_by_act or hb_recovered_by_acp or hb_recovered_by_resolve
                )
                if hb.get("mode") == "autonomous" and (
                    not _in_active_hours(local_dt.hour, start_h, end_h) or last_status == "sleep"
                ):
                    state = "sleeping"
                    zone = "bedroom"
                    is_working = False
                    activity_label = "趴工位打盹"
                    speech_bubble = f"已下班趴工位补觉啦（{start_h:02d}:00–{end_h:02d}:00 上班）"
                elif (
                    last_status in {"script_error", "timeout", "failed", "blocked_dlp"}
                    and (last_run_at is None or ts - last_run_at <= 7200)
                    and not hb_error_cleared
                ):
                    state = "error"
                    zone = "workshop"
                    is_working = False
                    error_labels = {
                        "script_error": "脚本报错待自修",
                        "timeout": "刚才超时卡壳",
                        "blocked_dlp": "触发安全拦截",
                        "failed": "执行报错排查",
                    }
                    activity_label = error_labels.get(last_status, "执行报错排查")
                    speech_bubble = _safe_office_text(hb.get("last_summary")) or "刚才卡壳了，准备下次巡航进维修间自修。"
                elif last_status == "needs_user":
                    state = "needs_boss"
                    zone = "meeting"
                    is_working = False
                    activity_label = "喊老板支援中"
                    speech_bubble = _safe_office_text(hb.get("last_summary")) or "遇到需要老板拍板的事啦！"
                else:
                    state = "slacking"
                    zone = "lounge"
                    is_working = False
                    latest_act = recent_acts[0] if recent_acts else None
                    next_in_min = max(0, round((float(hb.get("next_run_at") or ts) - ts) / 60.0))
                    if latest_act and latest_act["action_type"] == "rest":
                        activity_label = "正大光明摸鱼中"
                    else:
                        activity_label = "刚交差·喝咖啡摸鱼"
                    if hb.get("last_summary"):
                        speech_bubble = _safe_office_text(hb.get("last_summary"), limit=110)
                    else:
                        speech_bubble = f"在工位偷闲喝杯咖啡，约 {next_in_min} 分钟后继续巡航开工"
            else:
                state = "slacking"
                zone = "lounge"
                is_working = False
                if card.bot_id == "coder":
                    activity_label = "没需求·工位擦键盘"
                elif card.bot_id == "reviewer":
                    activity_label = "等交作业·工位摸鱼"
                else:
                    activity_label = "待命·工位摸鱼"
                if usage.last_used > 0:
                    speech_bubble = "刚忙完一阵，正在工位喝咖啡等老板派活～"
                else:
                    speech_bubble = "今天还没收到新派单，正在工位带薪摸鱼中～"

            raw_incidents = open_incidents_by_bot.get(card.bot_id, [])
            if raw_incidents:
                from deepheart.workflows.bot_health import describe_incident_repair
            else:
                describe_incident_repair = None
            safe_incidents = [
                {
                    "incident_key": str(inc["incident_key"]),
                    "source_kind": str(inc["source_kind"]),
                    "source_id": str(inc["source_id"]),
                    "severity": str(inc["severity"]),
                    "status": str(inc["status"]),
                    "error_code": str(inc["error_code"]),
                    "summary": _safe_office_text(inc.get("summary"), limit=200),
                    "recovery_hint": _safe_office_text(inc.get("recovery_hint"), limit=180),
                    "consecutive_failures": int(inc.get("consecutive_failures") or 1),
                    "heal_attempts": int(inc.get("heal_attempts") or 0),
                    "max_heal_attempts": int(inc.get("max_heal_attempts") or 0),
                    "notified_count": int(inc.get("notified_count") or 0),
                    "last_notified_at": float(inc["last_notified_at"]) if inc.get("last_notified_at") is not None else None,
                    "last_seen_at": float(inc.get("last_seen_at") or ts),
                    "repair": describe_incident_repair(inc, state_dir=self.state_dir) if describe_incident_repair is not None else None,
                }
                for inc in raw_incidents
            ]
            has_quota = any(inc.get("error_code") == "quota_exhausted" for inc in safe_incidents)
            if any(inc["status"] == "needs_boss" for inc in safe_incidents):
                health_status = "sick"
                health_headline = "模型额度已用尽" if has_quota else "生病需老板介入"
            elif safe_incidents:
                health_status = "healing"
                health_headline = "后台自动恢复中"
            else:
                health_status = "healthy"
                health_headline = "健康在线"

            if card.status == "active" and health_status == "sick" and state in {"slacking", "sleeping"}:
                state = "error"
                zone = "workshop"
                is_working = False
                activity_label = "模型额度已用尽" if has_quota else "生病待救·需老板介入"
                speech_bubble = safe_incidents[0]["summary"] or speech_bubble

            summary_counts[state] += 1
            if card.status == "active":
                summary_counts["total_active"] += 1
                summary_counts[f"health_{health_status}"] += 1

            is_builtin = registry.is_builtin(card.bot_id)
            office_bots.append(
                {
                    "bot_id": card.bot_id,
                    "name": card.name,
                    "duty": card.duty,
                    "status": card.status,
                    "version": card.version,
                    "routing_tier": card.routing_tier,
                    "is_builtin": is_builtin,
                    "can_delete": not is_builtin,
                    "ui_profile": asdict(profile),
                    "active_tasks_count": len(bot_tasks),
                    "state": state,
                    "zone": zone,
                    "is_working": is_working,
                    "activity_label": activity_label,
                    "speech_bubble": speech_bubble,
                    "current_task": current_task_info,
                    "pending_tasks": pending_tasks,
                    "heartbeat": hb_info,
                    "playbook": playbook_info,
                    "today_stats": today_stats,
                    "custom_tools_count": custom_tool_counts.get(card.bot_id, 0),
                    "recent_activities": recent_acts,
                    "growth": muse_store.growth_diagnosis(card.bot_id, now=ts) if muse_store is not None else None,
                    "health": {
                        "status": health_status,
                        "headline": health_headline,
                        "incidents": safe_incidents,
                    },
                }
            )

        state_order = {
            "needs_boss": 0,
            "working": 1,
            "evolving": 2,
            "queued": 3,
            "error": 4,
            "slacking": 5,
            "sleeping": 6,
            "archived": 7,
        }
        office_bots.sort(
            key=lambda b: (
                state_order.get(b["state"], 9),
                -int(bool(b["ui_profile"]["primary"])),
                -int(bool(b["heartbeat"] and b["heartbeat"]["enabled"])),
                b["bot_id"],
            )
        )

        return {
            "generated_at": ts,
            "local_time": local_dt.strftime("%H:%M"),
            "summary": {
                "total_active": summary_counts["total_active"],
                "working": summary_counts["working"] + summary_counts["evolving"] + summary_counts["queued"],
                "working_only": summary_counts["working"],
                "evolving": summary_counts["evolving"],
                "queued": summary_counts["queued"],
                "needs_boss": summary_counts["needs_boss"],
                "slacking": summary_counts["slacking"],
                "sleeping": summary_counts["sleeping"],
                "error": summary_counts["error"],
                "archived": summary_counts["archived"],
                "sick": summary_counts["health_sick"],
                "healing": summary_counts["health_healing"],
                "online_workers": sum(int(pool.get("online") or 0) for pool in queue_workers.values()),
                "probes_total": len(office_probes),
                "probes_enabled": sum(1 for p in office_probes if p["enabled"]),
                "active_delegations": sum(1 for d in office_delegations if d["status"] in {"queued", "running"}),
            },
            "queue_workers": queue_workers,
            "bots": office_bots,
            "probes": office_probes,
            "delegations": office_delegations,
            "recent_feed": recent_feed,
            "pause_policy": pause_ttl_policy(),
            "token_usage_24h": muse_store.summarize_llm_usage(hours=24.0, now=ts) if muse_store is not None else None,
        }

    def office_usage(self) -> dict[str, Any]:
        ts = time.time()
        muse_store = MuseStore(self.state_dir)
        return {
            "generated_at": ts,
            "last_24h": muse_store.summarize_llm_usage(hours=24.0, now=ts),
            "last_7d": muse_store.summarize_llm_usage(hours=168.0, now=ts),
        }

    @staticmethod
    def _sanitize_probe(
        probe: dict[str, Any],
        *,
        muse_store: MuseStore,
        bot_names: dict[str, str],
        ts: float,
    ) -> dict[str, Any]:
        raw_cfg = probe.get("config") if isinstance(probe.get("config"), dict) else {}
        safe_cfg = {k: v for k, v in raw_cfg.items() if k != "token_sha256"}
        next_check = float(probe["next_check_at"]) if probe.get("next_check_at") is not None else ts
        target_id = str(probe["target_bot_id"])
        coord_id = str(probe["coordinator_bot_id"]) if probe.get("coordinator_bot_id") else None
        return {
            "probe_id": str(probe["probe_id"]),
            "name": str(probe["name"]),
            "channel": str(probe["channel"]),
            "kind": str(probe["kind"]),
            "target_bot_id": target_id,
            "target_bot_name": bot_names.get(target_id, target_id),
            "coordinator_bot_id": coord_id,
            "enabled": bool(probe.get("enabled")),
            "interval_seconds": int(probe["interval_seconds"]) if probe.get("interval_seconds") is not None else 300,
            "max_wakes_per_hour": int(probe["max_wakes_per_hour"]) if probe.get("max_wakes_per_hour") is not None else 6,
            "wakes_1h": muse_store.count_probe_wakes_since(str(probe["probe_id"]), ts - 3600.0),
            "next_check_at": next_check,
            "next_check_in_seconds": max(0, int(round(next_check - ts))) if probe.get("enabled") and probe.get("kind") != "webhook" else None,
            "last_checked_at": float(probe["last_checked_at"]) if probe.get("last_checked_at") is not None else None,
            "last_event_at": float(probe["last_event_at"]) if probe.get("last_event_at") is not None else None,
            "last_status": str(probe["last_status"]) if probe.get("last_status") else None,
            "last_summary": _safe_office_text(probe.get("last_summary"), limit=180) if probe.get("last_summary") else None,
            "events_total": int(probe.get("events_total") or 0),
            "consecutive_errors": int(probe.get("consecutive_errors") or 0),
            "has_token": bool(raw_cfg.get("token_sha256")),
            "config": safe_cfg,
        }

    def office_list_probes(self) -> dict[str, Any]:
        ts = time.time()
        cards = self._registry().list_all()
        bot_names = {c.bot_id: c.name for c in cards}
        muse_store = MuseStore(self.state_dir)
        return {
            "probes": [
                self._sanitize_probe(p, muse_store=muse_store, bot_names=bot_names, ts=ts)
                for p in muse_store.list_probes()
            ]
        }

    def office_upsert_probe(self, req: UpsertChannelProbeRequest) -> dict[str, Any]:
        from deepheart.workflows.muse import _normalize_command, _safe_project_dir, _validate_public_url

        registry = self._registry()
        target_card = registry.get(req.target_bot_id)
        if target_card.status != "active" or not target_card.is_readonly_role:
            raise ValueError(f"目标 Bot {req.target_bot_id!r} 未启用或不支持接收事件。")
        if req.coordinator_bot_id:
            coord_card = registry.get(req.coordinator_bot_id)
            if coord_card.status != "active" or not coord_card.is_readonly_role:
                raise ValueError(f"协调总管 Bot {req.coordinator_bot_id!r} 未启用。")

        cfg = {k: v for k, v in dict(req.config).items() if k != "token_sha256"}
        if req.kind == "http_feed":
            raw_url = str(cfg.get("url") or "").strip()
            if not raw_url:
                raise ValueError("HTTP/RSS 探针必须提供公开 url。")
            cfg["url"] = _validate_public_url(raw_url)
        elif req.kind == "script":
            project = str(cfg.get("project") or "").strip()
            if not project:
                raise ValueError("脚本探针必须指定沙箱项目 project。")
            _safe_project_dir(self.state_dir, project)
            cmd = _normalize_command(cfg.get("command"), max_items=24)
            if len(cmd) < 2:
                raise ValueError("脚本探针必须提供完整脚本执行命令 command。")
            cfg["command"] = cmd
        elif req.kind == "webhook":
            if req.webhook_token:
                cfg["token_sha256"] = hashlib.sha256(req.webhook_token.encode("utf-8")).hexdigest()
            else:
                existing = MuseStore(self.state_dir).get_probe(req.probe_id)
                if existing and isinstance(existing.get("config"), dict) and existing["config"].get("token_sha256"):
                    cfg["token_sha256"] = existing["config"]["token_sha256"]

        MuseStore(self.state_dir).upsert_probe(
            req.probe_id,
            name=req.name,
            channel=req.channel,
            kind=req.kind,
            target_bot_id=req.target_bot_id,
            coordinator_bot_id=req.coordinator_bot_id,
            enabled=req.enabled,
            interval_seconds=req.interval_seconds,
            max_wakes_per_hour=req.max_wakes_per_hour,
            config=cfg,
        )
        return self.office_live()

    def office_toggle_probe(self, probe_id: str, req: ToggleProbeRequest) -> dict[str, Any]:
        updated = MuseStore(self.state_dir).set_probe_enabled(probe_id, req.enabled)
        if updated is None:
            raise KeyError(f"找不到探针 {probe_id!r}")
        return self.office_live()

    def office_run_probe(self, probe_id: str, req: RunProbeRequest) -> dict[str, Any]:
        from deepheart.workflows.channel_probes import run_probe_once

        probe = MuseStore(self.state_dir).get_probe(probe_id)
        if probe is None:
            raise KeyError(f"找不到探针 {probe_id!r}")
        run_res = run_probe_once(
            self.state_dir,
            probe,
            stores=self._stores,
            force_emit_first=req.force_emit_first,
        )
        snapshot = self.office_live()
        return {**snapshot, "probe_run": run_res}

    def office_delete_probe(self, probe_id: str) -> dict[str, Any]:
        if not MuseStore(self.state_dir).delete_probe(probe_id):
            raise KeyError(f"找不到探针 {probe_id!r}")
        return self.office_live()

    def office_ingest_webhook(self, probe_id: str, req: IngestWebhookRequest) -> dict[str, Any]:
        from deepheart.workflows.channel_probes import ingest_webhook_event

        ingest_res = ingest_webhook_event(
            self.state_dir,
            probe_id,
            req.model_dump(exclude={"token"}),
            token=req.token,
            stores=self._stores,
        )
        snapshot = self.office_live()
        return {**snapshot, "ingest_result": ingest_res}

    def office_dispatch_delegation(self, req: DispatchDelegationRequest) -> dict[str, Any]:
        from deepheart.entrypoints.triggers import submit_bot_event

        registry = self._registry()
        from_card = registry.get(req.from_bot_id)
        to_card = registry.get(req.to_bot_id)
        if from_card.status != "active" or not from_card.is_readonly_role:
            raise ValueError(f"派单方 Bot {req.from_bot_id!r} 未启用。")
        if to_card.status != "active" or not to_card.is_readonly_role:
            raise ValueError(f"接单方 Bot {req.to_bot_id!r} 未启用。")
        if req.from_bot_id == req.to_bot_id:
            raise ValueError("不能向自己派发专职任务单。")

        delegation_id = "dlg-" + uuid4().hex[:12]
        channel = (req.channel.strip() or req.to_bot_id)[:48]
        receipt = submit_bot_event(
            self.state_dir,
            f"delegate:{delegation_id}",
            delegation_id,
            bot_id=req.to_bot_id,
            channel=channel,
            event_kind="delegated_task",
            title=f"来自 {from_card.name} 的任务单",
            summary=req.goal,
            data={"from_bot_id": req.from_bot_id},
            coordinator_bot_id=req.from_bot_id,
            delegation_id=delegation_id,
            delegation_depth=1,
            delegated_by=req.from_bot_id,
            overlap="queue_one",
            priority=2,
            stores=self._stores,
        )
        delegation = MuseStore(self.state_dir).create_delegation(
            delegation_id,
            parent_task_id=f"manual:{delegation_id}",
            child_task_id=receipt.task_id or delegation_id,
            from_bot_id=req.from_bot_id,
            to_bot_id=req.to_bot_id,
            channel=channel,
            goal=req.goal,
            status="queued",
        )
        snapshot = self.office_live()
        return {**snapshot, "delegation": delegation}

    def office_check_health(self, req: OfficeHealthCheckRequest) -> dict[str, Any]:
        from deepheart.workflows.bot_health import sweep_bot_health

        report = sweep_bot_health(
            self.state_dir,
            stores=self._stores,
            bot_id=req.bot_id.strip() if req.bot_id else None,
            active_probe=True,
        )
        return {"report": report, "office": self.office_live()}

    def office_repair_health_incident(self, req: OfficeHealthRepairRequest) -> dict[str, Any]:
        from deepheart.workflows.bot_health import repair_health_incident

        res = repair_health_incident(
            self.state_dir,
            bot_id=req.bot_id.strip(),
            incident_key=req.incident_key.strip(),
            mode=req.mode,
            cookies=req.cookies,
            token=req.token,
            account=req.account,
            secret=req.secret,
            provider=req.provider,
            stores=self._stores,
        )
        return {"result": res, "office": self.office_live()}

    def office_resolve_health_incident(self, incident_key: str) -> dict[str, Any]:
        muse_store = MuseStore(self.state_dir)
        prev = muse_store.resolve_health_incident(
            incident_key,
            summary="老板已手动确认并处理完成",
        )
        if prev is None:
            raise KeyError(f"找不到未关闭的健康告警 {incident_key!r}")
        if prev.get("source_kind") == "heartbeat" and prev.get("source_id"):
            muse_store.mark_heartbeat_healed(
                str(prev["source_id"]),
                summary=f"老板已确认解除告警：{prev['summary']}",
            )
        muse_store.log_activity(
            str(prev["bot_id"]),
            heartbeat_id=None,
            action_type="health_ok",
            goal="老板手动处理完成",
            status="ok",
            summary=f"老板已确认解除告警：{prev['summary']}",
        )
        return self.office_live()

    def office_update_schedule(self, bot_id: str, req: UpdateOfficeScheduleRequest) -> dict[str, Any]:
        clean_id = bot_id.strip()
        self._registry().get(clean_id)
        if req.active_start_hour == req.active_end_hour:
            raise ValueError("活跃时段起止小时不能相同。")
        muse_store = MuseStore(self.state_dir)
        hbs = muse_store.list_heartbeats(bot_id=clean_id)
        hb = next((h for h in hbs if h.get("mode") == "autonomous"), None) or (hbs[0] if hbs else None)
        if hb is None:
            raise KeyError(f"Bot {clean_id!r} 尚未配置定时巡航。")
        local_hour = datetime.fromtimestamp(time.time()).hour
        in_now = _in_active_hours(local_hour, req.active_start_hour, req.active_end_hour)
        muse_store.update_heartbeat_schedule(
            str(hb["id"]),
            active_start_hour=req.active_start_hour,
            active_end_hour=req.active_end_hour,
            interval_minutes=req.interval_minutes,
            enabled=req.enabled,
            wake_soon=in_now,
        )
        return self.office_live()

    def office_get_playbook(self, bot_id: str) -> dict[str, Any]:
        clean_id = bot_id.strip()
        self._registry().get(clean_id)
        muse_store = MuseStore(self.state_dir)
        return {
            "bot_id": clean_id,
            "current": muse_store.get_playbook(clean_id),
            "versions": muse_store.list_playbook_versions(clean_id, limit=10),
        }

    def office_update_playbook(self, bot_id: str, req: UpdatePlaybookRequest) -> dict[str, Any]:
        from deepheart.workflows.muse import _scan_egress_secrets

        clean_id = bot_id.strip()
        self._registry().get(clean_id)
        if hits := _scan_egress_secrets(req.content, include_paths=False):
            raise ValueError(f"Playbook 内容命中敏感凭据拦截规则（{', '.join(hits)}），请先移除密钥或 Token。")
        muse_store = MuseStore(self.state_dir)
        saved = muse_store.update_playbook(
            clean_id,
            req.content,
            reason=req.reason,
            source="owner",
        )
        return {
            "bot_id": clean_id,
            "current": saved,
            "versions": muse_store.list_playbook_versions(clean_id, limit=10),
            "office": self.office_live(),
        }

    def office_rollback_playbook(self, bot_id: str, req: RollbackPlaybookRequest) -> dict[str, Any]:
        clean_id = bot_id.strip()
        self._registry().get(clean_id)
        muse_store = MuseStore(self.state_dir)
        rolled = muse_store.rollback_playbook(clean_id, target_version=req.target_version)
        if rolled is None:
            raise ValueError("没有可回滚的历史 Playbook 版本。")
        return {
            "bot_id": clean_id,
            "current": rolled,
            "versions": muse_store.list_playbook_versions(clean_id, limit=10),
            "office": self.office_live(),
        }

    def office_approve_task(self, task_id: str, req: ApproveTaskRequest) -> dict[str, Any]:
        self._channels.approve(task_id, **req.model_dump(exclude_defaults=True))
        return self.office_live()

    def office_cancel_task(self, task_id: str, req: CancelTaskRequest) -> dict[str, Any]:
        self._channels.cancel(task_id, operation_id=req.operation_id, expected_version=req.expected_version)
        return self.office_live()

    def office_resume_task(self, task_id: str, req: ResumeTaskRequest) -> dict[str, Any]:
        if req.clarification is None:
            self._channels.resume(task_id, pause_version=req.pause_version)
        else:
            if req.pause_version is None:
                raise ValueError("请提供当前问题的版本。")
            self._queue().resume(
                task_id,
                {"kind": "clarification", "answer": req.clarification},
                pause_version=req.pause_version,
            )
        return self.office_live()

    def office_wake_bot(self, bot_id: str) -> dict[str, Any]:
        from deepheart.scheduling.scheduler import TaskConflict

        card = self._registry().get(bot_id)
        if card.status != "active" or not card.is_readonly_role:
            raise ValueError("该 Bot 当前未启用或不支持定时巡航。")
        muse_store = MuseStore(self.state_dir)
        hbs = [h for h in muse_store.list_heartbeats(bot_id=bot_id) if h.get("enabled")]
        if not hbs:
            raise ValueError("该 Bot 尚未开启定时巡航，无法立即唤醒。")
        hbs.sort(key=lambda h: (1 if h.get("mode") == "autonomous" else 0, float(h.get("created_at") or 0)), reverse=True)
        hb = hbs[0]
        now_ts = time.time()
        muse_store.reschedule_next_run(hb["id"], now_ts - 1.0)
        resource_key = f"muse-heartbeat:{hb['id']}"
        queue = self._queue()
        already_active = any(
            t.resource_key == resource_key and t.status in {"queued", "running"}
            for t in queue.active_tasks()
        )
        if not already_active:
            try:
                queue.submit(
                    {
                        "kind": "muse_heartbeat",
                        "heartbeat_id": hb["id"],
                        "bot_id": hb["bot_id"],
                        "request": hb["prompt"],
                    },
                    task_id=f"hb-{hb['id']}-{int(now_ts * 1000)}",
                    pool="light",
                    priority=2,
                    resource_key=resource_key,
                )
            except TaskConflict:
                pass
        return self.office_live()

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

    @staticmethod
    def _generate_bot_id(name: str, existing_ids: set[str]) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        if slug and re.search(r"[a-z0-9]", slug):
            base = slug[:48].rstrip("-") or "bot"
            if base not in existing_ids:
                return base
            for index in range(2, 100):
                candidate = f"{base}-{index}"
                if candidate not in existing_ids:
                    return candidate
            return f"{base[:48].rstrip('-')}-{uuid4().hex[:6]}"
        while True:
            candidate = f"bot-{uuid4().hex[:8]}"
            if candidate not in existing_ids:
                return candidate

    @staticmethod
    def _default_system_prompt(name: str, duty: str) -> str:
        return (
            f"你是「{name}」，核心职责：{duty}。\n"
            "请围绕职责主动、准确、简洁地完成任务；遇到高风险或外部发声操作前按系统策略确认，"
            "完成后清晰汇报关键结论与下一步建议。"
        )

    def create_bot(self, req: CreateBotRequest) -> dict[str, Any]:
        clean_name = req.name.strip()
        clean_duty = req.duty.strip()
        if not clean_name or not clean_duty:
            raise ValueError("请填写 Bot 名称和职责描述。")
        registry = self._registry()
        raw_bot_id = (req.bot_id or "").strip()
        if raw_bot_id:
            final_bot_id = raw_bot_id
        else:
            existing_ids = {card.bot_id for card in registry.list_all()}
            final_bot_id = self._generate_bot_id(clean_name, existing_ids)
        raw_prompt = (req.system_prompt or "").strip()
        final_prompt = raw_prompt or self._default_system_prompt(clean_name, clean_duty)
        card = BotCard(
            bot_id=final_bot_id,
            name=clean_name,
            duty=clean_duty,
            system_prompt=final_prompt,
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
        if registered.is_readonly_role and (self.state_dir / "notifications.sqlite").is_file():
            Conversations(self.state_dir).grant_bot_on_enabled_endpoints(registered.bot_id)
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

    def delete_bot(self, bot_id: str) -> dict[str, Any]:
        from deepheart.runtime.errors import TaskNotFound
        from deepheart.scheduling.capability_grants import CapabilityGrants
        from deepheart.scheduling.scheduler import TaskConflict

        registry = self._registry()
        registry.get(bot_id)
        if registry.is_builtin(bot_id):
            raise PermissionError(f"内置核心 Bot {bot_id!r} 不允许删除，可使用归档功能隐藏。")

        active_tasks = self._queue().active_tasks()
        matching_tasks = [
            task
            for task in active_tasks
            if isinstance(task.payload, dict) and task.payload.get("bot_id") == bot_id
        ]
        if any(task.status in {"queued", "running"} for task in matching_tasks):
            raise RegistryConflict("该 Bot 仍有排队或执行中的任务，请先取消或等待完成后再删除。")

        for task in matching_tasks:
            if task.status == "paused":
                try:
                    self._channels.cancel(task.task_id, operation_id=f"delete-bot:{bot_id}:{task.task_id}")
                except (TaskConflict, TaskNotFound, ValueError):
                    pass

        deleted_card = registry.delete(bot_id)
        cleaned = MuseStore(self.state_dir).purge_bot(bot_id)
        profile_removed = self._profiles.remove(bot_id)
        chat_endpoints_cleaned = (
            Conversations(self.state_dir).revoke_bot_from_all_endpoints(bot_id)
            if (self.state_dir / "notifications.sqlite").is_file()
            else 0
        )
        cap_grants = 0
        grants_db = CapabilityGrants(self.state_dir).db
        with grants_db.write() as conn:
            cap_grants = int(
                conn.execute("DELETE FROM capability_permissions WHERE bot_id = ?", (bot_id,)).rowcount or 0
            )
        return {
            "deleted": True,
            "bot_id": deleted_card.bot_id,
            "name": deleted_card.name,
            "cleaned": {
                **cleaned,
                "ui_profile": int(profile_removed),
                "capability_grants": cap_grants,
                "chat_endpoints": chat_endpoints_cleaned,
            },
        }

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
