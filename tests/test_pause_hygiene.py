from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone

from test_conversations import enrolled

from deepheart.bots.registry import BotCard
from deepheart.capabilities.mcp_accounts import digest
from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.scheduler import queue_for
from deepheart.workflows import message_routing
from deepheart.workflows.pause_hygiene import sweep_paused_tasks
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def _set_task_event_time(queue, task_id: str, epoch: float) -> None:
    iso = datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    with queue._db.write() as conn:
        conn.execute("UPDATE task_events SET recorded_at = ? WHERE task_id = ?", (iso, task_id))


def _seed_active_bot(reg, bot_id: str = "analyst") -> None:
    reg.register(
        BotCard(
            bot_id=bot_id,
            name=bot_id.title(),
            duty="Test duty",
            system_prompt="Prompt",
            tools=("web_search",),
            permissions=frozenset(),
        )
    )


def test_pause_hygiene_expires_malformed_inactive_and_reserved_tasks(tmp_path):
    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    reg = stores.registry()
    _seed_active_bot(reg, "analyst")
    reg.register(
        BotCard(
            bot_id="archived-bot",
            name="归档助手",
            duty="已归档",
            system_prompt="Prompt",
            tools=(),
            permissions=frozenset(),
        )
    )
    reg.set_archived("archived-bot", True)

    q = queue_for(state, stores=stores)
    now = 1_800_000_000.0

    def pause_at(tid: str, bot_id: str, detail: dict, ts: float, *, reserve: bool = False):
        q.submit({"kind": "assistance", "bot_id": bot_id, "request": tid}, task_id=tid, pool="light")
        lease = q.claim("w1", pool="light")
        if reserve:
            q.reserve_delivery(lease, {"op": "send"}, steer_version=0)
        q.pause(lease, detail)
        _set_task_event_time(q, tid, ts)

    # 1. Interactive pause > 2h -> expired; < 2h -> kept
    pause_at("inter-old", "analyst", {"kind": "browser_login", "session_name": "x"}, now - 7205)
    pause_at("inter-new", "analyst", {"kind": "clarification", "summary": "Which repo?"}, now - 600)

    # 2. Approval pause > 24h -> expired; < 24h -> kept
    action = {"kind": "retry_discovery", "name": "mail", "task": "app-old"}
    pause_at(
        "app-old",
        "analyst",
        {"kind": "approval_required", "summary": "Old", "action": action, "action_sha256": "a" * 64},
        now - 86405,
    )
    pause_at(
        "app-fresh",
        "analyst",
        {"kind": "approval_required", "summary": "Fresh", "action": action, "action_sha256": "b" * 64},
        now - 1800,
    )

    # 3. Malformed pause > 5m -> malformed_pause; < 5m -> kept
    pause_at("mal-old", "analyst", {"summary": "no kind"}, now - 360)
    pause_at("mal-fresh", "analyst", {"kind": "approval_required", "summary": "missing sha"}, now - 30)

    # 4. Archived bot -> bot_inactive
    pause_at("arch-1", "archived-bot", {"kind": "clarification", "summary": "hi"}, now - 60)

    # 5. Reserved irreversible delivery -> NEVER auto-cancelled even past TTL
    pause_at("reserved-1", "analyst", {"kind": "clarification", "summary": "reserved"}, now - 90000, reserve=True)

    cancelled = {item["task_id"]: item["reason"] for item in sweep_paused_tasks(state, stores=stores, now=now)}
    assert cancelled == {
        "inter-old": "expired",
        "app-old": "expired",
        "mal-old": "malformed_pause",
        "arch-1": "bot_inactive",
    }
    assert q.get("inter-old").error == "auto_cancelled:expired"
    assert q.get("inter-new").status == "paused"
    assert q.get("app-fresh").status == "paused"
    assert q.get("mal-fresh").status == "paused"
    assert q.get("reserved-1").status == "paused"


