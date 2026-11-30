import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
from threading import Event
import time
from types import SimpleNamespace

import httpx
import pytest

from deepheart.capabilities.notifications import mail, qq
from deepheart.entrypoints.notify_pair import bind
from deepheart.scheduling.notification_queue import NotificationQueue
from deepheart.scheduling.notifications import MAX_WAIT, Notifications
from deepheart.workflows import notifications as workflow


def queued_reply(root):
    from deepheart.runtime.connection_grants import GrantCipher
    from deepheart.scheduling.conversations import Conversations
    from deepheart.scheduling.notifications import identity

    chat = Conversations(root)
    sealed = GrantCipher(root).seal("intake", "qq", "api.bot.qq.com", "binding", ["app", "secret", "peer"])
    chat.configure("binding", "app", "peer", ["intake", "mail"], new_binding=("intake", sealed))
    message = chat.receive("app", "peer", "platform-id", "hi")
    chat.pin(message, {"bot": "mail"})
    chat.reply(message, "answer", bot="mail")
    return chat, identity("reply", message, "final")


def test_proactive_receipts_are_scoped_to_subscription_owner_or_exact_recipient(tmp_path):
    outbox = Notifications(tmp_path)
    plan = SimpleNamespace(endpoint="imap.example.test", username_format="address")
    owner = "web:" + "a" * 64
    for channel, peer in (("qq", "peer-a"), ("weixin", "peer-b")):
        outbox.subscribe("mail", "example.test", "private-account", plan, (11, 0), channel, peer,
                         b"private-credential", account_binding=owner)
    sub, = outbox.subscriptions()
    outbox.commit_page(sub, 11, [1])
    with outbox.db.write() as con:
        con.execute("UPDATE deliveries SET state='accepted',accepted_at=1000,receipt='secret-receipt' WHERE binding='peer-a'")
        con.execute("UPDATE deliveries SET state='unknown' WHERE binding='peer-b'")
        con.execute("""INSERT INTO deliveries(id,notice,binding,state,expires,next_try,lane)
                       SELECT 'reply',notice,binding,'failed',2000,0,'replies' FROM deliveries LIMIT 1""")
    def visible(binding, bot="mail"):
        return outbox.delivery_history(bot, binding)
    assert visible(owner)["active"] == 1
    assert {(r["channel"], r["state"]) for r in visible(owner)["recent"]} == {("qq", "accepted"), ("weixin", "unknown")}
    assert [r["channel"] for r in visible("peer-a")["recent"]] == ["qq"]
    assert [r["channel"] for r in visible("peer-b")["recent"]] == ["weixin"]
    summary = workflow.delivery_report(tmp_path, "mail", "peer-a")["summary"]
    assert "QQ · 平台已接收" in summary and "微信" not in summary and "已读" not in summary
    assert "微信 · 投递结果待核对" in workflow.delivery_report(tmp_path, "mail", "peer-b")["summary"]
    for scope in ("web:" + "b" * 64, "simulation:peer-a", "local"):
        assert visible(scope)["recent"] == [] and visible(scope)["active"] == 0
    assert not visible(owner, "another-bot")["recent"]
    assert all(secret not in str(visible(owner)) for secret in ("secret-receipt", "private-account", "peer-a"))
    outbox.stop("mail", sub["id"])
    assert visible("peer-a")["active"] == 0 and visible("peer-a")["recent"][0]["state"] == "accepted"


def test_saved_notification_settings_and_scan_evidence_survive_new_session_and_restart(tmp_path):
    plan = SimpleNamespace(endpoint="imap.sample.test", username_format="address")
    store = Notifications(tmp_path)
    owner = "web:" + "a" * 64
    store.subscribe("mail", "sample.test", "private-address", plan, (7, 8), "qq", "peer", b"test", account_binding=owner)
    sub, = store.subscriptions()
    store.commit_page(sub, 7, [], clock=lambda: 1_800_000_000)
    visible = workflow.delivery_report(tmp_path, "mail", owner)["summary"]
    assert "sample.test" in visible and "QQ" in visible and "未发现新邮件" in visible
    store.read_failed(sub, 1_800_000_020)
    assert "查信失败" not in workflow.delivery_report(tmp_path, "mail", owner)["summary"]
    sub, = store.subscriptions()
    store.read_failed(sub, 1_800_000_030)
    assert "查信失败" in workflow.delivery_report(tmp_path, "mail", owner)["summary"]
    assert "sample.test" not in workflow.delivery_report(tmp_path, "mail", "web:" + "b" * 64)["summary"]
    store.commit_page(sub, 7, [9], clock=lambda: 1_800_000_060)
    visible = workflow.delivery_report(tmp_path, "mail", owner)["summary"]
    assert "发现新邮件" in visible and "等待发送" in visible and "查信失败" not in visible
    assert "private-address" not in visible
    store.stop("mail", sub["id"])
    store.subscribe("mail", "sample.test", "private-address", plan, (7, 9), "qq", "peer", b"test", account_binding=owner)
    assert "等待首次查信" in workflow.delivery_report(tmp_path, "mail", owner)["summary"]


