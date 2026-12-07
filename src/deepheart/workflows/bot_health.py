"""0-token Bot health watchdog, real session/grant probing, auto-heal, and boss escalation."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import threading
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from deepheart.capabilities.connections import ConnectionPlan, ImapConnector
from deepheart.capabilities.notifications import mail
from deepheart.capabilities.notifications.mail import ConnectionUnavailable
from deepheart.entrypoints.triggers import submit_bot_event
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.notifications import Notifications
from deepheart.scheduling.scheduler import Task, TaskConflict, queue_for
from deepheart.workflows.channel_probes import run_probe_once
from deepheart.workflows.runtime_stores import RuntimeStoreProvider, SQLiteRuntimeStores

_AUTH_MARKERS = (
    "401",
    "403",
    "unauthorized",
    "forbidden",
    "login",
    "cookie",
    "未登录",
    "登录",
    "未接受",
    "重新授权",
    "授权码",
    "扫码",
    "verify_code",
    "mailbox_identity_changed",
    "失效",
    "过期",
)
_ALERT_COOLDOWN_SECONDS = 6 * 3600
_MAIL_HEAL_COOLDOWN_SECONDS = 120
_PROBE_HEAL_COOLDOWN_SECONDS = 180
_GRANT_CHECK_INTERVAL_SECONDS = 900
_MAIL_STALE_SECONDS = 30 * 60
_HB_FAIL_WINDOW_SECONDS = 6 * 3600
_AUTH_PAUSE_KINDS = {"browser_login", "connection_authorization", "connection_identification"}

_LAST_GRANT_CHECK: dict[str, float] = {}
_ACTIVE_LOGIN_LOCK = threading.Lock()
_ACTIVE_LOGIN_WINDOWS: set[str] = set()

PLATFORM_LOGIN_CONFIG: dict[str, dict[str, Any]] = {
    "csdn": {
        "platform_label": "CSDN",
        "login_url": "https://passport.csdn.net/login",
        "verify_url": "https://mp.csdn.net/mp_blog/creation/editor",
        "session_name": "csdn-net",
        "supports_window": True,
        "supports_cookies": True,
        "supports_credentials": False,
        "supports_token": False,
        "supports_imap": False,
        "preferred_methods": ["window", "cookies"],
        "cli_binary": None,
        "cli_login_command": None,
        "cookie_hint": "CSDN 默认使用微信扫码 / 手机验证码 / APP 扫码登录（暂无官方 MCP/CLI），请优先点击「弹出本机浏览器登录」完成扫码或短信验证；粘贴 Cookie 需包含完整 HttpOnly 会话。",
    },
    "xiaohongshu": {
        "platform_label": "小红书",
        "login_url": "https://www.xiaohongshu.com",
        "verify_url": "https://www.xiaohongshu.com",
        "session_name": "xiaohongshu-com",
        "supports_window": True,
        "supports_cookies": True,
        "supports_credentials": False,
        "supports_token": False,
        "supports_imap": False,
        "preferred_methods": ["window", "cookies"],
        "cli_binary": None,
        "cli_login_command": None,
        "cookie_hint": "小红书主要使用扫码 / 验证码登录（暂无官方 MCP/CLI），推荐点击「弹出本机浏览器登录」扫码；也可从自己浏览器复制包含 web_session 的 Cookie 粘贴保存。",
    },
    "liepin": {
        "platform_label": "猎聘",
        "login_url": "https://www.liepin.com",
        "verify_url": "https://www.liepin.com",
        "session_name": "liepin-com",
        "supports_window": True,
        "supports_cookies": True,
        "supports_credentials": False,
        "supports_token": False,
        "supports_imap": False,
        "preferred_methods": ["mcp", "window", "cookies"],
        "cli_binary": None,
        "cli_login_command": None,
        "cookie_hint": "猎聘优先使用官方 MCP 授权（https://www.liepin.com/mcp/auth ）；也可点击「弹出本机浏览器登录」扫码或粘贴包含 lt_auth / UniqueKey 的 Cookie。",
    },
    "github": {
        "platform_label": "GitHub",
        "login_url": "https://github.com/login",
        "verify_url": "https://github.com/settings/profile",
        "session_name": "github-com",
        "supports_window": True,
        "supports_cookies": True,
        "supports_credentials": False,
        "supports_token": True,
        "supports_imap": False,
        "preferred_methods": ["cli", "token", "window", "cookies"],
        "cli_binary": "gh",
        "cli_login_command": "gh auth login",
        "cookie_hint": "GitHub 优先使用官方 CLI（`gh auth login`）或填写 Personal Access Token（ghp_... / github_pat_...）；也可弹窗登录或粘贴包含 user_session 的 Cookie。",
    },
    "x": {
        "platform_label": "X / Twitter",
        "login_url": "https://x.com/i/flow/login",
        "verify_url": "https://x.com/home",
        "session_name": "x-com",
        "supports_window": True,
        "supports_cookies": True,
        "supports_credentials": True,
        "supports_token": False,
        "supports_imap": False,
        "preferred_methods": ["window", "cookies", "credentials"],
        "cli_binary": None,
        "cli_login_command": None,
        "cookie_hint": "可点击「弹出本机浏览器登录」，或复制同时包含 auth_token 和 ct0 的 Cookie 粘贴保存；注意仅点击右上角链接在外部浏览器登录不会同步 Cookie 到本机 Bot。",
    },
    "email": {
        "platform_label": "邮箱 (IMAP)",
        "login_url": "https://mail.qq.com",
        "verify_url": None,
        "session_name": "mail",
        "supports_window": False,
        "supports_cookies": False,
        "supports_credentials": False,
        "supports_token": False,
        "supports_imap": True,
        "preferred_methods": ["imap"],
        "cli_binary": None,
        "cli_login_command": None,
        "cookie_hint": "请输入邮箱地址和 IMAP 应用授权码（QQ/163 邮箱需在邮箱设置中开启 IMAP 并生成专用授权码，非登录密码）。",
    },
}


def expected_auth_cookie_rule(
    *,
    url: str = "",
    session_name: str = "",
    platform: str | None = None,
) -> dict[str, Any] | None:
    """Return domain/cookie-name verification rule for known sites (never values)."""
    plat = (platform or "").strip().lower() or _infer_platform_from_url_or_session(url, session_name)
    rule = _PLATFORM_COOKIE_RULES.get(plat or "")
    if not rule:
        return None
    domains, auth_names, req_all = rule
    return {
        "domains": list(domains),
        "names": sorted(auth_names),
        "require_all": bool(req_all),
    }


def _infer_platform_from_url_or_session(url: str = "", session_name: str = "") -> str | None:
    host = (urlparse(url).hostname or "").lower() if url else ""
    sess = session_name.strip().lower()
    combined = f"{host} {sess}".strip()
    if not combined:
        return None
    if "csdn" in combined:
        return "csdn"
    if "xiaohongshu" in combined or "xhslink" in combined:
        return "xiaohongshu"
    if "liepin" in combined:
        return "liepin"
    if "github" in combined:
        return "github"
    if "zhihu" in combined:
        return "zhihu"
    if host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} or host.endswith((".x.com", ".twitter.com")) or sess in {"x", "x-com", "twitter", "twitter-com"}:
        return "x"
    if sess in {"mail", "email"} or "mail." in host:
        return "email"
    return None


def _is_cli_authenticated(platform: str) -> bool:
    if platform == "github":
        if not shutil.which("gh"):
            return False
        hosts_file = Path.home() / ".config" / "gh" / "hosts.yml"
        try:
            if not hosts_file.is_file():
                return False
            content = hosts_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        return "oauth_token:" in content or "user:" in content
    return False


def detect_platform_auth_options(
    state_dir: Path | None = None,
    *,
    url: str = "",
    session_name: str = "",
    platform: str | None = None,
) -> dict[str, Any]:
    """Detect MCP, CLI, credential, and browser login capabilities for a site or platform."""
    plat = (platform or "").strip().lower() or _infer_platform_from_url_or_session(url, session_name)
    cfg = PLATFORM_LOGIN_CONFIG.get(plat or "")

    mcp_info: dict[str, Any] | None = None
    try:
        from deepheart.capabilities.discovery import PUBLISHERS, publishers

        sources = publishers(state_dir) if state_dir is not None else dict(PUBLISHERS)
    except Exception:  # noqa: BLE001
        sources = {}

    if plat:
        for pub_name, spec in sources.items():
            aliases = {str(a).lower() for a in spec.get("aliases", ())}
            if plat == pub_name or plat in aliases:
                sess = spec.get("session") if isinstance(spec.get("session"), dict) else None
                if sess or spec.get("tools") or spec.get("write_tools") or spec.get("endpoint"):
                    mcp_info = {
                        "provider": pub_name,
                        "name": str((sess or {}).get("name") or pub_name),
                        "authorization_url": str((sess or {}).get("authorization_url") or spec.get("source") or ""),
                        "source": str(spec.get("source") or ""),
                    }
                break

    cli_info: dict[str, Any] | None = None
    cli_binary = str(cfg.get("cli_binary") or "") if cfg else ""
    cli_login_cmd = str(cfg.get("cli_login_command") or "") if cfg else ""
    if cli_binary and cli_login_cmd:
        cli_info = {
            "binary": cli_binary,
            "installed": bool(shutil.which(cli_binary)),
            "login_command": cli_login_cmd,
            "authenticated": _is_cli_authenticated(plat or ""),
        }

    supports_credentials = bool(cfg.get("supports_credentials", True)) if cfg else True
    supports_window = bool(cfg.get("supports_window", True)) if cfg else True
    supports_cookies = bool(cfg.get("supports_cookies", True)) if cfg else True
    preferred_methods = list(cfg.get("preferred_methods") or []) if cfg else ["window", "cookies", "credentials"]

    if not supports_window and supports_cookies:
        default_mode = "cookies"
    elif plat in PLATFORM_LOGIN_CONFIG or not supports_credentials:
        default_mode = "window"
    else:
        default_mode = "window"

    platform_label = str(cfg["platform_label"]) if cfg else (plat or (urlparse(url).hostname or session_name or "目标站点"))

    hints: list[str] = []
    if mcp_info:
        auth_url = mcp_info.get("authorization_url") or mcp_info.get("source")
        hints.append(
            f"检测到官方 MCP 通道（{mcp_info['name']}），建议优先前往 {auth_url} 完成授权。"
            if auth_url
            else f"检测到官方 MCP 通道（{mcp_info['name']}），建议优先使用官方 MCP 授权。"
        )
    if cli_info:
        if cli_info["authenticated"]:
            hints.append(f"检测到本机官方 CLI（{cli_info['binary']}）已登录；若仍需浏览器会话，可使用「本机弹窗登录」。")
        elif cli_info["installed"]:
            hints.append(f"检测到本机已安装官方 CLI（{cli_info['binary']}），建议优先在终端执行 `{cli_info['login_command']}` 完成登录。")
        else:
            hints.append(f"该平台支持官方 CLI（`{cli_info['login_command']}`）或访问令牌授权，也支持弹窗登录。")
    if cfg and cfg.get("cookie_hint"):
        if not mcp_info and not cli_info:
            hints.append(str(cfg["cookie_hint"]))
    elif not hints:
        hints.append("推荐优先使用「本机弹窗登录」（支持扫码、手机验证码或两步验证）；如站点支持传统表单也可粘贴 Cookie。")

    return {
        "platform": plat,
        "platform_label": platform_label,
        "default_mode": default_mode,
        "supports_credentials": supports_credentials,
        "supports_window": supports_window,
        "supports_cookies": supports_cookies,
        "preferred_methods": preferred_methods,
        "mcp_info": mcp_info,
        "cli_info": cli_info,
        "login_hint": " ".join(hints),
    }

_PLATFORM_LABELS: dict[str, str] = {
    "csdn": "CSDN",
    "xiaohongshu": "小红书",
    "liepin": "猎聘",
    "github": "GitHub",
    "x": "X / Twitter",
    "email": "邮箱 (IMAP)",
}

# Only domain + cookie name + expiry are ever read (never cookie values)
_PLATFORM_COOKIE_RULES: dict[str, tuple[tuple[str, ...], frozenset[str], bool]] = {
    "csdn": (("csdn.net",), frozenset({"usertoken", "username"}), False),
    "xiaohongshu": (("xiaohongshu.com",), frozenset({"web_session"}), False),
    "liepin": (("liepin.com",), frozenset({"lt_auth", "uniquekey", "user_id"}), False),
    "github": (("github.com",), frozenset({"user_session", "__host-user_session_same_site"}), False),
    # X requires BOTH auth_token and ct0 valid in the same browser profile
    "x": (("x.com", "twitter.com"), frozenset({"auth_token", "ct0"}), True),
}


_QUOTA_ERROR_RE = re.compile(
    r"(?i)(?:AcpQuotaError|quota_exhausted|individual\s+quota\s+reached|quota\s+(?:exceeded|reached|exhausted|limit)|insufficient_quota|usage\s+limit|rate\s+limit\s+exceeded)|模型额度已用尽|配额已用尽|额度已用尽|余额不足"
)
_ACP_MODEL_ERROR_RE = re.compile(
    r"(?i)(?:AcpQuotaError|AcpError|AcpTurnTimeout|AcpExecutionError|AcpBlockedError|ACP\s+output|BudgetLimit|ModelUnavailable|quota_exhausted|individual\s+quota\s+reached|quota\s+(?:exceeded|reached|exhausted|limit)|insufficient_quota|usage\s+limit|rate\s+limit\s+exceeded)|模型额度已用尽|模型回复超时|模型本次未能生成有效|配额已用尽|额度已用尽|余额不足"
)


def _is_auth_failure(text: str | None) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _AUTH_MARKERS)


def _is_quota_failure(text: str | None) -> bool:
    if not text:
        return False
    return bool(_QUOTA_ERROR_RE.search(text))


def _is_acp_or_model_failure(text: str | None) -> bool:
    if not text:
        return False
    return bool(_ACP_MODEL_ERROR_RE.search(text))


def _parse_iso_timestamp(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _latest_acp_verified_at(state_dir: Path) -> float | None:
    cfg_path = state_dir / "acp_config.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    latest: float | None = None
    for agent in data.get("agents") or ():
        if not isinstance(agent, dict):
            continue
        auth = agent.get("authorization")
        if not isinstance(auth, dict) or auth.get("status") != "authorized":
            continue
        for key in ("verified_at", "authorized_at"):
            ts = _parse_iso_timestamp(auth.get(key))
            if ts is not None and (latest is None or ts > latest):
                latest = ts
    return latest


def resolve_acp_recovered_incidents(
    state_dir: Path,
    *,
    bot_ids: Sequence[str] | None = None,
    now: float | None = None,
) -> int:
    """Resolve open ACP/model/quota incidents after ACP authorization or probe succeeds."""
    if not (state_dir / "muse.sqlite").is_file():
        return 0
    ts = time.time() if now is None else float(now)
    allowed = {b.strip() for b in bot_ids if b and b.strip()} if bot_ids is not None else None
    muse_store = MuseStore(state_dir)
    resolved_count = 0
    recovered_bots: set[str] = set()
    for inc in muse_store.list_health_incidents(include_resolved=False, limit=200):
        bid = str(inc.get("bot_id") or "")
        if allowed is not None and bid not in allowed:
            continue
        err_code = str(inc.get("error_code") or "")
        src_kind = str(inc.get("source_kind") or "")
        summary = str(inc.get("summary") or "")
        is_acp_inc = (
            err_code == "quota_exhausted"
            or (
                src_kind in {"heartbeat", "recent_task"}
                and (_is_quota_failure(summary) or _is_acp_or_model_failure(summary))
            )
        )
        if not is_acp_inc:
            continue
        if muse_store.resolve_health_incident(str(inc["incident_key"]), now=ts) is not None:
            resolved_count += 1
            if bid:
                recovered_bots.add(bid)

    for hb in muse_store.list_heartbeats():
        bid = str(hb.get("bot_id") or "")
        if not bid or (allowed is not None and bid not in allowed) or not hb.get("enabled"):
            continue
        last_status = str(hb.get("last_status") or "")
        last_sum = str(hb.get("last_summary") or "")
        last_run = float(hb.get("last_run_at") or 0.0)
        is_acp_hb = last_status in {"failed", "timeout"} and (
            _is_quota_failure(last_sum) or _is_acp_or_model_failure(last_sum)
        )
        if not is_acp_hb and bid not in recovered_bots:
            continue
        recent_acts = muse_store.recent_activities(bid, limit=3)
        already_ok = any(
            act.get("status") == "ok"
            and act.get("action_type") == "health_ok"
            and float(act.get("created_at") or 0.0) >= last_run
            for act in recent_acts
        )
        if not already_ok:
            muse_store.log_activity(
                bid,
                heartbeat_id=str(hb.get("id") or "") or None,
                action_type="health_ok",
                goal="ACP 验证通过",
                status="ok",
                summary="ACP 授权/握手验证已通过，历史模型异常已恢复。",
                now=ts,
            )
    return resolved_count


def _safe_summary(text: Any, limit: int = 240) -> str:
    raw = str(text or "").strip().replace("\r", " ").replace("\n", " ")
    while "  " in raw:
        raw = raw.replace("  ", " ")
    return raw[:limit]


def _find_boss_binding(state_dir: Path, muse_store: MuseStore) -> str | None:
    db_path = state_dir / "notifications.sqlite"
    if not db_path.is_file():
        return None
    notif = Notifications(state_dir)
    with notif.db.connect() as con:
        row = con.execute(
            """
            SELECT b.id
            FROM chat_endpoints e
            JOIN bindings b ON b.id = e.binding
            WHERE e.enabled = 1 AND length(b.sealed) > 0
            ORDER BY CASE b.channel WHEN 'qq' THEN 0 WHEN 'weixin' THEN 1 ELSE 2 END, b.id
            LIMIT 1
            """
        ).fetchone()
        if row is not None:
            return str(row["id"])

        for hb in sorted(
            muse_store.list_heartbeats(),
            key=lambda item: (0 if item.get("channel") == "qq" else 1, -int(bool(item.get("enabled")))),
        ):
            binding = str(hb.get("binding") or "").strip()
            if not binding:
                continue
            found = con.execute(
                "SELECT id FROM bindings WHERE id = ? AND length(sealed) > 0",
                (binding,),
            ).fetchone()
            if found is not None:
                return str(found["id"])
    return None


def _is_alert_due(incident: dict[str, Any], now: float) -> bool:
    if incident.get("status") != "needs_boss":
        return False
    last_notified = incident.get("last_notified_at")
    return last_notified is None or (now - float(last_notified)) >= _ALERT_COOLDOWN_SECONDS


def _flush_boss_alerts(
    state_dir: Path,
    muse_store: MuseStore,
    *,
    candidates: list[dict[str, Any]],
    bot_names: dict[str, str],
    now: float,
) -> int:
    """Send 1 single-bot or consolidated multi-bot proactive QQ alert for due needs_boss incidents."""
    due: dict[str, dict[str, Any]] = {}
    for inc in candidates:
        key = str(inc["incident_key"])
        fresh = muse_store.get_health_incident(key) or inc
        if _is_alert_due(fresh, now):
            due[key] = fresh
    if not due:
        return 0

    binding = _find_boss_binding(state_dir, muse_store)
    if not binding:
        return 0

    items = list(due.values())
    if len(items) == 1:
        inc = items[0]
        bot_name = bot_names.get(str(inc["bot_id"]), str(inc["bot_id"]))
        hint = f"\n建议处理：{inc['recovery_hint']}" if inc.get("recovery_hint") else ""
        text = f"【员工生病告警 · {bot_name}】{inc['summary']}{hint}"
    else:
        lines = [f"【办公室体检告警 · 共 {len(items)} 项异常需要老板处理】"]
        for inc in items[:8]:
            bot_name = bot_names.get(str(inc["bot_id"]), str(inc["bot_id"]))
            hint = f"（{inc['recovery_hint']}）" if inc.get("recovery_hint") else ""
            lines.append(f"- {bot_name}：{inc['summary']}{hint}")
        if len(items) > 8:
            lines.append(f"另有 {len(items) - 8} 项异常，请打开办公室看板「全员体检」查看。")
        text = "\n".join(lines)

    lead_inc = items[0]
    try:
        Notifications(state_dir).enqueue_proactive(
            f"health:{lead_inc['incident_key']}",
            binding,
            text,
            uid=int(lead_inc.get("notified_count") or 0) + 1,
        )
    except (ValueError, sqlite3.Error, OSError):
        return 0

    for inc in items:
        key = str(inc["incident_key"])
        muse_store.mark_health_notified(key, now=now)
        muse_store.log_activity(
            str(inc["bot_id"]),
            heartbeat_id=None,
            action_type="health_alert",
            goal=f"健康告警 ({inc['source_kind']})",
            status="needs_user",
            summary=f"已呼叫老板：{inc['summary']}",
            now=now,
        )
    return len(items)


def _notify_recovery(
    state_dir: Path,
    muse_store: MuseStore,
    *,
    prev_incident: dict[str, Any] | None,
    bot_name: str,
    summary: str,
    now: float,
) -> bool:
    if prev_incident is None:
        return False
    muse_store.log_activity(
        str(prev_incident["bot_id"]),
        heartbeat_id=None,
        action_type="health_ok",
        goal=f"健康恢复 ({prev_incident['source_kind']})",
        status="ok",
        summary=summary,
        now=now,
    )
    if int(prev_incident.get("notified_count") or 0) <= 0:
        return False
    binding = _find_boss_binding(state_dir, muse_store)
    if not binding:
        return False
    try:
        Notifications(state_dir).enqueue_proactive(
            f"health:{prev_incident['incident_key']}",
            binding,
            f"【已康复 · {bot_name}】{summary}",
            uid=int(prev_incident.get("notified_count") or 0) + 1000,
        )
        return True
    except (ValueError, sqlite3.Error, OSError):
        return False


def _sweep_mail_health(
    state_dir: Path,
    muse_store: MuseStore,
    *,
    bot_names: dict[str, str],
    bot_id: str | None,
    active_probe: bool,
    pending_alerts: list[dict[str, Any]],
    now: float,
) -> tuple[int, int]:
    """Check subscribed inboxes, auto-heal transient IMAP faults, queue persistent/auth alerts."""
    if not (state_dir / "notifications.sqlite").is_file():
        return (0, 0)
    healed = resolved = 0
    notif = Notifications(state_dir)

    with notif.db.connect() as con:
        inactive_rows = [
            dict(r)
            for r in con.execute(
                """
                SELECT * FROM subscriptions
                WHERE active = 0 AND coalesce(error, '') NOT IN ('', 'stopped', 'replaced')
                """
            ).fetchall()
        ]
    for sub in inactive_rows:
        s_bot = str(sub["bot"])
        if bot_id and s_bot != bot_id:
            continue
        key = f"mail:{sub['id']}"
        err = str(sub.get("error") or "inactive")
        summary = (
            f"{sub['provider']} 邮箱订阅已停用（收件箱标识变更）"
            if err == "mailbox_identity_changed"
            else f"{sub['provider']} 邮箱订阅异常停用：{err}"
        )
        incident = muse_store.record_health_failure(
            key,
            bot_id=s_bot,
            source_kind="mail_subscription",
            source_id=str(sub["id"]),
            error_code="imap_subscription_inactive",
            summary=summary,
            recovery_hint="请在网页授权页或 QQ 私聊重新绑定该邮箱通知订阅。",
            max_heal_attempts=0,
            now=now,
        )
        pending_alerts.append(incident)

    for sub in notif.subscriptions():
        s_bot = str(sub["bot"])
        if bot_id and s_bot != bot_id:
            continue
        key = f"mail:{sub['id']}"
        existing = muse_store.get_health_incident(key)
        checked = float(sub["checked"]) if sub.get("checked") is not None else None
        is_stale = checked is not None and (now - checked) > _MAIL_STALE_SECONDS
        has_error = bool(sub.get("error"))
        if not has_error and not is_stale and not active_probe:
            prev = muse_store.resolve_health_incident(key, summary=f"{sub['provider']} 邮箱查信恢复正常", now=now)
            if prev is not None:
                resolved += 1
                _notify_recovery(
                    state_dir,
                    muse_store,
                    prev_incident=prev,
                    bot_name=bot_names.get(s_bot, s_bot),
                    summary=f"{sub['provider']} 收件箱扫描已恢复正常。",
                    now=now,
                )
            continue

        if has_error or is_stale:
            err_msg = (
                f"{sub['provider']} 邮箱查信长时间未更新"
                if is_stale and not has_error
                else f"{sub['provider']} 邮箱查信失败（{sub['error']}）"
            )
            existing = muse_store.record_health_failure(
                key,
                bot_id=s_bot,
                source_kind="mail_subscription",
                source_id=str(sub["id"]),
                error_code="imap_read_failed",
                summary=err_msg,
                recovery_hint="请检查邮箱 IMAP 服务、应用授权码或网络代理连接。",
                max_heal_attempts=2,
                now=now,
            )

        last_heal = existing.get("last_heal_at") if existing else None
        can_try_heal = active_probe or (
            existing is not None
            and existing["status"] == "healing"
            and int(existing["heal_attempts"]) < int(existing["max_heal_attempts"])
            and (last_heal is None or (now - float(last_heal)) >= _MAIL_HEAL_COOLDOWN_SECONDS)
        )
        if not can_try_heal:
            if existing is not None and existing["status"] == "needs_boss":
                pending_alerts.append(existing)
            continue

        try:
            validity, uids = mail.changes(state_dir, sub)
            notif.commit_page(sub, validity, uids)
            prev = muse_store.resolve_health_incident(key, summary=f"{sub['provider']} 邮箱自动复检恢复正常", now=now)
            if prev is not None:
                healed += 1
                resolved += 1
                _notify_recovery(
                    state_dir,
                    muse_store,
                    prev_incident=prev,
                    bot_name=bot_names.get(s_bot, s_bot),
                    summary=f"{sub['provider']} 邮箱收信重连成功，已自动恢复。",
                    now=now,
                )
        except (ConnectionUnavailable, ValueError, OSError) as exc:
            notif.read_failed(sub, now)
            detail = _safe_summary(exc) or "IMAP 连接/认证失败"
            auth_err = _is_auth_failure(detail)
            incident = muse_store.record_health_failure(
                key,
                bot_id=s_bot,
                source_kind="mail_subscription",
                source_id=str(sub["id"]),
                error_code="imap_auth_failed" if auth_err else "imap_read_failed",
                summary=f"{sub['provider']} 邮箱异常：{detail}",
                recovery_hint="请重新核对或授权该邮箱的 IMAP 应用授权码。",
                max_heal_attempts=0 if auth_err else 2,
                now=now,
            )
            if not auth_err:
                next_status = "needs_boss" if int(incident["heal_attempts"]) + 1 >= int(incident["max_heal_attempts"]) else "healing"
                updated = muse_store.mark_health_heal_attempted(
                    key,
                    status=next_status,
                    summary=f"{sub['provider']} 邮箱第 {int(incident['heal_attempts']) + 1} 次自动重连失败：{detail}",
                    now=now,
                )
                if updated is not None:
                    incident = updated
                muse_store.log_activity(
                    s_bot,
                    heartbeat_id=None,
                    action_type="health_heal",
                    goal=f"邮箱自检修复 ({sub['provider']})",
                    status="failed",
                    summary=incident["summary"],
                    now=now,
                )
            if incident["status"] == "needs_boss":
                pending_alerts.append(incident)

    return (healed, resolved)


def _sweep_connection_grants_health(
    state_dir: Path,
    muse_store: MuseStore,
    *,
    stores: RuntimeStoreProvider | None,
    bot_names: dict[str, str],
    bot_id: str | None,
    active_probe: bool,
    pending_alerts: list[dict[str, Any]],
    now: float,
) -> tuple[int, int]:
    """Actively test encrypted connection_grants / connection_accounts (IMAP login, GitHub API) without leaking secrets."""
    if not (state_dir / "queue.sqlite").is_file() or not (state_dir / "connection-grants.key").is_file():
        return (0, 0)
    healed = resolved = 0
    queue = queue_for(state_dir, stores=stores)
    cipher = GrantCipher(state_dir)

    grants: list[tuple[str, str, str, str, str | None, bytes]] = []
    with queue._db.connect() as conn:  # noqa: SLF001
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='connection_grants'").fetchone():
            for row in conn.execute("SELECT bot_id, connector, provider, account, ciphertext FROM connection_grants").fetchall():
                grants.append((str(row["bot_id"]), str(row["connector"]), str(row["provider"]), str(row["account"]), None, row["ciphertext"]))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='connection_accounts'").fetchone():
            for row in conn.execute("SELECT binding, bot_id, connector, provider, account, ciphertext FROM connection_accounts").fetchall():
                grants.append((str(row["bot_id"]), str(row["connector"]), str(row["provider"]), str(row["account"]), str(row["binding"]), row["ciphertext"]))

    imap = ImapConnector()
    for g_bot, connector, provider, account_key, binding, ct in grants:
        if g_bot not in bot_names or (bot_id and g_bot != bot_id):
            continue
        inc_key = f"conn:{g_bot}:{connector}:{provider}"
        cache_key = f"{state_dir}:{inc_key}:{account_key}"
        existing = muse_store.get_health_incident(inc_key)
        last_checked = _LAST_GRANT_CHECK.get(cache_key)
        if not active_probe and existing is None and last_checked is not None and (now - last_checked) < _GRANT_CHECK_INTERVAL_SECONDS:
            continue
        if not active_probe and existing is not None and existing["status"] == "needs_boss" and last_checked is not None and (now - last_checked) < _GRANT_CHECK_INTERVAL_SECONDS:
            pending_alerts.append(existing)
            continue
        if not active_probe and existing is not None and existing["status"] == "healing":
            last_heal = existing.get("last_heal_at")
            if last_heal is not None and (now - float(last_heal)) < _MAIL_HEAL_COOLDOWN_SECONDS:
                continue

        _LAST_GRANT_CHECK[cache_key] = now
        try:
            vals = (
                cipher.open_account(g_bot, connector, provider, binding, account_key, ct)
                if binding is not None
                else cipher.open(g_bot, connector, provider, account_key, ct)
            )
            if connector == "imap":
                endpoint, acct, secret = vals
                plan = ConnectionPlan(provider, endpoint, "只读收件箱")
                with imap._inbox(plan, acct, secret):  # noqa: SLF001
                    pass
            elif connector == "github":
                token = str(vals[0] if isinstance(vals, list) and vals else "")
                resp = httpx.get(
                    "https://api.github.com/user",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                    timeout=8.0,
                )
                if resp.status_code in {401, 403}:
                    raise ConnectionUnavailable("GitHub 授权 Token 已失效或权限不足（HTTP " + str(resp.status_code) + "）。")
                if resp.status_code >= 400:
                    raise OSError(f"GitHub API 返回 HTTP {resp.status_code}")

            prev = muse_store.resolve_health_incident(inc_key, summary=f"{connector}/{provider} 连接授权校验通过", now=now)
            if prev is not None:
                healed += 1
                resolved += 1
                _notify_recovery(
                    state_dir,
                    muse_store,
                    prev_incident=prev,
                    bot_name=bot_names.get(g_bot, g_bot),
                    summary=f"{provider} ({connector}) 连接已恢复正常。",
                    now=now,
                )
        except Exception as exc:  # noqa: BLE001
            detail = _safe_summary(exc) or f"{connector}/{provider} 连接异常"
            auth_err = _is_auth_failure(detail) or "InvalidToken" in type(exc).__name__
            incident = muse_store.record_health_failure(
                inc_key,
                bot_id=g_bot,
                source_kind="connection_grant",
                source_id=f"{connector}:{provider}",
                error_code="auth_expired" if auth_err else f"{connector}_connect_failed",
                summary=f"{provider} ({connector}) 异常：{detail}",
                recovery_hint="请在网页或私聊中重新验证该连接器账号授权。",
                max_heal_attempts=0 if auth_err else 2,
                now=now,
            )
            if not auth_err:
                next_status = "needs_boss" if int(incident["heal_attempts"]) + 1 >= int(incident["max_heal_attempts"]) else "healing"
                updated = muse_store.mark_health_heal_attempted(inc_key, status=next_status, now=now)
                if updated is not None:
                    incident = updated
            if incident["status"] == "needs_boss":
                pending_alerts.append(incident)

    return (healed, resolved)


def _find_cookie_db(profile_dir: Path) -> Path | None:
    for rel in ("Default/Cookies", "Cookies", "Default/Network/Cookies", "Network/Cookies"):
        cand = profile_dir / rel
        if cand.is_file():
            return cand
    return None


def _scan_browser_cookie_sessions(state_dir: Path, *, now: float) -> dict[str, str]:
    """Return {'csdn': 'valid'|'expired'|'missing', ...} from Chromium Cookie metadata ONLY (never values)."""
    now_chrome = (now + 11_644_473_600.0) * 1_000_000.0
    found_valid: set[str] = set()
    found_expired: set[str] = set()
    profile_dirs: list[Path] = []
    for base in (state_dir / "muse-browser-profiles", state_dir / "web" / "profiles"):
        if base.is_dir():
            profile_dirs.extend(p for p in base.iterdir() if p.is_dir())

    for pdir in profile_dirs:
        cpath = _find_cookie_db(pdir)
        if cpath is None:
            continue
        try:
            with sqlite3.connect(f"file:{cpath}?mode=ro", uri=True, timeout=2.0) as con:
                rows = con.execute("SELECT host_key, name, expires_utc FROM cookies").fetchall()
        except sqlite3.Error:
            continue

        # Track per-profile valid & expired auth cookie names per platform
        per_plat_valid: dict[str, set[str]] = {}
        per_plat_expired: dict[str, set[str]] = {}
        for host_key, name, expires_utc in rows:
            host = str(host_key or "").lstrip(".").lower()
            cname = str(name or "").lower()
            exp = float(expires_utc or 0)
            is_valid = exp == 0 or exp > now_chrome
            for plat, (domains, auth_names, _req_all) in _PLATFORM_COOKIE_RULES.items():
                if not any(dom in host for dom in domains):
                    continue
                if cname not in auth_names:
                    continue
                if is_valid:
                    per_plat_valid.setdefault(plat, set()).add(cname)
                else:
                    per_plat_expired.setdefault(plat, set()).add(cname)

        for plat, (_domains, auth_names, req_all) in _PLATFORM_COOKIE_RULES.items():
            valid_names = per_plat_valid.get(plat, set())
            expired_names = per_plat_expired.get(plat, set())
            if req_all:
                if auth_names <= valid_names:
                    found_valid.add(plat)
                elif expired_names:
                    found_expired.add(plat)
            else:
                if valid_names:
                    found_valid.add(plat)
                elif expired_names:
                    found_expired.add(plat)

    statuses: dict[str, str] = {}
    for plat in _PLATFORM_COOKIE_RULES:
        if plat in found_valid:
            statuses[plat] = "valid"
        elif plat in found_expired:
            statuses[plat] = "expired"
        else:
            statuses[plat] = "missing"
    return statuses


def _required_platforms_for_bot(
    state_dir: Path,
    *,
    bot_id: str,
    name: str,
    duty: str,
    heartbeat_prompts: list[str],
) -> list[str]:
    text = f"{bot_id} {name} {duty} {' '.join(heartbeat_prompts)}".lower()
    platforms: list[str] = []
    if "csdn" in text:
        platforms.append("csdn")
    if "xiaohongshu" in text or "小红书" in text:
        platforms.append("xiaohongshu")
    if "liepin" in text or "猎聘" in text:
        platforms.append("liepin")
    if "github" in text and bot_id not in {"coder", "reviewer"}:
        platforms.append("github")
    if "email" in text or "邮箱" in text:
        platforms.append("email")
    if (
        "twitter" in text
        or "x.com" in text
        or ("x " in text)
        or (bot_id == "dafeiyu" and (state_dir / "muse-projects" / "x-test-poster").is_dir())
    ):
        platforms.append("x")
    return platforms


def _infer_platform_from_pause_detail(detail: dict[str, Any]) -> str | None:
    if not isinstance(detail, dict):
        return None
    explicit = str(detail.get("platform") or "").strip().lower()
    if explicit:
        return explicit
    inferred = _infer_platform_from_url_or_session(
        str(detail.get("url") or ""),
        str(detail.get("session_name") or ""),
    )
    if inferred:
        return inferred
    plan = detail.get("plan")
    if isinstance(plan, dict):
        prov = str(plan.get("provider") or "").lower()
        for plat in PLATFORM_LOGIN_CONFIG:
            if plat in prov:
                return plat
        if "imap" in prov or "mail" in prov:
            return "email"
    summary = str(detail.get("summary") or "").lower()
    for key in ("csdn", "xiaohongshu", "liepin", "github", "x.com", "twitter"):
        if key in summary:
            return "x" if key in {"x.com", "twitter"} else key
    if "小红书" in summary:
        return "xiaohongshu"
    if "猎聘" in summary:
        return "liepin"
    return None


def _sweep_platform_account_health(
    state_dir: Path,
    muse_store: MuseStore,
    *,
    stores: RuntimeStoreProvider | None,
    bot_cards: list[Any],
    bot_id: str | None,
    pending_alerts: list[dict[str, Any]],
    now: float,
) -> int:
    """Verify whether each channel specialist has an active login session/grant/worker pool."""
    resolved = 0
    cookie_sessions = _scan_browser_cookie_sessions(state_dir, now=now)
    queue = queue_for(state_dir, stores=stores)

    active_auth_blocks: set[tuple[str, str]] = set()
    for task in queue.active_tasks():
        if task.status != "paused":
            continue
        payload = task.payload if isinstance(task.payload, dict) else {}
        t_bot = str(payload.get("bot_id") or "").strip()
        if not t_bot:
            continue
        detail = task.pause_detail if isinstance(task.pause_detail, dict) else {}
        pause_kind = str(detail.get("kind") or "")
        summary = _safe_summary(detail.get("summary") or "")
        if pause_kind in _AUTH_PAUSE_KINDS or _is_auth_failure(summary):
            inferred_plat = _infer_platform_from_pause_detail(detail)
            if inferred_plat:
                active_auth_blocks.add((t_bot, inferred_plat))

    # Collect per-bot & capability grants from queue.sqlite + active subscriptions from notifications.sqlite
    bot_grants: dict[str, set[str]] = {}
    with queue._db.connect() as conn:  # noqa: SLF001
        for tbl in ("connection_grants", "connection_accounts"):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                continue
            for row in conn.execute(f"SELECT bot_id, connector FROM {tbl}").fetchall():  # noqa: S608
                b = str(row["bot_id"])
                c = str(row["connector"])
                bot_grants.setdefault(b, set()).add(c)
                if c == "imap":
                    bot_grants[b].add("email")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_mcp_grants'").fetchone():
            for row in conn.execute("SELECT task_id FROM task_mcp_grants").fetchall():
                bot_grants.setdefault("__mcp__", set()).add(str(row["task_id"]))

    if (state_dir / "notifications.sqlite").is_file():
        with Notifications(state_dir).db.connect() as ncon:
            for row in ncon.execute("SELECT DISTINCT bot FROM subscriptions WHERE active = 1").fetchall():
                bot_grants.setdefault(str(row["bot"]), set()).add("email")

    hb_prompts_by_bot: dict[str, list[str]] = {}
    for hb in muse_store.list_heartbeats():
        if hb.get("enabled"):
            hb_prompts_by_bot.setdefault(str(hb["bot_id"]), []).append(str(hb.get("prompt") or ""))

    queue_workers = queue.queue_summary("")["workers"]
    bot_names = {c.bot_id: c.name for c in bot_cards}

    for card in bot_cards:
        bid = card.bot_id
        if bot_id and bid != bot_id:
            continue

        # Code/Review pool availability for coding/review bots
        if bid in {"coder", "reviewer"}:
            code_online = int((queue_workers.get("code") or {}).get("online") or 0)
            pool_key = f"pool:{bid}:code"
            if code_online <= 0:
                incident = muse_store.record_health_failure(
                    pool_key,
                    bot_id=bid,
                    source_kind="worker_pool",
                    source_id="code",
                    error_code="worker_pool_offline",
                    summary=f"{card.name} 所需的 code 执行 Worker 当前不在线，无法承接研发/审查任务",
                    recovery_hint="请检查并启动 deepheart-worker@code.service。",
                    max_heal_attempts=0,
                    now=now,
                )
                pending_alerts.append(incident)
            else:
                prev = muse_store.resolve_health_incident(pool_key, summary="code Worker 已上线恢复", now=now)
                if prev is not None:
                    resolved += 1
                    _notify_recovery(
                        state_dir,
                        muse_store,
                        prev_incident=prev,
                        bot_name=card.name,
                        summary="code 执行 Worker 已恢复在线。",
                        now=now,
                    )

        req_platforms = _required_platforms_for_bot(
            state_dir,
            bot_id=bid,
            name=card.name,
            duty=card.duty,
            heartbeat_prompts=hb_prompts_by_bot.get(bid, []),
        )
        grants_for_bot = bot_grants.get(bid, set())
        for plat in req_platforms:
            inc_key = f"account:{bid}:{plat}"
            plat_label = _PLATFORM_LABELS.get(plat, plat)
            has_grant = plat in grants_for_bot
            cookie_state = cookie_sessions.get(plat, "missing")
            has_cli = _is_cli_authenticated(plat)
            auth_blocked = (bid, plat) in active_auth_blocks

            if auth_blocked:
                # Keep incident open without duplicate alert (channel_auth already alerts) and block false recovery.
                muse_store.record_health_failure(
                    inc_key,
                    bot_id=bid,
                    source_kind="channel_account",
                    source_id=plat,
                    error_code="auth_expired",
                    summary=f"{plat_label} 仍存在待登录的阻塞任务，当前会话尚未通过站点校验",
                    recovery_hint=f"请先完成 {plat_label} 阻塞任务的账号登录 / 授权。",
                    max_heal_attempts=0,
                    now=now,
                )
                continue

            if has_grant or cookie_state == "valid" or has_cli:
                prev = muse_store.resolve_health_incident(
                    inc_key,
                    summary=f"{plat_label} 账号登录态已恢复有效",
                    now=now,
                )
                if prev is not None:
                    resolved += 1
                    _notify_recovery(
                        state_dir,
                        muse_store,
                        prev_incident=prev,
                        bot_name=card.name,
                        summary=f"{plat_label} 账号已登录恢复正常。",
                        now=now,
                    )
                continue

            if cookie_state == "expired":
                err_code = "account_session_expired"
                summary = f"{plat_label} 浏览器登录 Cookie 已过期，当前处于掉登录状态"
                hint = f"请重新登录 {plat_label} 账号（浏览器登录或补充授权凭据）。"
            elif plat == "email":
                err_code = "account_not_logged_in"
                summary = "尚未检测到可用的邮箱 IMAP 授权凭据或活跃收信订阅"
                hint = "请在私聊或授权页面绑定邮箱 IMAP 应用授权码。"
            elif plat == "github":
                err_code = "account_not_logged_in"
                summary = "未检测到已登录的 GitHub 账号会话（仅匿名 Cookie）或 API 授权 Token"
                hint = "如需执行发帖/提 PR/私信等登录态操作，请登录 GitHub 账号或配置 Token；若仅做公开检索可点「我修好了」忽略。"
            else:
                err_code = "account_not_logged_in"
                summary = f"未检测到 {plat_label} 的已登录账号会话或授权凭据，直接派单会触发登录拦截"
                hint = f"请先完成 {plat_label} 账号登录 / 授权后再派单。"

            incident = muse_store.record_health_failure(
                inc_key,
                bot_id=bid,
                source_kind="channel_account",
                source_id=plat,
                error_code=err_code,
                summary=summary,
                recovery_hint=hint,
                max_heal_attempts=0,
                now=now,
            )
            pending_alerts.append(incident)

    return resolved


def _sweep_probe_health(
    state_dir: Path,
    muse_store: MuseStore,
    *,
    stores: RuntimeStoreProvider | None,
    bot_names: dict[str, str],
    bot_id: str | None,
    active_probe: bool,
    pending_alerts: list[dict[str, Any]],
    now: float,
) -> tuple[int, int]:
    healed = resolved = 0
    for probe in muse_store.list_probes():
        p_id = str(probe["probe_id"])
        t_bot = str(probe["target_bot_id"])
        if bot_id and t_bot != bot_id:
            continue
        key = f"probe:{p_id}"
        if not probe.get("enabled"):
            if muse_store.resolve_health_incident(key, summary="探针已手动暂停，健康告警已清除", now=now) is not None:
                resolved += 1
            continue

        last_status = str(probe.get("last_status") or "")
        should_check = last_status == "error" or (active_probe and probe.get("kind") != "webhook")
        if not should_check:
            prev = muse_store.resolve_health_incident(key, summary=f"渠道探针 {probe['name']} 已恢复", now=now)
            if prev is not None:
                resolved += 1
                _notify_recovery(
                    state_dir,
                    muse_store,
                    prev_incident=prev,
                    bot_name=bot_names.get(t_bot, t_bot),
                    summary=f"渠道探针「{probe['name']}」已恢复正常监测。",
                    now=now,
                )
            continue

        existing = muse_store.get_health_incident(key)
        last_summary = _safe_summary(probe.get("last_summary") or "探针抓取异常")
        auth_err = _is_auth_failure(last_summary)
        if last_status == "error":
            existing = muse_store.record_health_failure(
                key,
                bot_id=t_bot,
                source_kind="channel_probe",
                source_id=p_id,
                error_code="probe_auth_failed" if auth_err else "probe_error",
                summary=f"探针「{probe['name']}」异常：{last_summary}",
                recovery_hint="请检查对应站点账号登录态、Cookie 或外部接口可达性。",
                max_heal_attempts=0 if auth_err else 2,
                now=now,
            )

        last_heal = existing.get("last_heal_at") if existing else None
        can_try_poll = probe.get("kind") != "webhook" and (
            active_probe
            or (
                existing is not None
                and existing["status"] == "healing"
                and int(existing["heal_attempts"]) < int(existing["max_heal_attempts"])
                and (last_heal is None or (now - float(last_heal)) >= _PROBE_HEAL_COOLDOWN_SECONDS)
            )
        )
        if can_try_poll:
            poll_res = run_probe_once(state_dir, probe, stores=stores, now=now)
            if poll_res.get("status") != "error":
                prev = muse_store.resolve_health_incident(
                    key,
                    summary=f"探针「{probe['name']}」自动重探成功（{poll_res.get('status')}）",
                    now=now,
                )
                if prev is not None:
                    healed += 1
                    resolved += 1
                    _notify_recovery(
                        state_dir,
                        muse_store,
                        prev_incident=prev,
                        bot_name=bot_names.get(t_bot, t_bot),
                        summary=f"渠道探针「{probe['name']}」复检成功，已恢复正常。",
                        now=now,
                    )
                continue

            err_summary = _safe_summary(poll_res.get("summary") or "复检仍然失败")
            auth_now = _is_auth_failure(err_summary)
            incident = muse_store.record_health_failure(
                key,
                bot_id=t_bot,
                source_kind="channel_probe",
                source_id=p_id,
                error_code="probe_auth_failed" if auth_now else "probe_error",
                summary=f"探针「{probe['name']}」异常：{err_summary}",
                recovery_hint="请检查该渠道账号登录态 / Cookie 或外部地址。",
                max_heal_attempts=0 if auth_now else 2,
                now=now,
            )
            if not auth_now:
                next_status = "needs_boss" if int(incident["heal_attempts"]) + 1 >= int(incident["max_heal_attempts"]) else "healing"
                updated = muse_store.mark_health_heal_attempted(
                    key,
                    status=next_status,
                    summary=f"探针「{probe['name']}」第 {int(incident['heal_attempts']) + 1} 次重探失败：{err_summary}",
                    now=now,
                )
                if updated is not None:
                    incident = updated
                muse_store.log_activity(
                    t_bot,
                    heartbeat_id=None,
                    action_type="health_heal",
                    goal=f"渠道探针复检 ({probe['name']})",
                    status="failed",
                    summary=incident["summary"],
                    now=now,
                )
            existing = incident

        if existing is not None and existing["status"] == "needs_boss":
            pending_alerts.append(existing)

    return (healed, resolved)


def _latest_bot_terminal_task(queue_db: Any, target_bot_id: str) -> tuple[str | None, str | None, float | None]:
    """Return (status, error_text, finished_ts) of the most recent terminal task for bot_id, if any."""
    with queue_db.connect() as conn:
        rows = conn.execute(
            """
            SELECT task_id, status, error
            FROM tasks
            WHERE status IN ('completed', 'failed')
              AND coalesce(json_extract(payload, '$.bot_id'), '') = ?
            ORDER BY rowid DESC
            LIMIT 1
            """,
            (target_bot_id,),
        ).fetchall()
        if not rows:
            return (None, None, None)
        row = rows[0]
        ev_row = conn.execute(
            "SELECT MAX(recorded_at) FROM task_events WHERE task_id = ?",
            (row["task_id"],),
        ).fetchone()
    finished_ts = _parse_iso_timestamp(ev_row[0]) if ev_row else None
    return (str(row["status"]), _safe_summary(row["error"]), finished_ts)


def _sweep_bot_runtime_health(
    state_dir: Path,
    muse_store: MuseStore,
    *,
    stores: RuntimeStoreProvider | None,
    bot_names: dict[str, str],
    bot_id: str | None,
    pending_alerts: list[dict[str, Any]],
    now: float,
) -> tuple[int, int]:
    healed = resolved = 0
    queue = queue_for(state_dir, stores=stores)
    active_tasks = queue.active_tasks()
    tasks_by_bot: dict[str, list[Task]] = {}
    for task in active_tasks:
        payload = task.payload if isinstance(task.payload, dict) else {}
        t_bot = str(payload.get("bot_id") or "").strip()
        if t_bot:
            tasks_by_bot.setdefault(t_bot, []).append(task)

    heartbeats_by_bot: dict[str, dict[str, Any]] = {}
    for hb in muse_store.list_heartbeats():
        bid = str(hb["bot_id"])
        existing = heartbeats_by_bot.get(bid)
        if existing is None or (int(bool(hb.get("enabled"))), float(hb.get("created_at") or 0)) > (
            int(bool(existing.get("enabled"))),
            float(existing.get("created_at") or 0),
        ):
            heartbeats_by_bot[bid] = hb

    open_by_bot = muse_store.open_incidents_by_bot()
    acp_verified_at = _latest_acp_verified_at(state_dir)

    for bid, name in bot_names.items():
        if bot_id and bid != bot_id:
            continue
        bot_tasks = tasks_by_bot.get(bid, [])
        is_busy = any(t.status in {"queued", "running"} for t in bot_tasks)

        active_auth_keys: set[str] = set()
        for task in bot_tasks:
            if task.status != "paused":
                continue
            detail = task.pause_detail if isinstance(task.pause_detail, dict) else {}
            pause_kind = str(detail.get("kind") or "")
            summary = _safe_summary(detail.get("summary") or "")
            if pause_kind in _AUTH_PAUSE_KINDS or _is_auth_failure(summary):
                key = f"auth:{bid}:{task.task_id}"
                active_auth_keys.add(key)
                incident = muse_store.record_health_failure(
                    key,
                    bot_id=bid,
                    source_kind="channel_auth",
                    source_id=task.task_id,
                    error_code="auth_expired",
                    summary=summary or f"{name} 需要老板重新登录或授权才能继续干活",
                    recovery_hint="请在办公室操作台或 QQ 授权卡片完成账号登录 / 授权。",
                    max_heal_attempts=0,
                    now=now,
                )
                pending_alerts.append(incident)

        for existing in open_by_bot.get(bid, []):
            if existing["source_kind"] == "channel_auth" and existing["incident_key"] not in active_auth_keys:
                prev = muse_store.resolve_health_incident(
                    str(existing["incident_key"]),
                    summary=f"{name} 账号授权/登录阻塞已解除",
                    now=now,
                )
                if prev is not None:
                    resolved += 1
                    _notify_recovery(
                        state_dir,
                        muse_store,
                        prev_incident=prev,
                        bot_name=name,
                        summary=f"{name} 已完成账号授权/登录，恢复正常工作。",
                        now=now,
                    )

        hb = heartbeats_by_bot.get(bid)
        hb_key = f"hb:{bid}"
        latest_status, latest_err, latest_task_ts = _latest_bot_terminal_task(queue._db, bid)  # noqa: SLF001
        raw_recent_acts = muse_store.recent_activities(bid, limit=12)
        meaningful_acts = [
            act
            for act in raw_recent_acts
            if act.get("action_type") not in {"health_heal", "health_ok", "rest"}
            and act.get("status") not in {"rest", "sleep", "healing"}
        ]
        latest_meaningful = meaningful_acts[0] if meaningful_acts else None
        latest_act_ok = bool(latest_meaningful and latest_meaningful.get("status") == "ok")

        if hb is not None and hb.get("enabled"):
            hb_status = str(hb.get("last_status") or "")
            hb_last_run = float(hb["last_run_at"]) if hb.get("last_run_at") is not None else None
            hb_recovered_by_act = bool(
                latest_act_ok
                and latest_meaningful is not None
                and (hb_last_run is None or float(latest_meaningful.get("created_at") or 0.0) > hb_last_run)
            )
            hb_bad = (
                hb_status in {"script_error", "timeout", "failed", "blocked_dlp"}
                and (hb_last_run is None or (now - hb_last_run) <= _HB_FAIL_WINDOW_SECONDS)
                and not hb_recovered_by_act
            )
            if hb_bad:
                summary = _safe_summary(hb.get("last_summary")) or f"{name} 巡航执行异常（{hb_status}）"
                quota_err = _is_quota_failure(summary)
                auth_err = (not quota_err) and _is_auth_failure(summary)
                hb_is_acp = quota_err or _is_acp_or_model_failure(summary)
                hb_acp_recovered = bool(
                    hb_is_acp
                    and acp_verified_at is not None
                    and hb_last_run is not None
                    and acp_verified_at > hb_last_run
                )
                existing_hb_inc = muse_store.get_health_incident(hb_key)
                already_resolved_same_hb = bool(
                    existing_hb_inc is not None
                    and existing_hb_inc["status"] == "resolved"
                    and (
                        existing_hb_inc.get("summary") == summary
                        or (hb_last_run is not None and float(existing_hb_inc.get("resolved_at") or 0.0) >= hb_last_run)
                    )
                )
                if hb_acp_recovered:
                    if muse_store.resolve_health_incident(hb_key, now=now) is not None:
                        resolved += 1
                elif not already_resolved_same_hb:
                    if quota_err:
                        hb_err_code = "quota_exhausted"
                        hb_hint = "当前模型额度已用尽，请等待额度重置或在控制台切换其他模型/账号。"
                    elif auth_err:
                        hb_err_code = "auth_expired"
                        hb_hint = "请检查该渠道登录状态或前往办公室操作台查看报错详情。"
                    else:
                        hb_err_code = f"hb_{hb_status}"
                        hb_hint = "后台已触发自修一次，若仍失败请协助处理。"
                    incident = muse_store.record_health_failure(
                        hb_key,
                        bot_id=bid,
                        source_kind="heartbeat",
                        source_id=str(hb["id"]),
                        error_code=hb_err_code,
                        summary=summary,
                        recovery_hint=hb_hint,
                        max_heal_attempts=0 if (auth_err or quota_err) else 1,
                        now=now,
                    )
                    if not auth_err and not quota_err and incident["status"] == "healing" and not is_busy and int(incident["heal_attempts"]) < int(incident["max_heal_attempts"]):
                        is_script_err = hb_status == "script_error"
                        diag_snippet = ""
                        failed_goal = ""
                        if is_script_err:
                            err_act = next(
                                (act for act in meaningful_acts if act.get("status") == "script_error"),
                                None,
                            )
                            if err_act is not None:
                                failed_goal = str(err_act.get("goal") or "")
                                raw_metrics = err_act.get("metrics_json")
                                if raw_metrics:
                                    try:
                                        parsed_m = json.loads(str(raw_metrics))
                                        if isinstance(parsed_m, dict):
                                            diag_snippet = str(parsed_m.get("script_error") or "")
                                    except ValueError:
                                        diag_snippet = ""
                        try:
                            submit_bot_event(
                                state_dir,
                                "bot_health",
                                f"heal-{bid}-{int(now)}",
                                bot_id=bid,
                                channel="health",
                                event_kind="script_self_heal" if is_script_err else "health_self_heal",
                                title="后台自动脚本自修" if is_script_err else "后台自动健康自修",
                                summary=(
                                    summary
                                    if is_script_err
                                    else f"系统检测到上次异常（{summary[:120]}），请先自检渠道账号/脚本并尝试恢复；若需老板扫码或重登请直说。"
                                ),
                                data={
                                    "incident_key": hb_key,
                                    "heartbeat_id": str(hb["id"]),
                                    **({"script_error": diag_snippet, "failed_goal": failed_goal} if is_script_err else {}),
                                },
                                overlap="queue_one",
                                priority=2,
                                stores=stores,
                            )
                        except (TaskConflict, ValueError):
                            pass
                        updated = muse_store.mark_health_heal_attempted(
                            hb_key,
                            status="healing",
                            summary=f"已自动唤醒 {name} {'进入脚本维修' if is_script_err else '进行诊断恢复'}：{summary}",
                            now=now,
                        )
                        if updated is not None:
                            incident = updated
                        healed += 1
                        muse_store.log_activity(
                            bid,
                            heartbeat_id=None,
                            action_type="health_heal",
                            goal="自动脚本自修" if is_script_err else "自动故障自修",
                            status="healing",
                            summary=f"后台已触发自修唤醒：{summary}",
                            now=now,
                        )
                    elif incident["status"] == "needs_boss" or int(incident["heal_attempts"]) >= int(incident["max_heal_attempts"]):
                        if incident["status"] != "needs_boss":
                            updated = muse_store.mark_health_heal_attempted(hb_key, status="needs_boss", now=now)
                            if updated is not None:
                                incident = updated
                        pending_alerts.append(incident)
            elif hb_status == "ok" or hb_recovered_by_act:
                prev = muse_store.resolve_health_incident(hb_key, summary=f"{name} 巡航执行已恢复正常", now=now)
                if prev is not None:
                    resolved += 1
                    _notify_recovery(
                        state_dir,
                        muse_store,
                        prev_incident=prev,
                        bot_name=name,
                        summary=f"{name} 已自动恢复正常工作。",
                        now=now,
                    )
        else:
            muse_store.resolve_health_incident(hb_key, now=now)

        task_key = f"task:{bid}"
        if latest_status == "completed" or latest_act_ok:
            prev = muse_store.resolve_health_incident(task_key, summary=f"{name} 最近任务已恢复成功", now=now)
            if prev is not None:
                resolved += 1
                _notify_recovery(
                    state_dir,
                    muse_store,
                    prev_incident=prev,
                    bot_name=name,
                    summary=f"{name} 最新任务执行成功，故障已解除。",
                    now=now,
                )
        elif latest_status == "failed" and latest_err:
            quota_err = _is_quota_failure(latest_err)
            auth_err = (not quota_err) and _is_auth_failure(latest_err)
            task_is_acp = quota_err or _is_acp_or_model_failure(latest_err)
            task_acp_recovered = bool(
                task_is_acp
                and acp_verified_at is not None
                and latest_task_ts is not None
                and acp_verified_at > latest_task_ts
            )
            existing_task_inc = muse_store.get_health_incident(task_key)
            expected_summary = f"最近任务失败：{latest_err}"
            already_resolved_same = bool(
                existing_task_inc is not None
                and existing_task_inc["status"] == "resolved"
                and (
                    existing_task_inc.get("summary") == expected_summary
                    or (latest_task_ts is not None and float(existing_task_inc.get("resolved_at") or 0.0) >= latest_task_ts)
                )
            )
            if task_acp_recovered:
                if muse_store.resolve_health_incident(task_key, now=now) is not None:
                    resolved += 1
            elif not already_resolved_same:
                if quota_err:
                    task_err_code = "quota_exhausted"
                    task_hint = "当前模型额度已用尽，请等待额度重置或在控制台切换其他模型/账号。"
                elif auth_err:
                    task_err_code = "auth_expired"
                    task_hint = "请重新登录对应平台账号或检查授权配置。"
                else:
                    task_err_code = "task_failed"
                    task_hint = "若自修后仍失败，请查看工位日志处理。"
                incident = muse_store.record_health_failure(
                    task_key,
                    bot_id=bid,
                    source_kind="recent_task",
                    source_id=bid,
                    error_code=task_err_code,
                    summary=expected_summary,
                    recovery_hint=task_hint,
                    max_heal_attempts=0 if (auth_err or quota_err) else 1,
                    now=now,
                )
                if not auth_err and not quota_err and incident["status"] == "healing" and not is_busy and int(incident["heal_attempts"]) < int(incident["max_heal_attempts"]):
                    try:
                        submit_bot_event(
                            state_dir,
                            "bot_health",
                            f"heal-task-{bid}-{int(now)}",
                            bot_id=bid,
                            channel="health",
                            event_kind="health_self_heal",
                            title="任务失败自动诊断",
                            summary=f"上次任务失败（{latest_err[:120]}），请自检依赖或登录态是否失效并回复诊断结果。",
                            data={"incident_key": task_key},
                            overlap="queue_one",
                            priority=2,
                            stores=stores,
                        )
                    except (TaskConflict, ValueError):
                        pass
                    updated = muse_store.mark_health_heal_attempted(task_key, status="healing", now=now)
                    if updated is not None:
                        incident = updated
                    healed += 1
                    muse_store.log_activity(
                        bid,
                        heartbeat_id=None,
                        action_type="health_heal",
                        goal="任务失败自修唤醒",
                        status="ok",
                        summary=f"已触发自修唤醒：{latest_err}",
                        now=now,
                    )
                elif not is_busy and int(incident["heal_attempts"]) >= int(incident["max_heal_attempts"]):
                    if incident["status"] != "needs_boss":
                        updated = muse_store.mark_health_heal_attempted(task_key, status="needs_boss", now=now)
                        if updated is not None:
                            incident = updated
                    pending_alerts.append(incident)

    return (healed, resolved)


def sweep_bot_health(
    state_dir: Path,
    *,
    stores: RuntimeStoreProvider | None = None,
    bot_id: str | None = None,
    active_probe: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Run real 0-token Bot health checks (grants, accounts, cookies, probes, workers) and escalate to boss."""
    ts = time.time() if now is None else float(now)
    muse_store = MuseStore(state_dir)
    provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
    active_cards = [c for c in provider.registry().list_all() if c.status == "active"]
    bot_names = {c.bot_id: c.name for c in active_cards}

    if bot_id:
        open_all = muse_store.open_incidents_by_bot()
        if bot_id not in bot_names and bot_id not in open_all:
            raise KeyError(f"找不到活跃员工 {bot_id!r}")

    pending_alerts: list[dict[str, Any]] = []

    if active_probe:
        cookie_sessions = _scan_browser_cookie_sessions(state_dir, now=ts)
        q = queue_for(state_dir, stores=stores)
        checked_pairs: set[tuple[str, str]] = set()
        for t in q.active_tasks():
            if t.status != "paused":
                continue
            payload = t.payload if isinstance(t.payload, dict) else {}
            t_bot = str(payload.get("bot_id") or "").strip()
            if not t_bot or (bot_id and t_bot != bot_id):
                continue
            pdetail = t.pause_detail if isinstance(t.pause_detail, dict) else {}
            if pdetail.get("kind") != "browser_login":
                continue
            plat = _infer_platform_from_pause_detail(pdetail)
            if not plat or cookie_sessions.get(plat) != "valid":
                continue
            sess = str(pdetail.get("session_name") or "")
            if (t_bot, sess) in checked_pairs:
                continue
            checked_pairs.add((t_bot, sess))
            _resume_verified_browser_login_tasks(
                state_dir,
                stores=stores,
                bot_id=t_bot,
                session_name=sess,
                verify_headless=True,
            )

    m_healed, m_res = _sweep_mail_health(
        state_dir,
        muse_store,
        bot_names=bot_names,
        bot_id=bot_id,
        active_probe=active_probe,
        pending_alerts=pending_alerts,
        now=ts,
    )
    g_healed, g_res = _sweep_connection_grants_health(
        state_dir,
        muse_store,
        stores=stores,
        bot_names=bot_names,
        bot_id=bot_id,
        active_probe=active_probe,
        pending_alerts=pending_alerts,
        now=ts,
    )
    a_res = _sweep_platform_account_health(
        state_dir,
        muse_store,
        stores=stores,
        bot_cards=active_cards,
        bot_id=bot_id,
        pending_alerts=pending_alerts,
        now=ts,
    )
    p_healed, p_res = _sweep_probe_health(
        state_dir,
        muse_store,
        stores=stores,
        bot_names=bot_names,
        bot_id=bot_id,
        active_probe=active_probe,
        pending_alerts=pending_alerts,
        now=ts,
    )
    r_healed, r_res = _sweep_bot_runtime_health(
        state_dir,
        muse_store,
        stores=stores,
        bot_names=bot_names,
        bot_id=bot_id,
        pending_alerts=pending_alerts,
        now=ts,
    )

    escalated = _flush_boss_alerts(
        state_dir,
        muse_store,
        candidates=pending_alerts,
        bot_names=bot_names,
        now=ts,
    )

    open_incidents = muse_store.list_health_incidents(bot_id=bot_id, include_resolved=False, limit=100)
    return {
        "checked_at": ts,
        "checked_bots": 1 if bot_id else len(active_cards),
        "healed": m_healed + g_healed + p_healed + r_healed,
        "escalated": escalated,
        "resolved": m_res + g_res + a_res + p_res + r_res,
        "open_incidents": len(open_incidents),
        "sick_count": sum(1 for item in open_incidents if item["status"] == "needs_boss"),
        "healing_count": sum(1 for item in open_incidents if item["status"] == "healing"),
    }


