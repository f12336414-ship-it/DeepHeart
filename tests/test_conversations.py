import asyncio
import os
import time
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from fastbot.capabilities.mailbox import MailboxReadError, read_message
from fastbot.capabilities.notifications.qq import QQApiClient, SendFailure, send_qq
from fastbot.capabilities.notifications.qq_inbound import quoted_message
from fastbot.entrypoints import conversations as chat_cli
from fastbot.entrypoints.notify_pair import bind
from fastbot.scheduling.conversations import Conversations
from fastbot.scheduling.notification_queue import NotificationQueue
from fastbot.scheduling.notifications import Notifications, identity
from fastbot.workflows import message_routing, notifications


def test_followup_uses_uid_from_a_delivered_list_and_reuses_the_entry_decision(tmp_path, monkeypatch):
    from fastbot.workflows.connector_selection import select_tool

    c, binding, _ = enrolled(tmp_path)
    first = c.receive("qqapp", "owner", "m1", "最新的邮件是什么")
    c.pin(first, {"bot": "mail", "ref": None})
    c.submitted(first)
    source = dict(
        provider="example.org",
        account="account",
        endpoint="mail.example.org",
        username_format="%EMAILADDRESS%",
        validity=8,
        uids=[42],
    )
    task = SimpleNamespace(
        status="completed",
        payload={"kind": "connection"},
        result={"tool": "imap.read_inbox", "summary": "one email", "mail_source": source},
    )
    message_routing.collect(c, SimpleNamespace(status=lambda _: task))
    mid = c.receive("qqapp", "owner", "m2", "内容呢")
    assert c.context(c.message(mid)) == []
    ns = Notifications(tmp_path)
    rid = identity("reply", first, "final")
    ns.claim(rid, 0, time.time(), "replies")
    ns.finish(rid, 0, "accepted", receipt="platform-reply")
    # New follow-up arrives after the user saw the listing.
    mid = c.receive("qqapp", "owner", "m3", "展开刚才那封")
    (item,) = c.context(c.message(mid))
    assert item["ref"]
    call = {"tool": "imap.read_message", "arguments": {"field": "content"}}
    c.pin(mid, {"bot": "mail", "ref": item["ref"], "call": call})
    assert c.mail_source(mid, "mail", item["ref"])["uid"] == 42
    task = SimpleNamespace(
        task_id=mid,
        payload={
            "bot_id": "mail",
            "request": "展开刚才那封",
            "chat_context": {"inbound": mid, "ref": item["ref"]},
        },
    )
    assert select_tool(tmp_path, None, task, Event()) == call
    other, _, _ = enrolled(tmp_path, "other", "otherbot")
    oid = other.receive("qqapp", "other", "m3", "内容")
    other.pin(oid, {"bot": "otherbot", "ref": item["ref"], "call": call})
    with pytest.raises(ValueError):
        other.mail_source(oid, "otherbot", item["ref"])


def test_processing_reply_only_once_for_slow_request(tmp_path):
    c, binding, _ = enrolled(tmp_path)
    mid = c.receive("qqapp", "owner", "m1", "内容呢")
    with c.db.write() as conn:
        conn.execute("UPDATE chat_inbox SET created=created-10 WHERE id=?", (mid,))
    c.acknowledge_waiting()
    c.acknowledge_waiting()
    with c.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM chat_replies WHERE inbound=?", (mid,)).fetchone()[0] == 1
    c.pin(mid, {"bot": "mail", "ref": None})
    c.reply(mid, "正文", "mail")
    with c.db.connect() as conn:
        assert [r[0] for r in conn.execute("SELECT state FROM deliveries ORDER BY rowid")] == [
            "cancelled",
            "pending",
        ]


def enrolled(root, recipient="owner", bot="mail"):
    plan = SimpleNamespace(endpoint="mail.example.org", username_format="%EMAILADDRESS%")
    result = SimpleNamespace(app_id="qqapp", client_secret="fake", user_openid=recipient)
    sub = bind(root, bot, "example.org", "account", plan, (8, 20), result)
    binding = identity(bot, "qq", "qqapp", recipient)
    store = Conversations(root)
    store.configure(binding, "qqapp", recipient, [bot, "analyst"])
    return store, binding, sub


