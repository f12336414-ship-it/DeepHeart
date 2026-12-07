"""Tests for 0-token Bot health watchdog, real session/grant probing, and boss QQ escalation."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

from deepheart.bots.registry import BotCard
from deepheart.capabilities.connections import ConnectionUnavailable, ImapConnector
from deepheart.capabilities.notifications import mail
from deepheart.entrypoints.web.schemas import OfficeHealthCheckRequest, OfficeHealthRepairRequest
from deepheart.entrypoints.web.service import WebControlService
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.notifications import Notifications
from deepheart.scheduling.scheduler import queue_for
from deepheart.workflows import bot_health
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def _seed_bots(state_dir: Path, bot_ids: tuple[str, ...] = ("dafeiyu", "20261122email", "auto-csdn")) -> None:
    meta = {
        "dafeiyu": ("派大星", "陪老板聊天"),
        "20261122email": ("邮箱通知", "邮箱通知"),
        "auto-csdn": ("CSDN助手", "CSDN 发布与巡检"),
        "auto-xiaohongshu": ("小红书助手", "小红书笔记运营"),
        "auto-github": ("GitHub助手", "GitHub 项目互动"),
    }
    reg = SQLiteRuntimeStores(state_dir).registry()
    for bid in bot_ids:
        name, duty = meta[bid]
        reg.register(
            BotCard(
                bot_id=bid,
                name=name,
                duty=duty,
                system_prompt=f"{name} prompt",
                tools=(),
                permissions=frozenset(),
            )
        )


def _seed_qq_boss_binding(state_dir: Path, *, bot_id: str = "dafeiyu") -> str:
    notif = Notifications(state_dir)
    binding = f"qq-binding-{bot_id}"
    with notif.db.write() as con:
        con.execute(
            "INSERT OR REPLACE INTO bindings(id, bot, channel, sealed) VALUES(?, ?, 'qq', ?)",
            (binding, bot_id, b"sealed-token"),
        )
        con.execute(
            "INSERT OR REPLACE INTO chat_endpoints(binding, peer, bots, enabled) VALUES(?, ?, ?, 1)",
            (binding, "qq-boss-1", json.dumps(["analyst", "dafeiyu", "20261122email", "auto-csdn", "auto-xiaohongshu", "auto-github"])),
        )
    return binding


def _seed_mail_subscription(state_dir: Path, *, bot_id: str = "20261122email", error: str | None = "imap_read_failed") -> str:
    notif = Notifications(state_dir)
    binding = _seed_qq_boss_binding(state_dir, bot_id=bot_id)
    plan = SimpleNamespace(endpoint="imap.qq.com", username_format="full")
    sub_id = notif.subscribe(
        bot_id,
        "qq.com",
        "boss@qq.com",
        plan,
        (1, 10),
        "qq",
        binding,
        b"sealed-mail",
    )
    if error:
        with notif.db.write() as con:
            con.execute(
                "UPDATE subscriptions SET error = ?, checked = ? WHERE id = ?",
                (error, 1_700_000_000.0, sub_id),
            )
    return sub_id


def _write_cookie_db(profile_dir: Path, cookies: list[tuple[str, str, float]]) -> None:
    cookies_path = profile_dir / "Default" / "Cookies"
    cookies_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(cookies_path) as con:
        con.execute("CREATE TABLE IF NOT EXISTS cookies (host_key TEXT, name TEXT, expires_utc INTEGER)")
        con.executemany("INSERT INTO cookies(host_key, name, expires_utc) VALUES(?, ?, ?)", cookies)


def _proactive_contents(state_dir: Path) -> list[str]:
    notif = Notifications(state_dir)
    with notif.db.connect() as con:
        rows = con.execute("SELECT content FROM notices WHERE sub LIKE 'health:%' ORDER BY rowid ASC").fetchall()
    return [str(r["content"]) for r in rows]


def test_mail_error_auto_heals_silently_without_waking_boss(tmp_path, monkeypatch):
    _seed_bots(tmp_path, ("20261122email",))
    sub_id = _seed_mail_subscription(tmp_path, bot_id="20261122email", error="imap_read_failed")
    monkeypatch.setattr(mail, "changes", lambda _root, _sub: (1, []))

    report = bot_health.sweep_bot_health(tmp_path, now=1_700_000_100.0)

    assert report["healed"] == 1
    assert report["escalated"] == 0
    assert report["resolved"] == 1
    assert report["open_incidents"] == 0
    assert _proactive_contents(tmp_path) == []

    inc = MuseStore(tmp_path).get_health_incident(f"mail:{sub_id}")
    assert inc is not None
    assert inc["status"] == "resolved"


def test_persistent_mail_failure_escalates_once_with_cooldown_and_notifies_recovery(tmp_path, monkeypatch):
    _seed_bots(tmp_path, ("20261122email",))
    _seed_mail_subscription(tmp_path, bot_id="20261122email", error="imap_read_failed")

    def fail_imap(_root, _sub):
        raise OSError("timed out connecting to imap.qq.com")

    monkeypatch.setattr(mail, "changes", fail_imap)

    # First sweep: attempt 1 -> stays in healing, does not spam boss yet
    r1 = bot_health.sweep_bot_health(tmp_path, now=1_700_000_100.0)
    assert r1["escalated"] == 0
    assert r1["healing_count"] == 1
    assert _proactive_contents(tmp_path) == []

    # Second sweep after heal cooldown: attempt 2 exhausts max_heal_attempts=2 -> escalates to QQ boss
    r2 = bot_health.sweep_bot_health(tmp_path, now=1_700_000_300.0)
    assert r2["escalated"] == 1
    assert r2["sick_count"] == 1
    msgs = _proactive_contents(tmp_path)
    assert len(msgs) == 1
    assert "员工生病告警" in msgs[0]
    assert "邮箱" in msgs[0]

    # Third sweep 10 minutes later: cooldown suppresses duplicate boss alert
    r3 = bot_health.sweep_bot_health(tmp_path, now=1_700_000_900.0)
    assert r3["escalated"] == 0
    assert len(_proactive_contents(tmp_path)) == 1

    # Later IMAP recovers -> active_probe heals & sends exactly 1 recovery notice
    monkeypatch.setattr(mail, "changes", lambda _root, _sub: (1, []))
    r4 = bot_health.sweep_bot_health(tmp_path, active_probe=True, now=1_700_001_000.0)
    assert r4["resolved"] >= 1
    msgs_after = _proactive_contents(tmp_path)
    assert len(msgs_after) == 2
    assert "已康复" in msgs_after[1]


def test_auth_failure_on_passive_bot_escalates_immediately_and_shows_sick_in_office_live(tmp_path):
    _seed_bots(tmp_path, ("auto-csdn",))
    _seed_qq_boss_binding(tmp_path)
    _write_cookie_db(
        tmp_path / "muse-browser-profiles" / "csdn",
        [(".csdn.net", "UserToken", (1_700_005_000.0 + 11_644_473_600.0) * 1_000_000.0)],
    )

    queue = queue_for(tmp_path)
    task = queue.submit(
        {"kind": "assistance", "bot_id": "auto-csdn", "request": "发一篇 CSDN", "max_hops": 2, "snapshot_ids": []},
        task_id="csdn-auth-fail-1",
        pool="light",
        priority=2,
    )
    lease = queue.claim("worker-test", pool="light")
    assert lease is not None and lease.task.task_id == task.task_id
    queue.fail(lease, "CSDN 返回 401 unauthorized：Cookie 已过期，请重新登录账号")

    report = bot_health.sweep_bot_health(tmp_path, now=1_700_002_000.0)
    assert report["escalated"] == 1
    assert report["sick_count"] == 1
    msgs = _proactive_contents(tmp_path)
    assert len(msgs) == 1
    assert "CSDN助手" in msgs[0]

    svc = WebControlService(tmp_path, stores=SQLiteRuntimeStores(tmp_path))
    live = svc.office_live(now=1_700_002_010.0)
    by_id = {b["bot_id"]: b for b in live["bots"]}
    assert by_id["auto-csdn"]["state"] == "error"
    assert by_id["auto-csdn"]["health"]["status"] == "sick"
    assert by_id["auto-csdn"]["health"]["incidents"][0]["error_code"] == "auth_expired"
    assert live["summary"]["sick"] == 1

    after_resolve = svc.office_resolve_health_incident("task:auto-csdn")
    after_by_id = {b["bot_id"]: b for b in after_resolve["bots"]}
    assert after_by_id["auto-csdn"]["health"]["status"] == "healthy"
    assert after_by_id["auto-csdn"]["state"] == "slacking"


def test_channel_probe_error_retries_and_escalates_when_still_broken(tmp_path, monkeypatch):
    _seed_bots(tmp_path, ("dafeiyu",))
    _seed_qq_boss_binding(tmp_path)
    MuseStore(tmp_path).upsert_probe(
        "probe-csdn",
        name="CSDN 评论探针",
        channel="csdn",
        kind="http_feed",
        target_bot_id="dafeiyu",
        config={"url": "https://example.com/rss"},
        now=1_700_000_000.0,
    )
    MuseStore(tmp_path).record_probe_check(
        "probe-csdn",
        status="error",
        summary="HTTP 502 Bad Gateway",
        had_event=False,
        now=1_700_000_050.0,
    )

    calls = 0

    def fake_poll(_state_dir, _probe, *, stores=None, now=None):
        nonlocal calls
        calls += 1
        MuseStore(tmp_path).record_probe_check(
            "probe-csdn", status="error", summary="HTTP 502 Bad Gateway", had_event=False, now=now
        )
        return {"status": "error", "summary": "HTTP 502 Bad Gateway"}

    monkeypatch.setattr(bot_health, "run_probe_once", fake_poll)

    r1 = bot_health.sweep_bot_health(tmp_path, now=1_700_000_100.0)
    assert calls == 1
    assert r1["escalated"] == 0

    r2 = bot_health.sweep_bot_health(tmp_path, now=1_700_000_400.0)
    assert calls == 2
    assert r2["escalated"] == 1
    assert any("CSDN 评论探针" in m for m in _proactive_contents(tmp_path))

    svc = WebControlService(tmp_path, stores=SQLiteRuntimeStores(tmp_path))
    res = svc.office_check_health(OfficeHealthCheckRequest(bot_id="dafeiyu"))
    assert res["report"]["sick_count"] >= 1
    assert "office" in res


def test_platform_missing_cookies_batched_alert_and_recovers_on_login(tmp_path):
    _seed_bots(tmp_path, ("auto-csdn", "auto-xiaohongshu", "auto-github"))
    _seed_qq_boss_binding(tmp_path)
    # Anonymous github logged_in=no cookie must NOT count as authenticated
    _write_cookie_db(
        tmp_path / "muse-browser-profiles" / "github-com",
        [(".github.com", "logged_in", (1_700_010_000.0 + 11_644_473_600.0) * 1_000_000.0)],
    )

    r1 = bot_health.sweep_bot_health(tmp_path, now=1_700_003_000.0)
    assert r1["sick_count"] == 3
    assert r1["escalated"] == 3
    # Consolidated into ONE multi-bot QQ summary alert instead of spamming 3 messages
    msgs = _proactive_contents(tmp_path)
    assert len(msgs) == 1
    assert "共 3 项异常" in msgs[0]
    assert "CSDN助手" in msgs[0]
    assert "小红书助手" in msgs[0]
    assert "GitHub助手" in msgs[0]

    # Now user logs in CSDN -> valid UserToken cookie resolves CSDN incident + sends recovery notice
    _write_cookie_db(
        tmp_path / "muse-browser-profiles" / "csdn",
        [(".csdn.net", "UserToken", (1_700_020_000.0 + 11_644_473_600.0) * 1_000_000.0)],
    )
    r2 = bot_health.sweep_bot_health(tmp_path, now=1_700_003_100.0)
    assert r2["sick_count"] == 2
    assert r2["resolved"] == 1
    msgs_after = _proactive_contents(tmp_path)
    assert len(msgs_after) == 2
    assert "已康复 · CSDN助手" in msgs_after[1]


def test_direct_connection_grant_failure_without_subscription_marks_bot_sick(tmp_path, monkeypatch):
    _seed_bots(tmp_path, ("20261122email",))
    _seed_qq_boss_binding(tmp_path, bot_id="20261122email")
    cipher = GrantCipher(tmp_path)
    queue = queue_for(tmp_path)
    ct = cipher.seal_account("20261122email", "imap", "163.com", "local", "acct-1", ["imap.163.com", "u@163.com", "bad-secret"])
    with queue._db.write() as conn:  # noqa: SLF001
        conn.execute(
            "INSERT INTO connection_accounts(binding, bot_id, connector, provider, account, ciphertext) VALUES(?, ?, ?, ?, ?, ?)",
            ("local", "20261122email", "imap", "163.com", "acct-1", ct),
        )

    def fail_login(_self, _plan, _acct, _secret):
        raise ConnectionUnavailable("邮箱服务未接受本次授权，请确认 IMAP 已开启且使用的是应用授权码。")

    monkeypatch.setattr(ImapConnector, "_inbox", fail_login)

    r1 = bot_health.sweep_bot_health(tmp_path, active_probe=True, now=1_700_004_000.0)
    assert r1["sick_count"] == 1
    assert r1["escalated"] == 1
    svc = WebControlService(tmp_path, stores=SQLiteRuntimeStores(tmp_path))
    live = svc.office_live(now=1_700_004_010.0)
    email_bot = next(b for b in live["bots"] if b["bot_id"] == "20261122email")
    assert email_bot["state"] == "error"
    assert email_bot["health"]["status"] == "sick"
    assert email_bot["health"]["incidents"][0]["error_code"] == "auth_expired"
    assert email_bot["health"]["incidents"][0]["repair"]["supports_imap"] is True


def test_repair_center_cookies_token_and_imap_flows(tmp_path, monkeypatch):
    _seed_bots(tmp_path, ("auto-csdn", "auto-github", "20261122email"))
    _seed_qq_boss_binding(tmp_path)
    bot_health.sweep_bot_health(tmp_path, now=1_700_005_000.0)

    svc = WebControlService(tmp_path, stores=SQLiteRuntimeStores(tmp_path))
    live = svc.office_live(now=1_700_005_005.0)
    by_id = {b["bot_id"]: b for b in live["bots"]}
    assert by_id["auto-csdn"]["health"]["incidents"][0]["repair"]["supports_window"] is True
    assert by_id["auto-csdn"]["health"]["incidents"][0]["repair"]["supports_cookies"] is True
    assert by_id["auto-github"]["health"]["incidents"][0]["repair"]["supports_token"] is True
    assert by_id["20261122email"]["health"]["incidents"][0]["repair"]["supports_imap"] is True

    # 1. Cookie repair for CSDN
    import deepheart.workflows.muse as muse_wf

    def fake_run_browser(state_dir, *, url, session_name, mode="read", cookies=None, **_kwargs):
        assert mode == "inject_cookies"
        assert cookies and any(c["name"] == "UserToken" for c in cookies)
        future_exp = (time.time() + 86400.0 + 11_644_473_600.0) * 1_000_000.0
        _write_cookie_db(
            state_dir / "muse-browser-profiles" / session_name,
            [(".csdn.net", "UserToken", future_exp)],
        )
        return {"status": "completed"}

    monkeypatch.setattr(muse_wf, "_run_muse_browser", fake_run_browser)
    csdn_res = svc.office_repair_health_incident(
        OfficeHealthRepairRequest(
            bot_id="auto-csdn",
            incident_key="account:auto-csdn:csdn",
            mode="cookies",
            cookies="UserToken=valid-tok",
        )
    )
    assert csdn_res["result"]["started"] is True
    csdn_after = next(b for b in csdn_res["office"]["bots"] if b["bot_id"] == "auto-csdn")
    assert csdn_after["health"]["status"] == "healthy"

    # 2. Token repair for GitHub
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *_a, **_kw: SimpleNamespace(status_code=200, json=lambda: {"login": "crab-boss"}),
    )
    gh_res = svc.office_repair_health_incident(
        OfficeHealthRepairRequest(
            bot_id="auto-github",
            incident_key="account:auto-github:github",
            mode="token",
            token="ghp_testtoken123",
        )
    )
    assert "crab-boss" in gh_res["result"]["message"]
    gh_after = next(b for b in gh_res["office"]["bots"] if b["bot_id"] == "auto-github")
    assert gh_after["health"]["status"] == "healthy"

    # 3. IMAP repair for email bot
    @contextlib.contextmanager
    def ok_inbox(_self, _plan, _acct, _secret):
        yield (None, None, {b"EXISTS": 1})

    monkeypatch.setattr(ImapConnector, "discover", lambda _self, p: SimpleNamespace(provider=p, endpoint="imap.qq.com"))
    monkeypatch.setattr(ImapConnector, "_inbox", ok_inbox)
    mail_res = svc.office_repair_health_incident(
        OfficeHealthRepairRequest(
            bot_id="20261122email",
            incident_key="account:20261122email:email",
            mode="imap",
            account="boss@qq.com",
            secret="authcode-1234",
        )
    )
    assert mail_res["result"]["started"] is True
    mail_after = next(b for b in mail_res["office"]["bots"] if b["bot_id"] == "20261122email")
    assert mail_after["health"]["status"] == "healthy"


def test_hb_script_error_dispatches_script_self_heal_and_does_not_prematurely_resolve(tmp_path):
    _seed_bots(tmp_path, ("dafeiyu",))
    _seed_qq_boss_binding(tmp_path, bot_id="dafeiyu")
    _write_cookie_db(
        tmp_path / "muse-browser-profiles" / "x-com",
        [
            (".x.com", "auth_token", (1_700_020_000.0 + 11_644_473_600.0) * 1_000_000.0),
            (".x.com", "ct0", (1_700_020_000.0 + 11_644_473_600.0) * 1_000_000.0),
        ],
    )
    ms = MuseStore(tmp_path)
    hb = ms.upsert_heartbeat(
        "dafeiyu",
        prompt="在 X 上寻找高热 AI 帖子互动",
        interval_minutes=60,
        mode="autonomous",
        now=1_700_000_000.0,
    )
    fail_ts = 1_700_000_100.0
    ms.log_activity(
        "dafeiyu",
        heartbeat_id=hb["id"],
        action_type="engage",
        goal="Search X for fresh posts",
        status="script_error",
        summary="x_poster.cjs 目前不支持 search 模式",
        metrics={"script_error": '{"mode":"search","ok":false,"errors":["Unsupported mode: search"]}'},
        now=fail_ts,
    )
    ms.record_run(hb["id"], status="script_error", summary="x_poster.cjs 目前不支持 search 模式", now=fail_ts)

    # First sweep triggers air-gapped script_self_heal and logs health_heal with status='healing' (not 'ok')
    r1 = bot_health.sweep_bot_health(tmp_path, now=1_700_000_120.0)
    assert r1["healed"] == 1
    assert r1["resolved"] == 0
    assert r1["escalated"] == 0

    queue = queue_for(tmp_path)
    queued = queue.list_tasks(status="queued")
    heal_task = next(t for t in queued if t.payload.get("kind") == "bot_event")
    assert heal_task.payload["event_kind"] == "script_self_heal"
    assert heal_task.payload["data"]["heartbeat_id"] == hb["id"]
    assert "Unsupported mode: search" in heal_task.payload["data"]["script_error"]

    # Simulate heal_task finishing WITHOUT a promoted repair (e.g. rolled back, so no ok activity logged)
    heal_lease = queue.claim("w-heal", pool="light")
    assert heal_lease is not None and heal_lease.task.task_id == heal_task.task_id
    queue.finish(heal_lease, {"summary": "evolve_tool rolled back"}, steer_version=0)

    # Second sweep BEFORE actual repair succeeds must NOT falsely resolve the incident
    r2 = bot_health.sweep_bot_health(tmp_path, now=1_700_000_160.0)
    assert r2["resolved"] == 0
    assert r2["escalated"] == 1
    inc = ms.get_health_incident("hb:dafeiyu")
    assert inc is not None and inc["status"] == "needs_boss"

    # Office still shows error state before repair completes
    svc = WebControlService(tmp_path, stores=SQLiteRuntimeStores(tmp_path))
    live_before = svc.office_live(now=1_700_000_170.0)
    bot_before = next(b for b in live_before["bots"] if b["bot_id"] == "dafeiyu")
    assert bot_before["state"] == "error"

    # Simulate promoted repair completing after fail_ts
    heal_ok_ts = 1_700_000_200.0
    ms.log_activity(
        "dafeiyu",
        heartbeat_id=None,
        action_type="evolve",
        goal="后台自动脚本自修",
        status="ok",
        summary="已为 x_poster.cjs 补齐 search 模式并通过测试",
        now=heal_ok_ts,
    )
    ms.mark_heartbeat_healed(hb["id"], summary="已为 x_poster.cjs 补齐 search 模式并通过测试", now=heal_ok_ts)
    ms.resolve_health_incident("hb:dafeiyu", summary="脚本自修成功", now=heal_ok_ts)

    live_after = svc.office_live(now=1_700_000_210.0)
    bot_after = next(b for b in live_after["bots"] if b["bot_id"] == "dafeiyu")
    assert bot_after["state"] != "error"
    assert bot_after["health"]["status"] == "healthy"


def test_detect_platform_auth_options_mcp_cli_and_qr_sites(tmp_path, monkeypatch):
    csdn_opts = bot_health.detect_platform_auth_options(tmp_path, url="https://mp.csdn.net/mp_blog/creation/editor")
    assert csdn_opts["platform"] == "csdn"
    assert csdn_opts["supports_credentials"] is False
    assert csdn_opts["default_mode"] == "window"
    assert csdn_opts["preferred_methods"] == ["window", "cookies"]

    liepin_opts = bot_health.detect_platform_auth_options(tmp_path, url="https://www.liepin.com")
    assert liepin_opts["platform"] == "liepin"
    assert liepin_opts["preferred_methods"][0] == "mcp"
    assert liepin_opts["mcp_info"] is not None
    assert "liepin.com/mcp/auth" in liepin_opts["mcp_info"]["authorization_url"]

    monkeypatch.setattr(bot_health.shutil, "which", lambda cmd: "/usr/bin/gh" if cmd == "gh" else None)
    gh_opts = bot_health.detect_platform_auth_options(tmp_path, url="https://github.com/login")
    assert gh_opts["platform"] == "github"
    assert gh_opts["preferred_methods"][0] == "cli"
    assert gh_opts["cli_info"] is not None
    assert gh_opts["cli_info"]["login_command"] == "gh auth login"

    repair = bot_health.describe_incident_repair(
        {
            "bot_id": "auto-csdn",
            "source_kind": "channel_account",
            "source_id": "csdn",
            "error_code": "account_not_logged_in",
            "summary": "未检测到 CSDN 会话",
        },
        state_dir=tmp_path,
    )
    assert repair["supports_credentials"] is False
    assert repair["preferred_methods"] == ["window", "cookies"]


def test_paused_auth_task_blocks_false_account_recovery_notice(tmp_path):
    _seed_bots(tmp_path, ("auto-csdn",))
    _seed_qq_boss_binding(tmp_path)

    r1 = bot_health.sweep_bot_health(tmp_path, now=1_700_006_000.0)
    assert r1["sick_count"] == 1
    assert r1["escalated"] == 1

    # Pause a CSDN browser_login task AND simulate a stale/invalid UserToken cookie remaining in profile
    queue = queue_for(tmp_path)
    queue.submit(
        {"kind": "assistance", "bot_id": "auto-csdn", "request": "在 CSDN 发布文章", "max_hops": 2, "snapshot_ids": []},
        task_id="csdn-paused-login-1",
        pool="light",
        priority=2,
    )
    lease = queue.claim("w-csdn", pool="light")
    assert lease is not None
    paused = queue.pause(
        lease,
        {
            "kind": "browser_login",
            "url": "https://mp.csdn.net/mp_blog/creation/editor",
            "session_name": "csdn-net",
            "summary": "访问 https://mp.csdn.net/mp_blog/creation/editor 需要登录。",
        },
    )
    _write_cookie_db(
        tmp_path / "muse-browser-profiles" / "csdn-net",
        [(".csdn.net", "UserToken", (1_700_020_000.0 + 11_644_473_600.0) * 1_000_000.0)],
    )

    r2 = bot_health.sweep_bot_health(tmp_path, now=1_700_006_060.0)
    inc = MuseStore(tmp_path).get_health_incident("account:auto-csdn:csdn")
    assert inc is not None and inc["status"] != "resolved"
    assert r2["sick_count"] >= 1
    assert all("已康复" not in msg for msg in _proactive_contents(tmp_path))

    # Once the paused auth task actually finishes, account recovery notice can fire cleanly
    queue.resume(
        paused.task_id,
        {"kind": "browser_login", "pause_version": paused.pause_version, "mode": "cookies"},
        pause_version=paused.pause_version,
    )
    lease2 = queue.claim("w-csdn", pool="light")
    assert lease2 is not None
    queue.finish(lease2, {"summary": "CSDN 文章已发布"}, steer_version=0)

    r3 = bot_health.sweep_bot_health(tmp_path, now=1_700_006_120.0)
    assert r3["resolved"] >= 1
    assert any("已康复 · CSDN助手" in msg for msg in _proactive_contents(tmp_path))


def test_retry_probe_verifies_live_cookies_and_resumes_paused_browser_login(tmp_path, monkeypatch):
    _seed_bots(tmp_path, ("auto-csdn",))
    _seed_qq_boss_binding(tmp_path)
    queue = queue_for(tmp_path)
    queue.submit(
        {"kind": "assistance", "bot_id": "auto-csdn", "request": "发 CSDN 教程", "max_hops": 1, "snapshot_ids": []},
        task_id="csdn-retry-probe-1",
        pool="light",
    )
    lease = queue.claim("w-csdn-retry", pool="light")
    assert lease is not None
    queue.pause(
        lease,
        {
            "kind": "browser_login",
            "url": "https://mp.csdn.net/mp_blog/creation/editor",
            "session_name": "csdn-net",
            "summary": "访问 CSDN 需要登录。",
        },
    )

    future_exp = (time.time() + 86400.0 + 11_644_473_600.0) * 1_000_000.0
    _write_cookie_db(
        tmp_path / "muse-browser-profiles" / "csdn-net",
        [(".csdn.net", "UserToken", future_exp)],
    )
    bot_health.sweep_bot_health(tmp_path)

    import deepheart.workflows.muse as muse_wf

    monkeypatch.setattr(
        muse_wf,
        "_run_muse_browser",
        lambda *a, **kw: {"status": "completed", "login_suspected": False},
    )
    res = bot_health.repair_health_incident(
        tmp_path,
        bot_id="auto-csdn",
        incident_key="auth:auto-csdn:csdn-retry-probe-1",
        mode="retry_probe",
    )
    assert res["resumed"] == 1
    assert queue.get("csdn-retry-probe-1").status == "queued"
    assert MuseStore(tmp_path).get_health_incident("account:auto-csdn:csdn")["status"] == "resolved"
    assert MuseStore(tmp_path).get_health_incident("auth:auto-csdn:csdn-retry-probe-1")["status"] == "resolved"


def test_cookie_repair_uses_verify_url_and_active_probe_resumes_paused_login(tmp_path, monkeypatch):
    _seed_bots(tmp_path, ("auto-csdn",))
    _seed_qq_boss_binding(tmp_path)
    queue = queue_for(tmp_path)
    queue.submit(
        {"kind": "assistance", "bot_id": "auto-csdn", "request": "发 CSDN", "max_hops": 1, "snapshot_ids": []},
        task_id="csdn-ck-verify-1",
        pool="light",
    )
    lease = queue.claim("w-csdn-ck", pool="light")
    assert lease is not None
    queue.pause(
        lease,
        {
            "kind": "browser_login",
            "url": "https://mp.csdn.net/mp_blog/creation/editor",
            "session_name": "csdn-net",
            "summary": "访问 CSDN 需要登录。",
        },
    )
    bot_health.sweep_bot_health(tmp_path)

    import deepheart.workflows.muse as muse_wf

    seen_urls: list[str] = []

    def fake_browser(state_dir, *, url, session_name, mode="read", **_kw):
        seen_urls.append(url)
        if mode == "inject_cookies":
            future_exp = (time.time() + 86400.0 + 11_644_473_600.0) * 1_000_000.0
            _write_cookie_db(
                state_dir / "muse-browser-profiles" / session_name,
                [(".csdn.net", "UserToken", future_exp)],
            )
        return {"status": "completed", "login_suspected": False}

    monkeypatch.setattr(muse_wf, "_run_muse_browser", fake_browser)
    ck_res = bot_health.repair_health_incident(
        tmp_path,
        bot_id="auto-csdn",
        incident_key="account:auto-csdn:csdn",
        mode="cookies",
        cookies="UserToken=valid-tok",
    )
    assert ck_res["result"] if "result" in ck_res else ck_res["started"] is True
    assert seen_urls and seen_urls[0] == "https://mp.csdn.net/mp_blog/creation/editor"
    assert all("passport.csdn.net/login" not in u for u in seen_urls)
    assert queue.get("csdn-ck-verify-1").status == "queued"

    # Also test sweep_bot_health(active_probe=True) auto-resumes paused browser_login once valid cookies exist
    lease2 = queue.claim("w-csdn-ck2", pool="light")
    assert lease2 is not None
    queue.pause(
        lease2,
        {
            "kind": "browser_login",
            "url": "https://mp.csdn.net/mp_blog/creation/editor",
            "session_name": "csdn-net",
            "summary": "访问 CSDN 需要登录。",
        },
    )
    rep = bot_health.sweep_bot_health(tmp_path, bot_id="auto-csdn", active_probe=True)
    assert queue.get("csdn-ck-verify-1").status == "queued"
    assert rep["sick_count"] == 0


def test_describe_incident_repair_hides_login_url_on_non_auth_heartbeat_failure(tmp_path):
    repair = bot_health.describe_incident_repair(
        {
            "incident_key": "hb:dafeiyu",
            "bot_id": "dafeiyu",
            "source_kind": "heartbeat",
            "source_id": "9943dfb4dc7cf58421d7dcce",
            "error_code": "hb_failed",
            "summary": "已自动唤醒 派大星 进行诊断恢复：AcpTurnTimeout: 模型回复超时。（X / Twitter https://x.com/i/flow/login）",
        },
        state_dir=tmp_path,
    )
    assert repair["kind"] == "retry_probe"
    assert repair["platform_label"] == "心跳/任务恢复"
    assert repair["login_url"] is None
    assert repair["session_name"] is None
    assert repair["supports_window"] is False
    assert "并非网站登录失效" in repair["cookie_hint"]


def test_worker_run_once_marks_task_failed_instead_of_crashing_on_unhandled_error(tmp_path, monkeypatch):
    import os
    from deepheart.runtime.acp import AcpTurnTimeout
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores
    from deepheart.workflows.worker import CodingWorker

    tmp_path.chmod(0o700)
    stores = SQLiteRuntimeStores(tmp_path)
    queue = queue_for(tmp_path, stores=stores)
    queue.submit(
        {"kind": "bot_event", "bot_id": "dafeiyu", "request": "health_self_heal"},
        task_id="worker-crash-guard-1",
        pool="light",
    )
    worker = CodingWorker(
        tmp_path,
        worker_id="w-guard-1",
        runner_factory=lambda: None,
        pool="light",
        stores=stores,
        sweep_background=False,
    )
    monkeypatch.setattr(worker, "_run", lambda lease, cancel: (_ for _ in ()).throw(AcpTurnTimeout("模型回复超时。")))

    res = worker.run_once()
    assert res is not None
    assert res.status == "failed"
    assert "AcpTurnTimeout" in str(res.error or "")


def test_maybe_ingest_profile_kpi_supports_csdn_channel_and_clears_refresh_flag(tmp_path):
    import json
    from deepheart.scheduling.muse_store import MuseStore
    from deepheart.workflows.muse import _maybe_ingest_profile_kpi

    _seed_bots(tmp_path, ("auto-csdn",))
    store = MuseStore(tmp_path)
    before = store.growth_diagnosis("auto-csdn")
    assert before["needs_kpi_refresh"] is True

    out = json.dumps(
        {
            "ok": True,
            "mode": "profile",
            "channel": "csdn",
            "handle": "m0_59392335",
            "logged_in": True,
            "metrics": {
                "followers": 0,
                "following": 4,
                "sample_posts": 3,
                "total_views": 556,
                "avg_views": 185.3,
                "total_engagements": 18,
            },
            "recent_articles": [{"article_id": "171933365"}],
        },
        ensure_ascii=False,
    )
    snap = _maybe_ingest_profile_kpi(store, "auto-csdn", out)
    assert snap is not None
    assert snap["channel"] == "csdn"
    assert snap["total_views"] == 556
    after = store.growth_diagnosis("auto-csdn")
    assert after["needs_kpi_refresh"] is False
    assert after["latest_kpi"]["channel"] == "csdn"


def test_muse_store_backlog_crud_and_purge(tmp_path):
    from deepheart.scheduling.muse_store import MuseStore

    _seed_bots(tmp_path, ("auto-csdn",))
    store = MuseStore(tmp_path)

    ch2 = store.upsert_backlog_item(
        "auto-csdn",
        series_key="deepheart-langchain",
        title="第 2 章：持久化浏览器会话与工具闭环",
        status="draft",
        priority=1,
        external_ref="171934175",
    )
    ch3 = store.upsert_backlog_item(
        "auto-csdn",
        series_key="deepheart-langchain",
        title="第 3 章：工具调度与结构化输出调优",
        status="pending",
        priority=2,
        external_ref="171933872",
    )
    # Upsert same active title should update instead of duplicating
    ch2_dup = store.upsert_backlog_item(
        "auto-csdn",
        title="第 2 章：持久化浏览器会话与工具闭环",
        details="使用 --mode publish_draft --article-id 171934175",
        status="draft",
        priority=1,
    )
    assert ch2_dup["item_id"] == ch2["item_id"]

    active = store.list_backlog_items("auto-csdn")
    assert [i["item_id"] for i in active] == [ch2["item_id"], ch3["item_id"]]

    done = store.update_backlog_item(
        "auto-csdn",
        ch2["item_id"],
        status="done",
        external_ref="https://blog.csdn.net/m0_59392335/article/details/171934175",
        result_note="已公开发布",
    )
    assert done["status"] == "done"
    assert [i["item_id"] for i in store.list_backlog_items("auto-csdn")] == [ch3["item_id"]]

    purged = store.purge_bot("auto-csdn")
    assert purged["backlog_items"] == 2
    assert store.list_backlog_items("auto-csdn", include_done=True) == []


def test_maybe_capture_owner_directive_persists_series_and_skips_simple_query(tmp_path):
    from deepheart.scheduling.muse_store import MuseStore
    from deepheart.workflows.muse import _maybe_capture_owner_directive

    _seed_bots(tmp_path, ("auto-csdn",))
    store = MuseStore(tmp_path)

    assert _maybe_capture_owner_directive(store, "auto-csdn", "查一下最近文章列表") is None
    assert store.list_backlog_items("auto-csdn") == []

    saved = _maybe_capture_owner_directive(
        store,
        "auto-csdn",
        "写 DeepHeart 的 LangChain 从0到1系列教程，分成几章陆续发到 CSDN",
    )
    assert saved is not None
    assert saved["source"] == "owner_chat"
    assert "LangChain" in saved["title"]
    assert len(store.list_backlog_items("auto-csdn")) == 1


def test_draft_article_schema_and_solve_step_contract():
    from pydantic import ValidationError
    from deepheart.workflows.muse import MuseSolveStep, _DraftArticleOutput

    step = MuseSolveStep(
        action="draft_article",
        project="csdn-poster",
        article_filename="drafts/ch3.md",
        article_brief="紧接第2章，手把手写结构化输出与工具调度",
    )
    assert step.action == "draft_article"
    assert step.article_filename == "drafts/ch3.md"

    try:
        _DraftArticleOutput(title="太短的文章标题测试", summary="这是一个大于二十个字符的摘要描述文本", tags=["LangChain"], markdown="过短的正文")
    except ValidationError:
        pass
    else:
        raise AssertionError("Expected ValidationError for shallow markdown")

    ok = _DraftArticleOutput(
        title="从 0 到 1 掌握 DeepHeart 与 LangChain（第 3 章）",
        summary="紧接第 2 章持久化浏览器会话，手把手实现结构化输出约束、工具选择防超时与端到端校验闭环。",
        tags=["LangChain", "DeepHeart"],
        markdown="详细工程实战教程内容。\n" * 120,
    )
    assert len(ok.markdown) >= 1200


def test_quota_exhausted_health_classification_and_run_muse_public_errors(tmp_path, monkeypatch):
    from threading import Event
    from deepheart.entrypoints.web.service import WebControlService
    from deepheart.runtime.acp import AcpQuotaError
    from deepheart.scheduling.muse_store import MuseStore
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.bot_health import describe_incident_repair, sweep_bot_health
    from deepheart.workflows.model_calls import ControllerModels
    from deepheart.workflows.muse import run_muse
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

    tmp_path.chmod(0o700)
    _seed_bots(tmp_path, ("dafeiyu",))
    stores = SQLiteRuntimeStores(tmp_path)
    queue = queue_for(tmp_path, stores=stores)

    # 1) run_muse catches AcpQuotaError cleanly with clear ⚠️ message
    queue.submit(
        {
            "kind": "connection",
            "bot_id": "dafeiyu",
            "request": "继续申请",
            "tool_call": {"tool": "muse.solve", "arguments": {"goal": "继续申请"}},
        },
        task_id="quota-task-1",
        pool="light",
    )
    lease = queue.claim("w-q1", pool="light", lease_seconds=30)
    assert lease is not None
    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AcpQuotaError("模型额度已用尽（预计 1h41m 后重置），请等待重置或在控制台切换其他模型/账号。")
        ),
    )
    failed = run_muse(tmp_path, stores, queue, lease, Event())
    assert failed.status == "failed"
    assert failed.result["public_error"].startswith("⚠️ 模型额度已用尽")

    # 2) sweep_bot_health marks task as quota_exhausted with 0 self-heal events and Web UI headline
    report = sweep_bot_health(tmp_path, stores=stores, bot_id="dafeiyu", now=time.time())
    assert report["healed"] == 0
    inc = MuseStore(tmp_path).get_health_incident("task:dafeiyu")
    assert inc is not None
    assert inc["error_code"] == "quota_exhausted"
    assert inc["status"] == "needs_boss"
    assert inc["max_heal_attempts"] == 0
    assert not any(t.payload.get("event_kind") == "health_self_heal" for t in queue.active_tasks())
    repair = describe_incident_repair(inc, state_dir=tmp_path)
    assert repair["platform_label"] == "模型额度已用尽"
    assert repair["login_url"] is None

    svc = WebControlService(tmp_path, stores=stores)
    try:
        snap = svc.office_live(now=time.time())
        dafeiyu_snap = next(b for b in snap["bots"] if b["bot_id"] == "dafeiyu")
        assert dafeiyu_snap["health"]["headline"] == "模型额度已用尽"
        assert dafeiyu_snap["activity_label"] == "模型额度已用尽"
    finally:
        svc.close()

    # 3) Non-quota plain-text ACP output includes redacted model reply preview
    queue.submit(
        {
            "kind": "connection",
            "bot_id": "dafeiyu",
            "request": "继续",
            "tool_call": {"tool": "muse.solve", "arguments": {"goal": "继续"}},
        },
        task_id="preview-task-2",
        pool="light",
    )
    lease2 = queue.claim("w-q2", pool="light", lease_seconds=30)
    assert lease2 is not None
    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            ValueError("ACP output did not contain a valid JSON object (preview: Refused due to policy with sk-secretkey1234567890)")
        ),
    )
    failed2 = run_muse(tmp_path, stores, queue, lease2, Event())
    assert failed2.status == "failed"
    assert "模型回复摘要" in failed2.result["public_error"]
    assert "sk-secretkey1234567890" not in failed2.result["public_error"]


def test_acp_pass_clears_stale_model_and_quota_incidents_and_prevents_reopen(tmp_path):
    from datetime import datetime, timezone
    from deepheart.scheduling.muse_store import MuseStore
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.bot_health import resolve_acp_recovered_incidents, sweep_bot_health
    from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

    tmp_path.chmod(0o700)
    _seed_bots(tmp_path, ("dafeiyu",))
    stores = SQLiteRuntimeStores(tmp_path)
    queue = queue_for(tmp_path, stores=stores)
    muse = MuseStore(tmp_path)

    past_ts = time.time() - 600.0
    hb = muse.upsert_heartbeat("dafeiyu", "自主调研", 60, mode="autonomous", now=past_ts)
    muse.record_run(hb["id"], status="failed", summary="ValueError: ACP output did not contain a valid JSON object", now=past_ts)

    queue.submit({"kind": "connection", "bot_id": "dafeiyu", "request": "q"}, task_id="acp-fail-task-1", pool="light")
    lease = queue.claim("w-acp-1", pool="light", lease_seconds=30)
    assert lease is not None
    queue.fail(lease, "AcpQuotaError: 模型额度已用尽", public_summary="⚠️ 模型额度已用尽")

    # 1) Initial sweep opens both hb:dafeiyu and task:dafeiyu
    r1 = sweep_bot_health(tmp_path, stores=stores, bot_id="dafeiyu", now=time.time() - 60.0)
    assert r1["open_incidents"] == 2

    # 2) Passing ACP resolves stale model/quota incidents and subsequent sweep does NOT re-open them
    cleared = resolve_acp_recovered_incidents(tmp_path)
    assert cleared == 2
    assert muse.list_health_incidents(bot_id="dafeiyu", include_resolved=False) == []
    r2 = sweep_bot_health(tmp_path, stores=stores, bot_id="dafeiyu", now=time.time())
    assert r2["sick_count"] == 0
    assert r2["open_incidents"] == 0

    # 3) Timestamp guard: open ACP failure older than acp_config.json verified_at auto-resolves on sweep
    muse.record_health_failure(
        "hb:dafeiyu",
        bot_id="dafeiyu",
        source_kind="heartbeat",
        source_id=str(hb["id"]),
        error_code="hb_failed",
        summary="ValueError: ACP output did not contain a valid JSON object",
        max_heal_attempts=1,
        now=past_ts,
    )
    verified_iso = datetime.fromtimestamp(time.time() + 10.0, tz=timezone.utc).isoformat()
    (tmp_path / "acp_config.json").write_text(
        json.dumps({
            "agents": [{
                "agent_id": "agy",
                "command": ["agy", "acp"],
                "authorization": {
                    "credential_id": "acpcred_test",
                    "auth_method_id": "terminal-login",
                    "auth_method_name": "terminal",
                    "authorized_at": verified_iso,
                    "verified_at": verified_iso,
                    "status": "authorized",
                },
            }],
        }),
        encoding="utf-8",
    )
    r3 = sweep_bot_health(tmp_path, stores=stores, bot_id="dafeiyu", now=time.time())
    assert r3["sick_count"] == 0
    assert r3["open_incidents"] == 0

    # 4) WebControlService.office_live() also exits 'error' state cleanly after ACP recovery
    from deepheart.entrypoints.web.service import WebControlService
    svc = WebControlService(tmp_path, stores=stores)
    try:
        snap = svc.office_live(now=time.time())
        assert snap["summary"]["error"] == 0
        assert snap["summary"]["sick"] == 0
        dafeiyu_snap = next(b for b in snap["bots"] if b["bot_id"] == "dafeiyu")
        assert dafeiyu_snap["state"] != "error"
    finally:
        svc.close()




