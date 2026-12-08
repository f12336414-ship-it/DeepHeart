"""Regression tests for stale proactive push filtering, uncertain Bot disambiguation, and login-link resend."""

from __future__ import annotations

import json
import sqlite3
import time
from threading import Event

from deepheart.bots.registry import BotCard
from deepheart.entrypoints.channels import LocalChannels
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.workflows import message_routing
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.model_calls import ControllerModels


def _seed_qq_chat(state_dir) -> tuple[LocalChannels, Conversations, str]:
    channels = LocalChannels(state_dir)
    RelayEngine(state_dir).require_readonly_bot("analyst")
    channels.stores.registry().register(
        BotCard(
            bot_id="dafeiyu",
            name="派大星",
            duty="X 平台运营与日常互动",
            system_prompt="你是派大星。",
        )
    )
    channels.stores.registry().register(
        BotCard(
            bot_id="auto-csdn",
            name="CSDN助手",
            duty="编写并发布技术教程到 CSDN",
            system_prompt="你是 CSDN 助手。",
            tools=(),
            permissions=frozenset(),
        )
    )
    store = Conversations(state_dir)
    binding = identity("analyst", "qq", "qq-app", "owner")
    sealed = GrantCipher(state_dir).seal("analyst", "qq", "api.bot.qq.com", binding, ["qq-app", "secret", "owner"])
    store.configure(binding, "qq-app", "owner", ["analyst", "dafeiyu", "auto-csdn"], channel="qq", new_binding=("analyst", sealed))
    return channels, store, binding


def _accept_reply(state_dir, inbound_id: str, *, accepted_at: float, phase: str = "final") -> None:
    notif = Notifications(state_dir)
    rid = identity("reply", inbound_id, phase)
    assert notif.claim(rid, 0, accepted_at, "replies")
    assert notif.begin_send(rid, 0, accepted_at)
    notif.finish(rid, 0, "accepted", receipt=f"rcpt-{rid}")
    with notif.db.write() as con:
        con.execute("UPDATE deliveries SET accepted_at=? WHERE id=?", (accepted_at, rid))


def _emit_proactive_heartbeat(state_dir, *, binding: str, bot_id: str, summary: str, sent_at: float, uid: int) -> None:
    muse = MuseStore(state_dir)
    hb = muse.upsert_heartbeat(bot_id, "自主运营", 60, binding=binding, channel="qq", mode="autonomous", now=sent_at - 10)
    muse.log_activity(bot_id, heartbeat_id=hb["id"], action_type="reply", goal="engage", status="ok", summary=summary, now=sent_at)
    notif = Notifications(state_dir)
    delivery_id = notif.enqueue_proactive(f"heartbeat:{hb['id']}", binding, summary, uid=uid)
    assert notif.claim(delivery_id, 0, sent_at, "notifications")
    assert notif.begin_send(delivery_id, 0, sent_at)
    notif.finish(delivery_id, 0, "accepted", receipt=f"pro-{uid}")
    with notif.db.write() as con:
        con.execute("UPDATE deliveries SET accepted_at=? WHERE id=?", (sent_at, delivery_id))


def test_stale_proactive_message_does_not_hijack_after_newer_replies(tmp_path):
    _channels, store, binding = _seed_qq_chat(tmp_path)
    t0 = time.time() - 1800.0
    _emit_proactive_heartbeat(
        tmp_path,
        binding=binding,
        bot_id="dafeiyu",
        summary="刚刚在 X 发了一篇回复：https://x.com/vsachar/status/1",
        sent_at=t0,
        uid=1,
    )

    k_immediate = store.receive("qq-app", "owner", "m-imm", "再给出链接", channel="qq")
    immediate_pro = store.recent_proactive_messages(k_immediate)
    assert len(immediate_pro) == 1
    assert immediate_pro[0]["bot"] == "dafeiyu"

    # Simulate a later conversation turn with @auto-csdn
    t1 = t0 + 600.0
    k_csdn = store.receive("qq-app", "owner", "m-csdn", "@auto-csdn 发一篇 CSDN 教程", channel="qq")
    store.pin(k_csdn, {"entry_bot": "auto-csdn", "bot": "auto-csdn", "ref": None})
    store.submitted(k_csdn)
    store.reply(k_csdn, "需要登录 CSDN。", "auto-csdn", None, "pause-1", web_form=True)
    _accept_reply(tmp_path, k_csdn, accepted_at=t1, phase="pause-1")

    # Follow-up message arrives AFTER t1 -> stale t0 proactive push must be ignored!
    k_after = store.receive("qq-app", "owner", "m-after", "再给出链接", channel="qq")
    assert store.recent_proactive_messages(k_after) == []

    # A strictly newer proactive push at t2 > t1 IS visible again
    t2 = time.time() + 10.0
    _emit_proactive_heartbeat(
        tmp_path,
        binding=binding,
        bot_id="dafeiyu",
        summary="刚又在 X 发了一条新回复",
        sent_at=t2,
        uid=2,
    )
    k_latest = store.receive("qq-app", "owner", "m-latest", "链接呢", channel="qq")
    with store.db.write() as con:
        con.execute("UPDATE chat_inbox SET created=? WHERE id=?", (t2 + 1.0, k_latest))
    latest_pro = store.recent_proactive_messages(k_latest)
    assert len(latest_pro) == 1
    assert latest_pro[0]["bot"] == "dafeiyu"


