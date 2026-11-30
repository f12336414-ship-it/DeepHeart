import sqlite3
import time
from itertools import count

import pytest

from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.scheduling.scheduler import queue_for


def test_existing_database_enables_qq_files_and_keeps_simulated_prompts_scoped(tmp_path):
    # Reopen a database which already contains the Weixin-only view used by previous releases.
    with sqlite3.connect(tmp_path / "notifications.sqlite") as db:
        db.execute("CREATE VIEW chat_document_turns AS SELECT 1 AS id WHERE 0")
    chat = Conversations(tmp_path)
    for peer in ("owner", "other-owner"):
        chat.configure(peer, "app", peer, ["office", "other"], new_binding=("office", b"sealed"))
    with chat.db.connect() as con:
        assert not con.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_document_turns'").fetchone()
        version = con.execute("PRAGMA schema_version").fetchone()[0]
    deliveries = Notifications(tmp_path)
    with deliveries.db.connect() as con:
        assert con.execute("PRAGMA schema_version").fetchone()[0] == version

    def turn(text, peer="owner", bot="office", *, simulated=False):
        key = chat.receive("app", peer, text, text, simulated=simulated)
        chat.pin(key, {"bot": bot})
        chat.submitted(key)
        return key

    private = turn("原来的工作数据")
    chat.reply(private, "成果", bot="office", file_artifact="private-file")
    rid = identity("reply", private, "final")
    assert deliveries.claim(rid, 0, time.time(), lane="replies")["reply_to"] == "原来的工作数据"
    assert deliveries.begin_send(rid, 0, time.time())
    deliveries.finish(rid, 0, "accepted", receipt="original-receipt")
    simulated = turn("用本条数据生成表格", simulated=True)
    assert chat.document_inputs(simulated, "office") == [{"message": "用本条数据生成表格"}]
    assert chat.last_document_output(simulated, "office") is None
    chat.reply(simulated, "测试表格", bot="office", file_artifact="sim-file")
    rid = identity("reply", simulated, "final")
    claimed = deliveries.claim(rid, 0, time.time(), lane="replies")
    assert claimed["reply_to"] is None and claimed["file_artifact"] == "sim-file"
    assert deliveries.can_send_file(rid, 0)
    assert deliveries.begin_send(rid, 0, time.time())
    deliveries.finish(rid, 0, "accepted", receipt="proactive-receipt")
    assert not chat.document_authorized(simulated, "office")

    real = turn("把刚收到的文件转成 PDF")
    assert chat.last_document_output(real, "office") == (simulated, "sim-file")
    assert chat.document_inputs(real, "office") == [{"message": "原来的工作数据"}, {"message": "把刚收到的文件转成 PDF"}]
    assert chat.last_document_output(turn("读回文件", peer="other-owner"), "office") is None
    assert chat.last_document_output(turn("读回文件", bot="other"), "other") is None
    chat.reply(real, "转换完成", bot="office", file_artifact="converted")
    rid = identity("reply", real, "final")
    assert deliveries.claim(rid, 0, time.time(), lane="replies")
    chat.receive("app", "owner", "new", "/new")
    assert not deliveries.can_send_file(rid, 0)
    assert chat.last_document_output(turn("新会话读旧文件"), "office") is None