def test_private_notification_status_link_requires_the_authorized_chat_and_revokes(tmp_path):
    from deepheart.scheduling.conversations import Conversations
    from deepheart.scheduling.notification_access import NotificationAccess
    store, chat = Notifications(tmp_path), Conversations(tmp_path)
    owner, stranger = ("web:" + letter * 64 for letter in ("a", "b"))
    plan = SimpleNamespace(endpoint="imap.sample.test", username_format="address")
    chat.configure("peer", "app", "person", ["mail"], new_binding=("mail", b"sealed"))
    chat.configure("wrong", "app", "stranger", ["other"], new_binding=("other", b"sealed"))
    store.subscribe("mail", "sample.test", "private-address", plan, (7, 8), "qq", "peer", b"sealed")
    access = NotificationAccess(tmp_path)
    code = access.issue(owner, "mail")["command"]
    def send(person, command, key, simulated=False):
        msg = chat.receive("app", person, key, command, simulated=simulated)
        from deepheart.workflows.message_routing import dispatch
        dispatch(tmp_path, chat, None, msg, None)
        with chat.db.connect() as c:
            return c.execute("SELECT content FROM chat_replies WHERE inbound=?", (msg,)).fetchone()[0]
    with access.db.write() as con:
        con.execute("UPDATE notification_link_requests SET expires=0 WHERE owner=?", (owner,))
    assert "已关联" not in send("person", code, "expired")
    replaced = access.issue(owner, "mail")["command"]
    code = access.issue(owner, "mail")["command"]
    assert "已关联" not in send("person", replaced, "replaced")
    assert "已关联" not in send("person", code, "sim", simulated=True)
    assert "已关联" not in send("stranger", code, "wrong")
    assert not store.delivery_history("mail", owner)["active"]
    assert "已关联" in send("person", "\n" + code + "\n", "real")
    assert "已关联" not in send("person", code, "replay")
    assert Notifications(tmp_path).delivery_history("mail", owner)["active"] == 1
    assert not store.delivery_history("mail", stranger)["active"]
    assert not store.delivery_history("other", owner)["active"]
    access.revoke(owner, "mail")
    assert not store.delivery_history("mail", owner)["active"]
    second = access.issue(owner, "mail")["command"]
    send("person", second, "reauthorize")
    assert "已解除" not in send("person", "解除网页通知关联 mail", "sim-revoke", simulated=True)
    assert store.delivery_history("mail", owner)["active"]
    assert "已解除" in send("person", "解除网页通知关联 mail", "revoke")
    assert not store.delivery_history("mail", owner)["active"]
    send("person", access.issue(owner, "mail")["command"], "reauthorize-again")
    chat.disable("peer")
    chat.configure("peer", "app", "person", ["mail"], new_binding=("mail", b"sealed"))
    assert not store.delivery_history("mail", owner)["active"]


@pytest.mark.parametrize("interrupted", ["preparing", "sending"])
def test_reply_worker_restart_fences_replay_at_platform_boundary(tmp_path, monkeypatch, interrupted):
    from deepheart.scheduling.notifications import DELIVERY_LEASE

    class WorkerExit(BaseException):
        pass

    _, delivery = queued_reply(tmp_path)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    outbox = Notifications(tmp_path)
    attempt = 0
    queue = SimpleNamespace(take=lambda: (delivery, attempt))
    posted = []

    async def sender(_, content, *, before_send, **options):
        if not attempt and interrupted == "preparing":
            raise WorkerExit()
        before_send()
        posted.append(content)
        if not attempt:
            raise WorkerExit()
        return "platform-receipt"

    channels = {"qq": ("api.bot.qq.com", sender)}
    with pytest.raises(WorkerExit):
        workflow.take_and_send(tmp_path, queue, channels, lane="replies")
    assert outbox.status("mail")["deliveries"][0]["state"] == interrupted
    now += DELIVERY_LEASE + 1
    pending = Notifications(tmp_path).pending(now, "replies")
    assert not outbox.begin_send(delivery, 0, now)
    if interrupted == "preparing":
        attempt = 1
        assert [item["attempt"] for item in pending] == [1]
        workflow.take_and_send(tmp_path, queue, channels, lane="replies")
        assert outbox.status("intake")["deliveries"][0]["receipt"] == "platform-receipt"
    else:
        assert pending == []
        workflow.take_and_send(tmp_path, queue, channels, lane="replies")
        assert outbox.status("mail")["deliveries"][0]["state"] == "unknown"
        outbox.finish(delivery, 0, "accepted", receipt="late-platform-receipt")
        assert outbox.status("mail")["deliveries"][0]["receipt"] == "late-platform-receipt"
    assert posted == ["answer"]