def test_ambiguous_followup_with_multiple_active_bots_asks_user_to_choose_and_resends_login_link(tmp_path, monkeypatch):
    channels, store, _binding = _seed_qq_chat(tmp_path)

    # 1) auto-csdn has a paused browser_login task + live web_form link in chat
    k_csdn = store.receive("qq-app", "owner", "p-csdn", "@auto-csdn 发一篇 CSDN", channel="qq")
    store.pin(k_csdn, {"entry_bot": "auto-csdn", "bot": "auto-csdn", "ref": None})
    channels.queue.submit(
        {"kind": "connection", "bot_id": "auto-csdn", "request": "发一篇 CSDN", "chat_context": {"inbound": k_csdn}},
        task_id=k_csdn,
        pool="light",
    )
    lease = channels.queue.claim("w-csdn", pool="light")
    assert lease is not None
    channels.queue.pause(
        lease,
        {
            "kind": "browser_login",
            "url": "https://mp.csdn.net/mp_blog/creation/editor",
            "session_name": "csdn-net",
            "summary": "访问 CSDN 创作中心需要登录。",
        },
    )
    store.submitted(k_csdn)
    store.reply(k_csdn, "请先登录 CSDN。", "auto-csdn", None, "pause-1", web_form=True)
    _accept_reply(tmp_path, k_csdn, accepted_at=time.time() - 30.0, phase="pause-1")

    # 2) dafeiyu also spoke recently so both auto-csdn and dafeiyu are competing active bots
    k_x = store.receive("qq-app", "owner", "p-x", "@dafeiyu 继续发帖", channel="qq")
    store.pin(k_x, {"entry_bot": "dafeiyu", "bot": "dafeiyu", "ref": None})
    store.submitted(k_x)
    store.reply(k_x, "好嘞蟹老板！继续去 X 发帖啦！", "dafeiyu")
    _accept_reply(tmp_path, k_x, accepted_at=time.time() - 10.0)

    # Even if the intake model tries to silently hand off to dafeiyu, deterministic guard must ask user!
    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs: schema.model_validate(
            {
                "bot": "dafeiyu",
                "action": "dispatch",
                "tool": "",
                "arguments": {},
                "reply": "",
            }
        ),
    )

    k_ambig = store.receive("qq-app", "owner", "q-link", "再给出链接", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k_ambig, Event())
    with sqlite3.connect(tmp_path / "notifications.sqlite") as con:
        prompt_reply = con.execute("SELECT content FROM chat_replies WHERE inbound=?", (k_ambig,)).fetchone()
    assert prompt_reply is not None
    assert "你想让谁来处理" in prompt_reply[0]
    assert "CSDN助手（@auto-csdn）" in prompt_reply[0]
    assert "派大星（@dafeiyu）" in prompt_reply[0]

    # 3) User answers naturally "我再问csdn" -> resolves auto-csdn and resends live ?authorize=...#grant=... link!
    k_pick = store.receive("qq-app", "owner", "q-pick", "我再问csdn", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k_pick, Event())
    with sqlite3.connect(tmp_path / "notifications.sqlite") as con:
        row = con.execute("SELECT bot, content FROM chat_replies WHERE inbound=?", (k_pick,)).fetchone()
    assert row is not None
    assert row[0] == "auto-csdn"
    assert f"http://127.0.0.1:8765/?authorize={k_csdn}#grant=" in row[1]