def test_pause_hygiene_cancels_already_satisfied_obsolete_and_superseded(tmp_path):
    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    reg = stores.registry()
    _seed_active_bot(reg, "analyst")
    reg.register(
        BotCard(
            bot_id="specialist-1",
            name="专家",
            duty="专职",
            system_prompt="Prompt",
            tools=(),
            permissions=frozenset(),
        )
    )
    ms = MuseStore(state)
    ms.upsert_heartbeat("analyst", "check", 60, mode="autonomous", active_start_hour=0, active_end_hour=24)

    cap_reg = CapabilityRegistry(state)
    doc = "---\nname: cap-granted\ndescription: demo\n---\nBody"
    version_a = hashlib.sha1(doc.encode()).hexdigest()
    cand_a = {
        "id": "skill/cap-granted",
        "kind": "skill",
        "name": "cap-granted",
        "provider": "local",
        "source": "src",
        "revision": version_a,
        "permission": "read",
    }
    obs_a = cap_reg.observe(cand_a)
    cap_reg.set_state(obs_a["id"], obs_a["version"], "registered", generation=obs_a["generation"])
    cap_reg.set_grant(obs_a["id"], obs_a["version"], "analyst", "local", True, generation=obs_a["generation"] + 1)

    cand_b = {**cand_a, "name": "cap-disabled"}
    obs_b = cap_reg.observe(cand_b)
    cap_reg.set_state(obs_b["id"], obs_b["version"], "disabled", generation=obs_b["generation"])

    q = queue_for(state, stores=stores)
    now = 1_800_000_000.0

    def pause_at(tid: str, detail: dict, ts: float, *, chat: bool = True):
        payload = {"kind": "assistance", "bot_id": "analyst", "request": tid}
        if chat:
            payload["chat_context"] = {"inbound": f"qq:{tid}"}
        q.submit(payload, task_id=tid, pool="light")
        lease = q.claim("w1", pool="light")
        q.pause(lease, detail)
        _set_task_event_time(q, tid, ts)

    # Already satisfied heartbeat
    pause_at(
        "hb-dup",
        {
            "kind": "approval_required",
            "summary": "Enable heartbeat",
            "action": {"kind": "enable_heartbeat", "bot_id": "analyst", "mode": "autonomous"},
            "action_sha256": "a" * 64,
        },
        now - 30,
    )
    # Already satisfied specialist
    pause_at(
        "spec-dup",
        {
            "kind": "approval_required",
            "summary": "Create specialist",
            "action": {"kind": "create_specialist", "recipient": {"bot_id": "specialist-1"}},
            "action_sha256": "b" * 64,
        },
        now - 30,
    )
    # Already registered + granted capability
    pause_at(
        "cap-ok",
        {
            "kind": "approval_required",
            "summary": "Grant cap",
            "action": {
                "kind": "grant_capability",
                "registry": {"id": obs_a["id"], "version": obs_a["version"], "scope": digest(["analyst", "local"])},
            },
            "action_sha256": "c" * 64,
        },
        now - 30,
    )
    # Disabled capability
    pause_at(
        "cap-off",
        {
            "kind": "approval_required",
            "summary": "Enable disabled cap",
            "action": {
                "kind": "enable_capability",
                "registry": {"id": obs_b["id"], "version": obs_b["version"], "scope": digest(["analyst", "local"])},
            },
            "action_sha256": "d" * 64,
        },
        now - 30,
    )
    # Duplicate browser_login -> older superseded, newer kept
    pause_at("x-login-1", {"kind": "browser_login", "session_name": "x"}, now - 120)
    pause_at("x-login-2", {"kind": "browser_login", "session_name": "x"}, now - 20)
    # Duplicate clarification in same channel -> older superseded, newer kept
    pause_at("clar-1", {"kind": "clarification", "summary": "First"}, now - 90)
    pause_at("clar-2", {"kind": "clarification", "summary": "Second"}, now - 10)

    cancelled = {item["task_id"]: item["reason"] for item in sweep_paused_tasks(state, stores=stores, now=now)}
    assert cancelled == {
        "hb-dup": "already_satisfied",
        "spec-dup": "already_satisfied",
        "cap-ok": "already_satisfied",
        "cap-off": "obsolete_capability",
        "x-login-1": "superseded",
        "clar-1": "superseded",
    }
    assert q.get("x-login-2").status == "paused"
    assert q.get("clar-2").status == "paused"


def test_auto_cancelled_chat_task_retires_silently_without_chat_reply(tmp_path):
    chat, _binding, _ = enrolled(tmp_path)
    q = queue_for(tmp_path)

    # 1. Auto-cancelled chat task -> inbox finished silently, NO "任务已取消。" reply
    auto_key = chat.receive("qqapp", "owner", "m-auto", "帮我登录 X")
    chat.pin(auto_key, {"bot": "analyst", "ref": None})
    chat.submitted(auto_key)
    q.submit({"kind": "connection", "bot_id": "analyst", "chat_context": {"inbound": auto_key}}, task_id=auto_key, pool="light")
    lease_auto = q.claim("w1", pool="light")
    q.pause(lease_auto, {"kind": "browser_login", "session_name": "x"})
    _set_task_event_time(q, auto_key, time.time() - 8000)

    # 2. Manually cancelled chat task -> still sends "任务已取消。"
    manual_key = chat.receive("qqapp", "owner", "m-manual", "帮我干另一件事")
    chat.pin(manual_key, {"bot": "analyst", "ref": None})
    chat.submitted(manual_key)
    q.submit({"kind": "assistance", "bot_id": "analyst", "chat_context": {"inbound": manual_key}}, task_id=manual_key, pool="light")
    q.cancel(manual_key)

    sweep_paused_tasks(tmp_path)
    message_routing.collect(chat, type("Channels", (), {"status": staticmethod(q.get)})())

    with chat.db.connect() as con:
        states = dict(con.execute("SELECT id, state FROM chat_inbox").fetchall())
        replies = dict(con.execute("SELECT inbound, content FROM chat_replies").fetchall())

    assert states[auto_key] == "done"
    assert auto_key not in replies
    assert states[manual_key] == "done"
    assert replies[manual_key] == "任务已取消。"


def test_pause_hygiene_keeps_enable_heartbeat_approval_when_schedule_changes(tmp_path):
    state = tmp_path / "state"
    stores = SQLiteRuntimeStores(state)
    _seed_active_bot(stores.registry(), "analyst")
    ms = MuseStore(state)
    now = 1_700_000_000.0
    ms.upsert_heartbeat(
        "analyst",
        prompt="自主运营",
        interval_minutes=180,
        mode="autonomous",
        active_start_hour=9,
        active_end_hour=23,
        now=now,
    )
    q = queue_for(state)
    q.submit({"kind": "connection", "bot_id": "analyst"}, task_id="hb-change", pool="light")
    lease = q.claim("w1", pool="light")
    q.pause(
        lease,
        {
            "kind": "approval_required",
            "summary": "Switch schedule to 24/7",
            "action": {
                "kind": "enable_heartbeat",
                "bot_id": "analyst",
                "mode": "autonomous",
                "active_start_hour": 0,
                "active_end_hour": 24,
                "interval_minutes": 60,
            },
            "action_sha256": "c" * 64,
        },
    )
    _set_task_event_time(q, "hb-change", now - 20)

    cancelled = sweep_paused_tasks(state, stores=stores, now=now)
    assert cancelled == []
    assert q.get("hb-change").status == "paused"