@pytest.mark.parametrize("interruption", ["expired", "changed_bot", "disabled", "concurrent", "old_claim"])
def test_prepared_reply_rechecks_scope_time_and_attempt(tmp_path, interruption):
    from deepheart.scheduling.notifications import DELIVERY_LEASE

    chat, delivery = queued_reply(tmp_path)
    outbox = Notifications(tmp_path)
    now = time.time()
    assert outbox.claim(delivery, 0, now, "replies")
    if interruption == "concurrent":
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: outbox.begin_send(delivery, 0, now), range(2)))
        assert sum(results) == 1
        return
    if interruption == "old_claim":
        with outbox.db.write() as con:
            con.execute("UPDATE deliveries SET state='claimed' WHERE id=?", (delivery,))
        assert not Notifications(tmp_path).pending(now + DELIVERY_LEASE + 1, "replies")
        expected = "unknown"
    elif interruption == "expired":
        now += MAX_WAIT + 1
        expected = "expired"
    else:
        if interruption == "disabled":
            chat.disable("binding")
        else:
            chat.configure("binding", "app", "peer", ["intake"])
        expected = "cancelled"
    assert not outbox.begin_send(delivery, 0, now)
    assert outbox.status("mail")["deliveries"][0]["state"] == expected


def test_qq_rechecks_binding_before_proactive_fallback(tmp_path, monkeypatch):
    chat, delivery = queued_reply(tmp_path)
    posts = []

    async def reject(req):
        posts.append(req.url.path)
        chat.disable("binding")
        return httpx.Response(400, json={"code": 40034128})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reject), **kw))
    monkeypatch.setattr(qq.QQApiClient, "ensure_token_sync", lambda _: "test")
    assert workflow.take_and_send(tmp_path, SimpleNamespace(take=lambda: (delivery, 0)), lane="replies")
    assert len(posts) == 1
    assert Notifications(tmp_path).status("mail")["deliveries"][0]["state"] == "cancelled"


def subscribe(root, recipient="mine", cursor=(10, 20)):
    plan = SimpleNamespace(endpoint="imap.example.org", username_format="%EMAILADDRESS%")
    result = SimpleNamespace(app_id="app", client_secret="test-only", user_openid=recipient)
    return bind(root, "bot", "example.org", "test-account", plan, cursor, result)


@pytest.mark.parametrize("late_result", ["new_mail", "mailbox_changed", "timed_out"])
def test_stopped_poll_cannot_change_a_reenrolled_subscription(tmp_path, monkeypatch, late_result):
    store = Notifications(tmp_path)
    sub_id = subscribe(tmp_path)

    def old_poll(root, sub):
        assert store.stop("bot", sub_id)
        assert subscribe(root) == sub_id
        if late_result == "timed_out":
            raise mail.ConnectionUnavailable("fixture interrupt")
        return (11, []) if late_result == "mailbox_changed" else (10, [21])

    published = []
    queue = SimpleNamespace(put=lambda key, *args: published.append(key) or True)
    monkeypatch.setattr(mail, "changes", old_poll)
    workflow.scan(tmp_path, queue)
    current, = Notifications(tmp_path).subscriptions()
    assert (current["error"], current["checked"], current["last_uid"]) == (None, None, 20)
    assert published == []

    monkeypatch.setattr(mail, "changes", lambda *_: (10, [21, 21]))
    workflow.scan(tmp_path, queue)
    workflow.scan(tmp_path, queue)
    assert len(published) == 1