def test_clarify_decision_attaches_bot_confirm_for_numeric_reply(tmp_path, monkeypatch):
    channels, store, _binding = _seed_qq_chat(tmp_path)

    def fake_clarify(self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs):
        if stage == "private-intake":
            return schema.model_validate(
                {
                    "bot": "analyst",
                    "action": "clarify",
                    "question": "请问您希望由「CSDN助手」(@auto-csdn) 还是「派大星」(@dafeiyu) 来处理？",
                }
            )
        raise AssertionError(f"Unexpected stage {stage}")

    monkeypatch.setattr(ControllerModels, "structured", fake_clarify)

    k1 = store.receive("qq-app", "owner", "c1", "帮我看看教程", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k1, Event())
    with sqlite3.connect(tmp_path / "notifications.sqlite") as con:
        row = con.execute("SELECT content FROM chat_replies WHERE inbound=?", (k1,)).fetchone()
    assert row is not None
    assert "1. CSDN助手（@auto-csdn）" in row[0]
    assert "2. 派大星（@dafeiyu）" in row[0]

    k2 = store.receive("qq-app", "owner", "c2", "1", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k2, Event())
    task = channels.status(k2)
    assert task.payload["bot_id"] == "auto-csdn"
    assert task.payload["request"] == "帮我看看教程"


def test_cold_start_ambiguous_handoff_prompts_bot_selection(tmp_path, monkeypatch):
    channels, store, _binding = _seed_qq_chat(tmp_path)

    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs: schema.model_validate(
            {
                "bot": "auto-csdn",
                "action": "dispatch",
                "tool": "",
                "arguments": {},
                "reply": "",
            }
        ),
    )

    k1 = store.receive("qq-app", "owner", "cold-1", "帮我发一篇文章", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k1, Event())
    with sqlite3.connect(tmp_path / "notifications.sqlite") as con:
        row = con.execute("SELECT content FROM chat_replies WHERE inbound=?", (k1,)).fetchone()
    assert row is not None
    assert "你想让谁来处理" in row[0]
    assert "CSDN助手（@auto-csdn）" in row[0]
    assert "派大星（@dafeiyu）" in row[0]


def test_clarify_with_numbered_candidates_does_not_duplicate_list(tmp_path, monkeypatch):
    channels, store, _binding = _seed_qq_chat(tmp_path)

    def fake_clarify(self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs):
        if stage == "private-intake":
            return schema.model_validate(
                {
                    "bot": "analyst",
                    "action": "clarify",
                    "question": "请问你想让哪个助手处理？\n1. 「派大星」(@dafeiyu)\n2. 「CSDN助手」(@auto-csdn)",
                }
            )
        raise AssertionError(stage)

    monkeypatch.setattr(ControllerModels, "structured", fake_clarify)
    k1 = store.receive("qq-app", "owner", "dup-1", "帮我看看", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k1, Event())
    with sqlite3.connect(tmp_path / "notifications.sqlite") as con:
        row = con.execute("SELECT content FROM chat_replies WHERE inbound=?", (k1,)).fetchone()
    assert row is not None
    assert "直接回复编号（如 1）或助手名称即可继续。" in row[0]
    assert row[0].count("@dafeiyu") == 1
    assert row[0].count("@auto-csdn") == 1