def test_two_notices_quote_and_visible_marker_isolation(tmp_path):
    c, binding, sub = enrolled(tmp_path)
    assert c.receive("qqapp", "stranger", "p1", "hello") is None
    notices = Notifications(tmp_path)
    (s,) = notices.subscriptions()
    notices.commit_page(s, 8, [21, 22])
    for uid in (21, 22):
        n = identity(sub, 8, uid)
        delivery = identity(n, binding)
        notices.claim(delivery, 0, time.time())
        notices.finish(delivery, 0, "accepted", receipt=f"qq-{uid}", quote_alias=f"ref-{uid}")
    source = identity(sub, 8, 21)
    for index, (text, quote) in enumerate(
        (
            ("谁发的", "ref-21"),
            ("内容", "qq-21"),
            ("内容", "old-ref\n" + source[:10]),
            ("FB-" + source[:10] + " 内容", None),
        )
    ):
        mid = c.receive("qqapp", "owner", str(index), text, quote)
        assert c.receive("qqapp", "owner", str(index), text, quote) == mid
        hist = c.context(c.message(mid))
        assert len(hist) == 1 and hist[0]["ref"] == source and hist[0]["exact"]
        c.pin(mid, {"bot": "mail", "ref": source})
        assert c.mail_source(mid, "mail", source)["uid"] == 21
        assert not c.authorized(mid, "analyst")
        with pytest.raises(ValueError):
            c.mail_source(mid, "mail", identity(sub, 8, 22))
        with pytest.raises(ValueError):
            c.mail_source(mid, "analyst", source)
    other, _, _ = enrolled(tmp_path, "other", "otherbot")
    mid = other.receive("qqapp", "other", "1", "内容", "ref-21")
    assert other.context(other.message(mid)) == []
    notices.stop("mail", sub)
    assert c.receive("qqapp", "owner", "new", "new task")
    with notices.db.connect() as con:
        assert con.execute("SELECT length(sealed) FROM bindings WHERE id=?", (binding,)).fetchone()[0] > 0
    c.disable(binding)
    assert c.receive("qqapp", "owner", "after-stop", "ignored") is None


def test_simulated_event_replies_to_bound_user_without_a_platform_message_id(tmp_path, capsys):
    store, binding, _ = enrolled(tmp_path)
    args = SimpleNamespace(notify_action="simulate", bot="mail", binding=binding, text="谁发的")
    assert chat_cli.run(args, tmp_path) == 0
    key = capsys.readouterr().out.strip()
    assert store.message(key)["text"] == "谁发的"
    store.pin(key, {"bot": "mail", "ref": None})
    store.reply(key, "answer", bot="mail")
    notices = Notifications(tmp_path)
    rid = identity("reply", key, "final")
    target = notices.claim(rid, 0, time.time(), "replies")
    assert target["reply_to"] is None and target["id"] == binding
    store.disable(binding)
    notices.finish(rid, 0, "pending", error="rate_limited")
    with store.db.connect() as con:
        assert con.execute("SELECT state FROM deliveries WHERE id=?", (rid,)).fetchone()[0] == "cancelled"
    with pytest.raises(ValueError):
        chat_cli.run(args, tmp_path)


def test_message_scope_reference_shapes():
    assert quoted_message({"message_scene": {"ext": ["msg_idx=current", "ref_msg_idx=old=="]}}) == "old=="
    assert (
        quoted_message(
            {"message_type": 103, "msg_elements": [{"msg_idx": "idx", "content": "通知编号 FB-123456789a"}]}
        )
        == "idx\n123456789a"
    )
    assert quoted_message({"message_type": 103}) == "unresolved-qq-quote"
    assert quoted_message({"message_scene": {"ext": ["msg_idx=current"]}}) is None


def test_uid_read_guards_identity_and_uses_peek():
    class Client:
        def fetch(self, uids, fields):
            assert uids == [21] and fields[0].startswith("BODY.PEEK[HEADER.FIELDS")
            return {21: {b"BODY[HEADER.FIELDS (SUBJECT FROM TO CC DATE)]<0>": b"From: sender@example.org\r\n\r\n"}}

    folder = {b"UIDVALIDITY": 8}
    assert "sender@example.org" in read_message(Client(), folder, validity=8, uid=21, field="sender")["summary"]
    with pytest.raises(MailboxReadError):
        read_message(Client(), folder, validity=9, uid=21, field="sender")