def test_one_stalled_inbox_cannot_delay_other_users_notification(tmp_path, monkeypatch):
    from deepheart.entrypoints import notify

    store = Notifications(tmp_path)
    plan = SimpleNamespace(endpoint="imap.example.org", username_format="%EMAILADDRESS%")
    for user in ("slow", "healthy"):
        result = SimpleNamespace(app_id="fixture", client_secret="test-only", user_openid=user)
        bind(tmp_path, "mail", "example.org", user, plan, (7, 9), result, account_binding=user)
    entered, release, delivered, stopping = Event(), Event(), Event(), Event()

    def controlled_mail(root, sub):
        if sub["account"] == "slow":
            entered.set()
            release.wait(10)
            raise mail.ConnectionUnavailable("offline")
        return 7, [10]

    monkeypatch.setattr(mail, "changes", controlled_mail)
    ready = deque()
    queue = SimpleNamespace(put=lambda key, attempt, _: ready.append((key, attempt)) or True,
                            take=lambda: ready.popleft() if ready else None)
    idle = SimpleNamespace(take=lambda: None)
    monkeypatch.setattr(NotificationQueue, "configured", lambda root, lane="notifications":
                        queue if lane == "notifications" else idle)
    monkeypatch.setattr(notify, "Event", lambda: stopping)
    monkeypatch.setattr(notify, "signal", SimpleNamespace(SIGTERM=notify.signal.SIGTERM, signal=lambda *_: None))
    recipients = []

    async def platform(credentials, content, *, before_send):
        before_send()
        recipients.append(credentials[-1])
        delivered.set()
        return "fixture-receipt"

    monkeypatch.setitem(workflow.CHANNELS, "qq", ("api.bot.qq.com", platform))
    with ThreadPoolExecutor(max_workers=2) as service:
        run = service.submit(workflow.scan, tmp_path, queue)
        worker = service.submit(notify.run, SimpleNamespace(notify_action="worker"), tmp_path)
        try:
            assert entered.wait(3)
            assert delivered.wait(4), "healthy recipient remained blocked behind the offline inbox"
        finally:
            release.set()
            stopping.set()
        run.result(timeout=3)
        worker.result(timeout=3)
    slow = next(s for s in store.subscriptions() if s["account"] == "slow")
    assert (slow["error"], slow["last_uid"]) == ("imap_read_failed", 9)
    assert recipients == ["healthy"]
    assert [d["state"] for d in store.status("mail")["deliveries"]] == ["accepted"]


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
    def inbox(*args, **kwargs):
        yield None, Client(), {b"EXISTS": 3, b"UIDNEXT": 21, b"UIDVALIDITY": 10}

    monkeypatch.setattr(mail, "_granted_inbox", inbox)
    sub = dict(provider="example.org", endpoint="imap.example.org", username_format="%EMAILADDRESS%",
               id="sub", bot="bot", account="account", account_binding="local", validity=10, last_uid=20)
    assert mail.changes(None, sub) == (10, [22, 24])
    assert mail.changes(None, dict(sub, validity=11)) == (10, [])


def test_mail_after_long_outage_drains_over_multiple_scans_without_skips(tmp_path, monkeypatch):
    subscribe(tmp_path)
    all_uids = set(range(21, 426))

    class Inbox:
        def search(self, criteria):
            start = int(criteria[1].split(":")[0])
            return sorted((uid for uid in all_uids if uid >= start), reverse=True) or [max(all_uids)]

    @contextmanager
    def recovered(*args, **kwargs):
        yield None, Inbox(), {b"UIDVALIDITY": 10}

    monkeypatch.setattr(mail, "_granted_inbox", recovered)
    queue = SimpleNamespace(put=lambda *_: True)
    for cursor in (220, 420, 425, 425):
        workflow.scan(tmp_path, queue)
        current, = Notifications(tmp_path).subscriptions()
        assert current["last_uid"] == cursor
    with Notifications(tmp_path).db.connect() as db:
        rows = db.execute("SELECT n.uid FROM deliveries d JOIN notices n ON n.id=d.notice").fetchall()
    assert len(rows) == len(all_uids) and {r["uid"] for r in rows} == all_uids