def test_repeated_numeric_choice_does_not_loop_into_bot_confirm_for_one(tmp_path, monkeypatch):
    channels, store, _binding = _seed_qq_chat(tmp_path)

    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs: schema.model_validate(
            {
                "bot": "analyst",
                "action": "dispatch",
                "tool": "muse.solve",
                "arguments": {"goal": json.loads(prompt)["request"]},
            }
        ),
    )

    # 1. Trigger bot_confirm on message 1
    k1 = store.receive("qq-app", "owner", "loop-1", "帮我处理这个任务", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k1, Event())

    # 2. User replies "1" -> resolves and dispatches task
    k2 = store.receive("qq-app", "owner", "loop-2", "1", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k2, Event())
    assert channels.status(k2).payload["request"] == "帮我处理这个任务"

    # 3. User replies "1" again (double-tap) -> acks in-flight choice instead of prompting "你想让谁来处理「1」"
    k3 = store.receive("qq-app", "owner", "loop-3", "1", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k3, Event())
    with sqlite3.connect(tmp_path / "notifications.sqlite") as con:
        r3 = con.execute("SELECT content FROM chat_replies WHERE inbound=?", (k3,)).fetchone()
    assert r3 is not None
    assert "你想让谁来处理「1」" not in r3[0]
    assert "刚才的选择" in r3[0]

    # 4. Standalone bare numeric reply far away from any confirm does not create a confirm loop
    standalone_dir = tmp_path / "standalone"
    standalone_dir.mkdir(parents=True, exist_ok=True)
    channels2, store2, _ = _seed_qq_chat(standalone_dir)
    k_alone = store2.receive("qq-app", "owner", "alone-1", "2", channel="qq")
    message_routing.dispatch(standalone_dir, store2, channels2, k_alone, Event())
    with sqlite3.connect(standalone_dir / "notifications.sqlite") as con:
        r_alone = con.execute("SELECT content FROM chat_replies WHERE inbound=?", (k_alone,)).fetchone()
    assert r_alone is not None
    assert "当前没有待确认的助手选择" in r_alone[0]


def test_short_followup_after_url_bot_confirm_preserves_url(tmp_path, monkeypatch):
    channels, store, _binding = _seed_qq_chat(tmp_path)

    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs: schema.model_validate(
            {
                "bot": "analyst",
                "action": "dispatch",
                "tool": "muse.solve",
                "arguments": {"goal": json.loads(prompt)["request"]},
            }
        ),
    )

    k1 = store.receive("qq-app", "owner", "url-1", "https://x.com/example/status/12345", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k1, Event())

    # User sends "这个帖子" instead of "1" -> URL from k1 is preserved
    k2 = store.receive("qq-app", "owner", "url-2", "这个帖子", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k2, Event())
    with sqlite3.connect(tmp_path / "notifications.sqlite") as con:
        raw_route = con.execute("SELECT route FROM chat_inbox WHERE id=?", (k2,)).fetchone()[0]
    confirm = json.loads(raw_route).get("bot_confirm")
    assert confirm is not None
    assert "https://x.com/example/status/12345" in confirm["request"]
    assert "这个帖子" in confirm["request"]

    k3 = store.receive("qq-app", "owner", "url-3", "1", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k3, Event())
    task = channels.status(k3)
    assert "https://x.com/example/status/12345" in task.payload["request"]
    assert "这个帖子" in task.payload["request"]


def test_short_affirmative_reply_to_last_bot_question_routes_directly(tmp_path, monkeypatch):
    channels, store, _binding = _seed_qq_chat(tmp_path)

    # Prior turns include analyst earlier, then dafeiyu ending with a yes/no question
    k_a = store.receive("qq-app", "owner", "hist-a", "@analyst 状态", channel="qq")
    store.pin(k_a, {"entry_bot": "analyst", "bot": "analyst", "ref": None})
    store.submitted(k_a)
    store.reply(k_a, "一切正常。", "analyst")
    _accept_reply(tmp_path, k_a, accepted_at=time.time() - 60.0)

    k_d = store.receive("qq-app", "owner", "hist-d", "你为什么只看github", channel="qq")
    store.pin(k_d, {"entry_bot": "analyst", "bot": "dafeiyu", "ref": None})
    store.submitted(k_d)
    store.reply(k_d, "蟹老板你想让我去别的平台（比如别的赏金网站）也看看吗？", "dafeiyu")
    _accept_reply(tmp_path, k_d, accepted_at=time.time() - 15.0)

    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda self, schema, system, prompt, stopping, adapter, *, stage, long_form=False, **kwargs: schema.model_validate(
            {
                "bot": "dafeiyu",
                "action": "dispatch",
                "tool": "",
                "arguments": {},
                "reply": "",
            }
        ),
    )

    k_yes = store.receive("qq-app", "owner", "yes-1", "是的", channel="qq")
    message_routing.dispatch(tmp_path, store, channels, k_yes, Event())
    task = channels.status(k_yes)
    assert task.payload["bot_id"] == "dafeiyu"
    assert task.payload["request"] == "是的"