def test_entry_model_delegates_github_to_recipient_without_pinning_its_tool(monkeypatch, tmp_path):
    calls = []

    def plan(system, prompt, **options):
        calls.append(options)
        return {
            "bot": "analyst",
            "context_index": None,
            "action": "dispatch",
            "tool": "github.list_issues",
            "arguments": {"repository": "python/cpython", "state": "open", "count": 1},
        }

    monkeypatch.setattr(
        message_routing, "resolve_assistant_acp_adapter", lambda *_: SimpleNamespace(select_tool=plan)
    )
    bots = [
        SimpleNamespace(bot_id=b, duty=b, status="active", is_readonly_role=True) for b in ("mail", "analyst")
    ]
    channels = SimpleNamespace(
        stores=SimpleNamespace(registry=lambda: SimpleNamespace(list_all=lambda: bots)),
        queue=SimpleNamespace(connection_inventory=lambda _: []),
    )
    msg = {
        "owner": "mail",
        "bots": '["mail","analyst"]',
        "text": "查 python/cpython 的最新公开 issue",
        "created": time.time(),
        "quoted": None,
    }
    route = message_routing.choose(
        tmp_path, channels, msg, [{"bot": "mail", "ref": "previous", "request": "最新邮件"}], Event()
    )
    assert route["bot"] == "analyst" and route["ref"] is None
    assert "call" not in route
    assert len(calls) == 1 and "timeout_seconds" not in calls[0]


@pytest.mark.skipif(not os.environ.get("FASTBOT_TEST_NOTIFY_REDIS"), reason="requires real Redis 8")
def test_restart_and_independent_reply_queues(tmp_path, monkeypatch):
    store, binding, _ = enrolled(tmp_path)
    inbox = NotificationQueue.configured(tmp_path, "inbox")
    replies = NotificationQueue.configured(tmp_path, "replies")
    original = NotificationQueue.configured(tmp_path)
    key = store.receive("qqapp", "owner", "qq-in-1", "who?")
    store.publish(inbox)
    assert original.take() is None and replies.take() is None
    assert inbox.take() == (key, 0)
    # Process died after popping, before dispatch. Its next publication reuses the ID.
    with store.db.write() as con:
        con.execute("UPDATE chat_inbox SET published=0 WHERE id=?", (key,))
    store.publish(inbox)
    assert inbox.take() == (key, 0)
    seen = []
    channels = SimpleNamespace(
        submit_readonly=lambda text, **kw: seen.append(kw),
        status=lambda ident: SimpleNamespace(status="completed", result={"summary": "actual result"}),
    )
    monkeypatch.setattr(message_routing, "choose", lambda *args: {"bot": "mail", "ref": None})
    message_routing.dispatch(tmp_path, store, channels, key, Event())
    message_routing.dispatch(tmp_path, store, channels, key, Event())
    assert len(seen) == 1 and seen[0]["task_id"] == key
    message_routing.collect(store, channels)
    message_routing.collect(store, channels)
    ns = Notifications(tmp_path)
    notifications.publish(ns, replies, "replies")
    assert inbox.take() is None

    async def send(creds, text, *, reply_to, sequence):
        assert creds[-1] == "owner" and text == "actual result" and reply_to == "qq-in-1" and sequence == 1
        return "qq-out"

    assert notifications.take_and_send(tmp_path, replies, {"qq": ("api.bot.qq.com", send)}, lane="replies")
    assert replies.take() is None
    with store.db.connect() as con:
        assert con.execute("SELECT state,receipt FROM deliveries WHERE lane='replies'").fetchone()[:] == (
            "accepted",
            "qq-out",
        )


def test_sdk_receipt_keeps_quote_index_and_reply_addresses(monkeypatch):
    import json

    requests = []

    async def post(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "delivered", "ext_info": {"ref_idx": "reference"}})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(post), **kwargs)
    )
    monkeypatch.setattr(QQApiClient, "ensure_token_sync", lambda self: "test")
    result = asyncio.run(send_qq(("app", "secret", "openid"), "answer", reply_to="in-qq", sequence=2))
    assert result == "delivered" and result.quote_alias == "reference"
    assert requests == [{"content": "answer", "msg_type": 0, "msg_id": "in-qq", "msg_seq": 2}]