@pytest.mark.parametrize("rewind", [0, 70])
def test_weixin_file_followup_uses_only_delivered_files_within_current_scope(tmp_path, monkeypatch, rewind):
    ticks = count(int(time.time()))
    shift = 0
    monkeypatch.setattr(time, "time", lambda: float(next(ticks)) - shift)
    chat = Conversations(tmp_path)
    deliveries = Notifications(tmp_path)
    for peer in ("owner", "colleague"):
        chat.configure(peer, "app", peer, ["office", "other"], channel="weixin", new_binding=("office", b"sealed"))

    def turn(message_id, peer="owner", bot="office", context=b"platform-token"):
        key = chat.receive("app", peer, message_id, "整理材料", channel="weixin", sealed_context=context)
        chat.pin(key, {"bot": bot})
        chat.submitted(key)
        return key

    def accept(key):
        reply = identity("reply", key, "final")
        assert deliveries.claim(reply, 0, time.time(), lane="replies")
        assert deliveries.begin_send(reply, 0, time.time())
        deliveries.finish(reply, 0, "accepted", receipt="platform-" + reply)

    previous = turn("draft")
    chat.reply(previous, "附件", "office", file_artifact="old-artifact")
    accept(previous)
    newer = turn("update")
    chat.reply(newer, "附件", "office", file_artifact="new-artifact")
    shift += rewind
    followup = turn("read")
    expected = (previous, "old-artifact")
    assert chat.last_document_output(followup, "office") == expected
    accept(newer)
    assert chat.last_document_output(followup, "office") == expected
    latest = turn("read-again")
    assert chat.last_document_output(latest, "office") == (newer, "new-artifact")
    assert chat.last_document_output(latest, "other") is None
    assert chat.last_document_output(turn("other-bot", bot="other"), "other") is None
    assert chat.last_document_output(turn("other-person", peer="colleague"), "office") is None
    assert chat.last_document_output(turn("unverified", context=None), "office") is None
    with chat.db.write() as con:
        con.execute("UPDATE chat_inbox SET expires=0 WHERE id=?", (newer,))
    assert chat.last_document_output(latest, "office") == expected
    shift += rewind
    chat.receive("app", "owner", "reset", "/new", channel="weixin", sealed_context=b"reset-token")
    assert chat.last_document_output(latest, "office") is None
    assert chat.last_document_output(turn("new-chat"), "office") is None


def test_weixin_reset_hides_old_materials_even_if_clock_moves_back(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    chat = Conversations(tmp_path)
    chat.configure("owner", "app", "owner", ["office"], channel="weixin", new_binding=("office", b"sealed"))
    received = chat.receive("app", "owner", "photo", "材料", channel="weixin", sealed_context=b"context",
                            materials=[("报告.txt", "仅限上一轮")])
    assert chat.current_materials(received)
    now -= 5
    chat.receive("app", "owner", "cut", "/new", channel="weixin", sealed_context=b"context")
    assert chat.current_materials(received) == []
    chat.pin(received, {"bot": "office"})
    chat.submitted(received)
    assert not chat.document_authorized(received, "office")
    fresh = chat.receive("app", "owner", "fresh", "新任务", channel="weixin", sealed_context=b"context")
    chat.pin(fresh, {"bot": "office"})
    assert chat.document_inputs(fresh, "office") == [{"message": "新任务"}]


def test_browser_file_followup_is_scoped_to_owner_conversation_bot_and_submission_cursor(tmp_path):
    queue = queue_for(tmp_path)

    def submit(key="room", owner="alice", bot="office", **extra):
        payload = {"kind": "assistance", "bot_id": bot, "web_dialog": {"key": key, "owner": owner}, **extra}
        return queue.submit(payload).task_id

    def publish(expected_id, result):
        lease = queue.claim("office-worker", pool="light")
        assert lease.task.task_id == expected_id
        queue.finish(lease, result)

    first = submit()
    publish(first, {"file_artifact": "first-file"})
    foreign = submit(owner="bob")
    publish(foreign, {"file_artifact": "foreign"})
    other_bot = submit(bot="other")
    publish(other_bot, {"file_artifact": "other-bot"})
    mobile = submit(chat_context={"inbound": "weixin"})
    publish(mobile, {"file_artifact": "mobile-only"})
    missing = submit()
    publish(missing, {"summary": "正在等材料"})
    later = submit()
    queued_before_completion = submit()
    publish(later, {"file_artifact": "second-file"})
    assert queue.last_document_output(queued_before_completion, "office") == (first, "first-file")
    assert queue.last_document_output(submit(), "office") == (later, "second-file")
    assert queue.last_document_output(queued_before_completion, "other") is None
    assert queue.last_document_output(submit(key="reset-room"), "office") is None
    assert queue.last_document_output(submit(owner="charlie"), "office") is None
    assert queue.last_document_output(mobile, "office") is None