@pytest.mark.parametrize("queue_outcome", ["declined", "disconnected"])
def test_partial_publish_only_marks_successful_still_pending_attempts(tmp_path, monkeypatch, queue_outcome):
    now = 1_800_000_000
    monkeypatch.setattr(workflow, "time", SimpleNamespace(time=lambda: now))
    store = Notifications(tmp_path)
    subscribe(tmp_path)
    sub, = store.subscriptions()
    store.commit_page(sub, 10, [21, 22, 23], clock=lambda: now)
    first, claimed, last = [row["id"] for row in store.pending(now)]

    def put(delivery, attempt, _expires):
        if delivery == claimed:
            assert store.claim(delivery, attempt, now)
        if delivery == last and queue_outcome == "disconnected":
            raise ConnectionError("fixture queue disconnected")
        return delivery != last

    queue = SimpleNamespace(put=put)
    if queue_outcome == "disconnected":
        with pytest.raises(ConnectionError):
            workflow.publish(store, queue)
    else:
        workflow.publish(store, queue)
    assert [row["id"] for row in store.pending(now)] == [last]
    assert {row["id"] for row in store.pending(now + 31)} == {first, last}
    with store.db.connect() as db:
        row = db.execute("SELECT state,published FROM deliveries WHERE id=?", (claimed,)).fetchone()
    assert (row["state"], row["published"]) == ("preparing", 0)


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
    assert mail.baseline(None, "bot", "qq.com", "local")[2] == (10, 19)


def test_corrupt_mail_grant_is_scoped(tmp_path, monkeypatch):
    fake = SimpleNamespace(connection_grants=lambda *args: {"acct": b"broken"})
    monkeypatch.setattr(mail, "queue_for", lambda root: fake)
    with pytest.raises(mail.ConnectionUnavailable):
        mail._granted_inbox(tmp_path, "bot", "example.org", "acct", None, "local")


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
def test_real_redis_fifo_survives_clock_rollback_and_redispatch(tmp_path):
    q = NotificationQueue.configured(tmp_path)
    seconds, micros = q.client.time()
    now = seconds + micros / 1_000_000
    expiration = now + 60
    assert q.put("z-first", 0, expiration)
    # This is the score stored by the first producer just before the server clock stepped back.
    future = seconds * 1_000_000 + micros + 10_000_000
    q.client.zadd(q.keys[1], {"z-first:0": future})
    assert q.put("b-second", 0, expiration)
    assert q.put("a-third", 0, expiration)
    assert q.put("b-second", 0, expiration + 30)
    assert q.client.zscore(q.keys[1], "b-second:0") == future + 1
    assert q.client.zscore(q.keys[1], "a-third:0") == future + 2
    assert q.client.execute_command("HPEXPIRETIME", q.keys[0], "FIELDS", 1, "b-second:0") == [int(expiration * 1000)]
    assert [q.take(), q.take(), q.take(), q.take()] == [
        ("z-first", 0), ("b-second", 0), ("a-third", 0), None]


@pytest.mark.skipif(not os.environ.get("DEEPHEART_TEST_NOTIFY_REDIS"), reason="requires designated real Redis 8")
def test_real_redis_pop_and_absolute_expiry(tmp_path):
    q = NotificationQueue.configured(tmp_path)
    store = Notifications(tmp_path)
    subscribe(tmp_path)
    sub, = store.subscriptions()
    created = time.time()
    store.commit_page(sub, 10, [21], clock=lambda: created)
    workflow.publish(store, q)
    assert q.client.hlen(q.keys[0]) == 1
    entry, = q.client.hkeys(q.keys[0])
    expiry, = q.client.execute_command("HPEXPIRETIME", q.keys[0], "FIELDS", 1, entry)
    assert expiry == int((created + MAX_WAIT) * 1000)
    seen = []
    async def receive(creds, content, *, before_send):
        assert creds[-1] == "mine" and "FB-" in content
        assert q.take() is None
        before_send()
        seen.append(content)
        return "test-receipt"
    assert workflow.take_and_send(tmp_path, q, {"qq": ("api.bot.qq.com", receive)})
    assert len(seen) == 1 and store.status("bot")["deliveries"][0]["receipt"] == "test-receipt"
    seconds, micros = q.client.time()
    end = seconds + micros / 1_000_000 + 1
    q.put("short", 0, end)
    q.put("long", 0, end + 10)
    q.put("short", 0, end)
    expires_ms = int(end * 1000)
    assert q.client.execute_command("HPEXPIRETIME", q.keys[0], "FIELDS", 1, "short:0") == [expires_ms]
    deadline = time.monotonic() + 5
    while True:
        seconds, micros = q.client.time()
        if seconds * 1000 + micros // 1000 > expires_ms:
            break
        assert time.monotonic() < deadline, "Redis server clock did not reach the field deadline"
        time.sleep(0.02)
    assert q.client.hget(q.keys[0], "short:0") is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: q.take(), range(2)))
    assert results.count(("long", 0)) == 1 and results.count(None) == 1
    assert not q.client.exists(*q.keys)