def _infer_platform_for_incident(incident: dict[str, Any]) -> str | None:
    source_kind = str(incident.get("source_kind") or "")
    source_id = str(incident.get("source_id") or "").lower()
    bot_id = str(incident.get("bot_id") or "").lower()
    summary = str(incident.get("summary") or "").lower()

    if source_kind == "channel_account" and source_id in PLATFORM_LOGIN_CONFIG:
        return source_id
    if source_kind in {"mail_subscription"} or "imap" in source_id or "email" in bot_id or "邮箱" in summary:
        return "email"
    if "github" in source_id or "github" in bot_id or "github" in summary:
        return "github"
    if "csdn" in source_id or "csdn" in bot_id or "csdn" in summary:
        return "csdn"
    if "xiaohongshu" in source_id or "xiaohongshu" in bot_id or "小红书" in summary:
        return "xiaohongshu"
    if "liepin" in source_id or "liepin" in bot_id or "猎聘" in summary:
        return "liepin"
    if "x.com" in summary or "twitter" in summary or bot_id == "dafeiyu":
        return "x"
    return None


def describe_incident_repair(incident: dict[str, Any], state_dir: Path | None = None) -> dict[str, Any]:
    """Return structured, actionable UI repair metadata for a health incident."""
    source_kind = str(incident.get("source_kind") or "")
    error_code = str(incident.get("error_code") or "")
    platform = _infer_platform_for_incident(incident)

    if source_kind == "worker_pool":
        return {
            "kind": "restart_hint",
            "platform": "code",
            "platform_label": "研发执行节点",
            "login_url": None,
            "session_name": None,
            "supports_window": False,
            "supports_cookies": False,
            "supports_token": False,
            "supports_imap": False,
            "cookie_hint": "code 任务池 Worker 未在线，请在宿主机/WSL 启动服务后再点击「立即复检」。",
            "command_hint": "systemctl --user restart deepheart-worker@code.service",
        }

    is_auth_issue = source_kind in {"channel_account", "channel_auth", "mail_subscription", "connection_grant"} or error_code in {
        "auth_expired",
        "account_not_logged_in",
        "account_session_expired",
        "probe_auth_failed",
        "imap_auth_failed",
        "imap_read_failed",
        "imap_subscription_inactive",
    }
    if is_auth_issue and platform and platform in PLATFORM_LOGIN_CONFIG:
        cfg = PLATFORM_LOGIN_CONFIG[platform]
        auth_opts = detect_platform_auth_options(state_dir, platform=platform)
        kind = "imap_auth" if cfg["supports_imap"] else ("github_auth" if cfg["supports_token"] else "browser_login")
        mcp_info = auth_opts.get("mcp_info")
        cli_info = auth_opts.get("cli_info")
        return {
            "kind": kind,
            "platform": platform,
            "platform_label": cfg["platform_label"],
            "login_url": cfg["login_url"],
            "verify_url": cfg.get("verify_url"),
            "session_name": cfg["session_name"],
            "supports_window": bool(cfg["supports_window"]),
            "supports_cookies": bool(cfg["supports_cookies"]),
            "supports_credentials": bool(cfg.get("supports_credentials", True)),
            "supports_token": bool(cfg["supports_token"]),
            "supports_imap": bool(cfg["supports_imap"]),
            "preferred_methods": list(auth_opts.get("preferred_methods") or []),
            "mcp_auth_url": str(mcp_info.get("authorization_url") or "") if isinstance(mcp_info, dict) else None,
            "cli_login_command": str(cli_info.get("login_command") or "") if isinstance(cli_info, dict) else None,
            "cookie_hint": str(auth_opts.get("login_hint") or cfg["cookie_hint"]),
            "command_hint": None,
        }

    if error_code == "quota_exhausted":
        return {
            "kind": "retry_probe",
            "platform": None,
            "platform_label": "模型额度已用尽",
            "login_url": None,
            "session_name": None,
            "supports_window": False,
            "supports_cookies": False,
            "supports_token": False,
            "supports_imap": False,
            "cookie_hint": "当前绑定的模型/ACP 额度已用尽（并非网站登录失效）。请等待配额重置，或在控制台切换其他模型/账号后点击「立即复检」。",
            "command_hint": None,
        }

    platform_label = (
        "心跳/任务恢复"
        if source_kind in {"heartbeat", "task"}
        else PLATFORM_LOGIN_CONFIG.get(platform or "", {}).get("platform_label", "渠道恢复")
    )
    return {
        "kind": "retry_probe",
        "platform": platform,
        "platform_label": platform_label,
        "login_url": None,
        "session_name": None,
        "supports_window": False,
        "supports_cookies": False,
        "supports_token": False,
        "supports_imap": False,
        "cookie_hint": "本次异常属于模型超时或任务执行故障，并非网站登录失效（在外部浏览器登录官网不会解除此告警）。请确认后台 Worker 在线后点击「立即复检」，或确认无碍后点「我修好了」。",
        "command_hint": None,
    }


