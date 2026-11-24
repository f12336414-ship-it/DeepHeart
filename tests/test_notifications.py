import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import time
from types import SimpleNamespace

import httpx
import pytest

from deepheart.capabilities.notifications import mail, qq
from deepheart.entrypoints.notify_pair import bind
from deepheart.scheduling.notification_queue import NotificationQueue
from deepheart.scheduling.notifications import MAX_WAIT, Notifications
from deepheart.workflows import notifications as workflow


def subscribe(root, recipient="mine", cursor=(10, 20)):
    plan = SimpleNamespace(endpoint="imap.example.org", username_format="%EMAILADDRESS%")
    result = SimpleNamespace(app_id="app", client_secret="test-only", user_openid=recipient)
    return bind(root, "bot", "example.org", "test-account", plan, cursor, result)


def test_per_recipient_cursor_reenrollment_and_claim(tmp_path):
    store = Notifications(tmp_path)
    subscribe(tmp_path)
    subscribe(tmp_path, "second", (10, 21))
    sub, = store.subscriptions()
    store.commit_page(sub, 10, [20, 21, 22, 22], clock=lambda: 100)
    store.commit_page(sub, 10, [21, 22], clock=lambda: 101)
    rows = store.pending(101)
    assert len(rows) == 3
    assert all(row["expires"] == 100 + MAX_WAIT for row in rows)
    delivery = rows[0]["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: store.claim(delivery, 0, 101), range(2)))
    assert sum(c is not None for c in claims) == 1
    store.stop("bot", sub["id"])
    subscribe(tmp_path, "second", (11, 30))
    store.finish(delivery, 0, "pending", retry_at=102)
    assert not store.pending(102)
    sub, = store.subscriptions()
    store.commit_page(sub, 12, [])
    assert not store.subscriptions()
    subscribe(tmp_path, "second", (12, 100))
    sub, = store.subscriptions()
    assert (sub["validity"], sub["last_uid"]) == (12, 100)
    store.commit_page(sub, 12, [101], clock=lambda: 200)
    assert len(store.pending(201)) == 1
    assert not store.pending(200 + MAX_WAIT)
    assert store.status("bot")["deliveries"][0]["state"] == "expired"


def test_binding_requires_recipient_from_provider(tmp_path):
    with pytest.raises(ValueError):
        subscribe(tmp_path, "")
    assert not Notifications(tmp_path).subscriptions()


def test_notification_units_preserve_shared_private_state():
    directory = Path(__file__).resolve().parents[1] / "deploy" / "systemd"
    for name in ("scan", "worker"):
        unit = (directory / f"deepheart-notification-{name}.service").read_text()
        assert "StateDirectory=deepheart\n" in unit
        assert "StateDirectoryMode=0700\n" in unit


def test_uid_filter_never_replays_last_message(monkeypatch):
    class Client:
        def search(self, criteria):
            assert criteria == ["UID", "21:*"]
            return [20, 24, 22, 22]

    @contextmanager
    def inbox(*args):
        yield None, Client(), {b"EXISTS": 3, b"UIDNEXT": 21, b"UIDVALIDITY": 10}

    monkeypatch.setattr(mail, "_granted_inbox", inbox)
    sub = dict(provider="example.org", endpoint="imap.example.org", username_format="%EMAILADDRESS%",
               bot="bot", account="account", validity=10, last_uid=20)
    assert mail.changes(None, sub) == (10, [22, 24])
    assert mail.changes(None, dict(sub, validity=11)) == (10, [])


def test_enrollment_covers_message_at_stale_uidnext(monkeypatch):
    class Client:
        def search(self, criteria):
            assert criteria == ["UID", "19:*"]
            return [19]

    @contextmanager
    def inbox(*args):
        yield None, Client(), {b"EXISTS": 5, b"UIDNEXT": 19, b"UIDVALIDITY": 10}

    monkeypatch.setattr(mail, "queue_for", lambda root: SimpleNamespace(connection_grants=lambda *args: {"a": 1}))
    monkeypatch.setattr(mail.ImapConnector, "discover", lambda self, provider: object())
    monkeypatch.setattr(mail, "_granted_inbox", inbox)
    assert mail.baseline(None, "bot", "qq.com")[2] == (10, 19)


def test_corrupt_mail_grant_is_scoped(tmp_path, monkeypatch):
    fake = SimpleNamespace(connection_grants=lambda *args: {"acct": b"broken"})
    monkeypatch.setattr(mail, "queue_for", lambda root: fake)
    with pytest.raises(mail.ConnectionUnavailable):
        mail._granted_inbox(tmp_path, "bot", "example.org", "acct", None)


@pytest.mark.parametrize("mode,expected",
                         [("accepted","accepted"), ("limited","pending"), ("denied","failed"),
                          ("lost","unknown"), ("no_receipt","unknown")])
def test_qq_proactive_receipt_and_retry(monkeypatch, mode, expected):
    calls = []
    async def endpoint(req):
        calls.append(req)
        if mode == "lost":
            raise httpx.ReadTimeout("test")
        code = {"limited": 429, "denied": 403}.get(mode, 200)
        return httpx.Response(code, json={"id": "platform-id"} if mode == "accepted" else {})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(endpoint), **kw))
    monkeypatch.setattr(qq.QQApiClient, "ensure_token_sync", lambda self: "test-token")
    if expected == "accepted":
        assert asyncio.run(qq.send_qq(("appid","secret","own-openid"), "new message")) == "platform-id"
    else:
        with pytest.raises(qq.SendFailure) as err:
            asyncio.run(qq.send_qq(("appid","secret","own-openid"), "new message"))
        assert err.value.state == expected
    assert len(calls) == 1 and calls[0].url.path == "/v2/users/own-openid/messages"
    import json
    assert json.loads(calls[0].content) == {"msg_type": 0, "content": "new message"}


@pytest.mark.skipif(not os.environ.get("DEEPHEART_TEST_NOTIFY_REDIS"), reason="requires designated real Redis 8")
def test_real_redis_pop_and_absolute_expiry(tmp_path):
    q = NotificationQueue.configured(tmp_path)
    store = Notifications(tmp_path)
    subscribe(tmp_path)
    sub, = store.subscriptions()
    store.commit_page(sub, 10, [21])
    workflow.publish(store, q)
    assert q.client.hlen(q.keys[0]) == 1
    entry, = q.client.hkeys(q.keys[0])
    ttl, = q.client.execute_command("HPTTL", q.keys[0], "FIELDS", 1, entry)
    assert (MAX_WAIT - 10) * 1000 <= ttl <= MAX_WAIT * 1000
    seen = []
    async def receive(creds, content):
        assert creds[-1] == "mine" and "FB-" in content
        assert q.take() is None
        seen.append(content)
        return "test-receipt"
    assert workflow.take_and_send(tmp_path, q, {"qq": ("api.bot.qq.com", receive)})
    assert len(seen) == 1 and store.status("bot")["deliveries"][0]["receipt"] == "test-receipt"
    end = time.time() + 1
    q.put("short", 0, end)
    q.put("long", 0, end + 10)
    q.put("short", 0, end)
    time.sleep(1.15)
    assert q.client.hget(q.keys[0], "short:0") is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: q.take(), range(2)))
    assert results.count(("long", 0)) == 1 and results.count(None) == 1
    assert not q.client.exists(*q.keys)
