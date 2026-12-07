"""Automatic expiry and obsolete/duplicate paused-approval cleanup."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from filelock import Timeout

from deepheart.capabilities.browser.browser import BrowserService
from deepheart.capabilities.mcp_accounts import digest
from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.runtime.contracts import authentication_needed
from deepheart.runtime.storage.checkpoints import RuntimeStoreProvider
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.scheduler import Task, queue_for
from .runtime_stores import SQLiteRuntimeStores

DEFAULT_INTERACTIVE_PAUSE_TTL_SECONDS = 7200.0
DEFAULT_APPROVAL_TTL_SECONDS = 86400.0
DEFAULT_MALFORMED_GRACE_SECONDS = 300.0

_INTERACTIVE_KINDS = frozenset(
    {
        "browser_login",
        "connection_authorization",
        "connection_identification",
        "clarification",
        "xiaohongshu_login",
        "browser_authentication",
        "browser_handoff",
    }
)


def _env_ttl(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value >= 0 else default
    except ValueError:
        return default


def pause_ttl_policy() -> dict[str, int]:
    """Return active auto-cancel TTL thresholds in seconds for UI display."""
    return {
        "interactive_ttl_seconds": int(
            _env_ttl("DEEPHEART_INTERACTIVE_PAUSE_TTL_SECONDS", DEFAULT_INTERACTIVE_PAUSE_TTL_SECONDS)
        ),
        "approval_ttl_seconds": int(
            _env_ttl("DEEPHEART_APPROVAL_TTL_SECONDS", DEFAULT_APPROVAL_TTL_SECONDS)
        ),
    }


_HEARTBEAT_MATCH_FIELDS = (
    "active_start_hour",
    "active_end_hour",
    "interval_minutes",
    "max_posts_per_day",
    "max_engagements_per_day",
    "min_post_cooldown_minutes",
)


def _heartbeat_matches_action(hb: dict[str, Any], action: dict[str, Any]) -> bool:
    for key in _HEARTBEAT_MATCH_FIELDS:
        val = action.get(key)
        if val is None:
            continue
        if int(hb.get(key) or 0) != int(val):
            return False
    return True


def _resolve_bot_id(payload: dict[str, Any]) -> str:
    kind = str(payload.get("kind") or "")
    if kind == "coding":
        return "coder"
    bot = payload.get("bot_id")
    return str(bot).strip() if isinstance(bot, str) and bot.strip() else "analyst"


def _superseded_sub_key(pause_kind: str, detail: dict[str, Any], action: dict[str, Any]) -> str:
    if pause_kind == "browser_login":
        return str(detail.get("session_name") or detail.get("url") or "")
    if pause_kind in {"connection_authorization", "connection_identification"}:
        plan = detail.get("plan") if isinstance(detail.get("plan"), dict) else {}
        return str(plan.get("provider") or detail.get("connector") or "")
    if pause_kind == "approval_required":
        ak = str(action.get("kind") or "")
        if ak == "enable_heartbeat":
            return str(action.get("mode") or "chat")
        if ak == "continue_unlimited":
            return str(action.get("task") or "")
        if ak in {"enable_capability", "grant_capability"}:
            reg = action.get("registry") if isinstance(action.get("registry"), dict) else {}
            return str(reg.get("id") or action.get("name") or "")
        if ak == "create_specialist":
            recipient = action.get("recipient") if isinstance(action.get("recipient"), dict) else {}
            return str(recipient.get("bot_id") or "")
        return str(action.get("name") or action.get("service") or "")
    return ""


def _cleanup_browser_job(state_dir: Path, task: Task) -> None:
    detail = task.pause_detail if isinstance(task.pause_detail, dict) else {}
    if detail.get("kind") not in {"browser_authentication", "browser_handoff"}:
        return
    payload = task.payload if isinstance(task.payload, dict) else {}
    browser_task_id = payload.get("browser_task_id")
    if not isinstance(browser_task_id, str) or not browser_task_id:
        return
    try:
        service = BrowserService.from_environment(state_dir)
        snapshot = service.status(browser_task_id)
        if snapshot.get("status") in {"awaiting_operator", "interrupted"} or authentication_needed(snapshot):
            service.cancel(snapshot["task_id"], snapshot["version"], queue_owner=task.task_id)
    except (Timeout, OSError, ValueError, KeyError):
        pass


def sweep_paused_tasks(
    state_dir: Path,
    *,
    stores: RuntimeStoreProvider | None = None,
    now: float | None = None,
    approval_ttl_seconds: float | None = None,
    interactive_ttl_seconds: float | None = None,
    malformed_grace_seconds: float = DEFAULT_MALFORMED_GRACE_SECONDS,
) -> list[dict[str, str]]:
    """Auto-cancel expired, malformed, inactive, already-satisfied, or superseded paused tasks."""
    provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
    queue = queue_for(state_dir, stores=provider)
    paused_items = queue.paused_tasks_with_timestamps()
    if not paused_items:
        return []

    ts = time.time() if now is None else float(now)
    resolved_interactive_ttl = (
        interactive_ttl_seconds
        if interactive_ttl_seconds is not None
        else _env_ttl("DEEPHEART_INTERACTIVE_PAUSE_TTL_SECONDS", DEFAULT_INTERACTIVE_PAUSE_TTL_SECONDS)
    )
    resolved_approval_ttl = (
        approval_ttl_seconds
        if approval_ttl_seconds is not None
        else _env_ttl("DEEPHEART_APPROVAL_TTL_SECONDS", DEFAULT_APPROVAL_TTL_SECONDS)
    )

    cards = (
        {c.bot_id: c for c in provider.registry().list_all()}
        if provider.has_registry()
        else None
    )

    needs_muse = False
    needs_caps = False
    for task, _ in paused_items:
        detail = task.pause_detail if isinstance(task.pause_detail, dict) else {}
        if detail.get("kind") == "approval_required" and isinstance(detail.get("action"), dict):
            ak = detail["action"].get("kind")
            if ak == "enable_heartbeat":
                needs_muse = True
            elif ak in {"enable_capability", "grant_capability"}:
                needs_caps = True

    active_heartbeats: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if needs_muse and (state_dir / "muse.sqlite").is_file():
        for hb in MuseStore(state_dir).list_heartbeats():
            if hb.get("enabled"):
                active_heartbeats.setdefault((str(hb.get("bot_id") or ""), str(hb.get("mode") or "chat")), []).append(hb)

    cap_entries: dict[tuple[str, str], dict[str, Any]] = {}
    if needs_caps:
        for entry in CapabilityRegistry(state_dir).inventory()["entries"]:
            cap_entries[(str(entry["id"]), str(entry["version"]))] = entry

    decisions: list[tuple[Task, str]] = []
    survivors: list[tuple[Task, float, str, str, str, str, str]] = []

    for task, paused_at in paused_items:
        payload = task.payload if isinstance(task.payload, dict) else {}
        detail = task.pause_detail if isinstance(task.pause_detail, dict) else None
        pause_kind = str(detail.get("kind") or "") if detail is not None else ""
        action = detail.get("action") if detail is not None and isinstance(detail.get("action"), dict) else {}
        bot_id = _resolve_bot_id(payload)
        age = max(0.0, ts - paused_at)

        # Rule 1: Expired by TTL
        ttl = resolved_interactive_ttl if pause_kind in _INTERACTIVE_KINDS else resolved_approval_ttl
        if ttl > 0 and age >= ttl:
            decisions.append((task, "expired"))
            continue

        # Rule 2: Malformed / orphan pause detail (only after grace window)
        is_malformed = (
            detail is None
            or not pause_kind
            or (
                pause_kind == "approval_required"
                and not (isinstance(detail.get("action_sha256"), str) and isinstance(detail.get("action"), dict))
            )
        )
        if is_malformed:
            if age >= malformed_grace_seconds:
                decisions.append((task, "malformed_pause"))
            continue

        # Rule 3: Target bot removed or archived
        if cards is not None and (bot_id not in cards or cards[bot_id].status != "active"):
            decisions.append((task, "bot_inactive"))
            continue

        # Rule 4: Approval already satisfied or capability disabled
        if pause_kind == "approval_required" and action:
            ak = str(action.get("kind") or "")
            if ak == "enable_heartbeat":
                target_bot = str(action.get("bot_id") or bot_id).strip()
                target_mode = str(action.get("mode") or "chat").strip()
                if any(
                    _heartbeat_matches_action(hb, action)
                    for hb in active_heartbeats.get((target_bot, target_mode), ())
                ):
                    decisions.append((task, "already_satisfied"))
                    continue
            elif ak == "create_specialist":
                recipient = action.get("recipient") if isinstance(action.get("recipient"), dict) else {}
                target_bot = str(recipient.get("bot_id") or "").strip()
                if cards is not None and target_bot and target_bot in cards and cards[target_bot].status == "active":
                    decisions.append((task, "already_satisfied"))
                    continue
            elif ak in {"enable_capability", "grant_capability"}:
                ticket = action.get("registry") if isinstance(action.get("registry"), dict) else None
                if ticket is not None:
                    entry = cap_entries.get((str(ticket.get("id") or ""), str(ticket.get("version") or "")))
                    if entry is not None:
                        if entry.get("status") == "disabled":
                            decisions.append((task, "obsolete_capability"))
                            continue
                        if entry.get("status") == "registered" and any(
                            digest([g["bot_id"], g["binding"]]) == ticket.get("scope")
                            for g in entry.get("grants", ())
                        ):
                            decisions.append((task, "already_satisfied"))
                            continue

        source_channel = "chat" if payload.get("chat_context") else "web"
        action_kind = str(action.get("kind") or "")
        sub_key = _superseded_sub_key(pause_kind, detail, action)
        survivors.append((task, paused_at, bot_id, source_channel, pause_kind, action_kind, sub_key))

    # Rule 5: Keep only newest within duplicate groups
    groups: dict[tuple[str, str, str, str, str], list[tuple[Task, float]]] = {}
    for task, paused_at, bot_id, source_channel, pause_kind, action_kind, sub_key in survivors:
        groups.setdefault((bot_id, source_channel, pause_kind, action_kind, sub_key), []).append((task, paused_at))

    for group in groups.values():
        if len(group) <= 1:
            continue
        group.sort(key=lambda pair: (pair[1], pair[0].pause_version, pair[0].task_id), reverse=True)
        for older_task, _ in group[1:]:
            decisions.append((older_task, "superseded"))

    cancelled: list[dict[str, str]] = []
    for task, reason in decisions:
        updated = queue.auto_cancel_paused(
            task.task_id,
            expected_pause_version=task.pause_version,
            reason=reason,
        )
        if updated is not None:
            _cleanup_browser_job(state_dir, task)
            cancelled.append({"task_id": task.task_id, "reason": reason})

    return cancelled