def _resume_verified_browser_login_tasks(
    state_dir: Path,
    *,
    stores: RuntimeStoreProvider | None,
    bot_id: str,
    session_name: str,
    verify_headless: bool = False,
) -> int:
    """Verify (optional) and resume paused browser_login tasks matching bot_id + session_name."""
    from deepheart.workflows.muse import _run_muse_browser

    resumed = 0
    try:
        q = queue_for(state_dir, stores=stores)
        for paused_task in q.active_tasks():
            if paused_task.status != "paused":
                continue
            payload = paused_task.payload if isinstance(paused_task.payload, dict) else {}
            if str(payload.get("bot_id") or "") != bot_id:
                continue
            pdetail = paused_task.pause_detail if isinstance(paused_task.pause_detail, dict) else {}
            if pdetail.get("kind") != "browser_login":
                continue
            task_session = str(pdetail.get("session_name") or "")
            if session_name and task_session != session_name:
                continue
            if verify_headless:
                target_url = str(pdetail.get("url") or "")
                if not target_url:
                    continue
                v_res = _run_muse_browser(
                    state_dir,
                    url=target_url,
                    session_name=task_session or session_name,
                    headed=False,
                    scroll_steps=0,
                )
                if v_res.get("status") != "completed" or v_res.get("login_suspected"):
                    continue
            try:
                q.resume(
                    paused_task.task_id,
                    {
                        "kind": "browser_login",
                        "pause_version": paused_task.pause_version,
                        "mode": "cookies",
                    },
                    pause_version=paused_task.pause_version,
                )
                resumed += 1
            except TaskConflict:
                pass
    except Exception:  # noqa: BLE001
        pass
    return resumed


def repair_health_incident(
    state_dir: Path,
    *,
    bot_id: str,
    incident_key: str,
    mode: str,
    cookies: str = "",
    token: str = "",
    account: str = "",
    secret: str = "",
    provider: str = "",
    stores: RuntimeStoreProvider | None = None,
) -> dict[str, Any]:
    """Apply user-supplied login/credentials/cookie/window repair and immediately re-verify bot health."""
    muse_store = MuseStore(state_dir)
    incident = muse_store.get_health_incident(incident_key)
    if incident is None or incident["status"] == "resolved":
        raise KeyError(f"找不到待处理的健康告警 {incident_key!r}")

    repair_spec = describe_incident_repair(incident, state_dir=state_dir)
    platform = str(repair_spec.get("platform") or "")
    login_url = str(repair_spec.get("login_url") or "")
    session_name = str(repair_spec.get("session_name") or platform or bot_id)

    if mode == "retry_probe":
        resumed_count = 0
        if platform and _scan_browser_cookie_sessions(state_dir, now=time.time()).get(platform) == "valid":
            resumed_count = _resume_verified_browser_login_tasks(
                state_dir,
                stores=stores,
                bot_id=bot_id,
                session_name=session_name,
                verify_headless=True,
            )
        report = sweep_bot_health(state_dir, stores=stores, bot_id=bot_id, active_probe=True)
        msg = "已验证登录态有效并恢复阻塞任务，健康复检已完成。" if resumed_count > 0 else "已重新执行实时健康复检。"
        return {"started": True, "mode": mode, "resumed": resumed_count, "message": msg, "report": report}

    if mode == "cookies":
        if not repair_spec.get("supports_cookies") or not login_url:
            raise ValueError("该告警不支持导入 Cookie。")
        from deepheart.workflows.muse import _parse_cookie_input, _run_muse_browser

        target_verify_url = str(repair_spec.get("verify_url") or login_url)
        parsed = _parse_cookie_input(cookies, target_verify_url)
        res = _run_muse_browser(
            state_dir,
            url=target_verify_url,
            session_name=session_name,
            mode="inject_cookies",
            cookies=parsed,
            scroll_steps=0,
        )
        if res.get("status") != "completed":
            raise ValueError(
                str(res.get("error") or "Cookie 写入未通过站点登录态检查，请确认包含有效的登录态 Cookie。")
            )
        _resume_verified_browser_login_tasks(
            state_dir,
            stores=stores,
            bot_id=bot_id,
            session_name=session_name,
            verify_headless=True,
        )
        report = sweep_bot_health(state_dir, stores=stores, bot_id=bot_id, active_probe=True)
        still_open = muse_store.get_health_incident(incident_key)
        if still_open is not None and still_open["status"] != "resolved":
            raise ValueError(
                f"Cookie 已保存，但未检测到 {repair_spec['platform_label']} 所需的登录鉴权 Cookie（请确认复制了完整登录 Cookie，而不是匿名页面 Cookie）。"
            )
        return {
            "started": True,
            "mode": mode,
            "message": f"已成功写入 {repair_spec['platform_label']} 登录态，健康检查已通过！",
            "report": report,
        }

    if mode == "window":
        if not repair_spec.get("supports_window") or not login_url:
            raise ValueError("该告警不支持弹窗浏览器登录。")
        with _ACTIVE_LOGIN_LOCK:
            if session_name in _ACTIVE_LOGIN_WINDOWS:
                return {
                    "started": True,
                    "mode": "window",
                    "session_name": session_name,
                    "message": f"「{repair_spec['platform_label']}」登录窗口已在本机桌面打开，请在浏览器中完成登录并关闭窗口。",
                }
            _ACTIVE_LOGIN_WINDOWS.add(session_name)

        def _launch_login_window() -> None:
            from deepheart.workflows.muse import _run_muse_browser

            try:
                res = _run_muse_browser(
                    state_dir,
                    url=login_url,
                    session_name=session_name,
                    headed=True,
                    login_timeout_s=180,
                    scroll_steps=0,
                )
                if res.get("status") == "completed":
                    _resume_verified_browser_login_tasks(
                        state_dir,
                        stores=stores,
                        bot_id=bot_id,
                        session_name=session_name,
                        verify_headless=False,
                    )
                elif platform and _scan_browser_cookie_sessions(state_dir, now=time.time()).get(platform) == "valid":
                    _resume_verified_browser_login_tasks(
                        state_dir,
                        stores=stores,
                        bot_id=bot_id,
                        session_name=session_name,
                        verify_headless=True,
                    )
            finally:
                with _ACTIVE_LOGIN_LOCK:
                    _ACTIVE_LOGIN_WINDOWS.discard(session_name)
                try:
                    sweep_bot_health(state_dir, stores=stores, bot_id=bot_id, active_probe=True)
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(
            target=_launch_login_window,
            name=f"office-login-{session_name}",
            daemon=True,
        ).start()
        return {
            "started": True,
            "mode": "window",
            "session_name": session_name,
            "message": f"已在本机桌面弹出「{repair_spec['platform_label']}」登录窗口（最长等待 3 分钟），完成扫码/登录后关闭窗口即自动康复。",
        }

    if mode == "token":
        if not repair_spec.get("supports_token"):
            raise ValueError("该告警不支持 Token 授权。")
        clean_token = token.strip()
        if not clean_token:
            raise ValueError("请输入 GitHub Access Token。")
        resp = httpx.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {clean_token}", "Accept": "application/vnd.github+json"},
            timeout=10.0,
        )
        if resp.status_code in {401, 403}:
            raise ValueError(f"GitHub Token 无效或权限不足（HTTP {resp.status_code}）。")
        if resp.status_code >= 400:
            raise ValueError(f"GitHub API 校验失败（HTTP {resp.status_code}）。")
        login_name = ""
        try:
            login_name = str((resp.json() or {}).get("login") or "")
        except ValueError:
            pass
        acct_key = login_name or hashlib.sha256(clean_token.encode("utf-8")).hexdigest()[:16]
        ct = GrantCipher(state_dir).seal_account(bot_id, "github", "github.com", "local", acct_key, [clean_token])
        queue = queue_for(state_dir, stores=stores)
        with queue._db.write() as conn:  # noqa: SLF001
            conn.execute(
                """
                INSERT INTO connection_accounts(binding, bot_id, connector, provider, account, ciphertext)
                VALUES('local', ?, 'github', 'github.com', ?, ?)
                ON CONFLICT(binding, bot_id, connector, provider, account)
                DO UPDATE SET ciphertext = excluded.ciphertext
                """,
                (bot_id, acct_key, ct),
            )
        report = sweep_bot_health(state_dir, stores=stores, bot_id=bot_id, active_probe=True)
        return {
            "started": True,
            "mode": mode,
            "message": f"GitHub Token 校验通过{f'（@{login_name}）' if login_name else ''}并已加密保存，健康状态已恢复！",
            "report": report,
        }

    if mode == "imap":
        if not repair_spec.get("supports_imap"):
            raise ValueError("该告警不支持邮箱 IMAP 授权。")
        clean_account = account.strip()
        clean_secret = secret.strip()
        if not clean_account or "@" not in clean_account or not clean_secret:
            raise ValueError("请输入完整邮箱地址和 IMAP 应用授权码。")
        clean_provider = (provider.strip() or clean_account.split("@", 1)[1]).lower()
        imap = ImapConnector()
        plan = imap.discover(clean_provider)
        with imap._inbox(plan, clean_account, clean_secret):  # noqa: SLF001
            pass
        acct_hash = hashlib.sha256(clean_account.lower().encode("utf-8")).hexdigest()
        ct = GrantCipher(state_dir).seal_account(
            bot_id, "imap", clean_provider, "local", acct_hash, [plan.endpoint, clean_account, clean_secret]
        )
        queue = queue_for(state_dir, stores=stores)
        with queue._db.write() as conn:  # noqa: SLF001
            conn.execute(
                """
                INSERT INTO connection_accounts(binding, bot_id, connector, provider, account, ciphertext)
                VALUES('local', ?, 'imap', ?, ?, ?)
                ON CONFLICT(binding, bot_id, connector, provider, account)
                DO UPDATE SET ciphertext = excluded.ciphertext
                """,
                (bot_id, clean_provider, acct_hash, ct),
            )
        report = sweep_bot_health(state_dir, stores=stores, bot_id=bot_id, active_probe=True)
        return {
            "started": True,
            "mode": mode,
            "message": f"邮箱 {clean_provider} IMAP 授权校验通过并已保存，健康状态已恢复！",
            "report": report,
        }

    raise ValueError(f"不支持的修复方式: {mode}")
