from __future__ import annotations

import email.message
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

from deepheart.bots.registry import BotCard
from deepheart.capabilities.notifications import mail
from deepheart.scheduling.muse_store import MuseStore
from deepheart.scheduling.notifications import Notifications
from deepheart.scheduling.scheduler import queue_for
from deepheart.workflows import notifications as notify_wf
from deepheart.workflows.model_calls import ControllerModels
from deepheart.workflows.muse import MuseSolveStep, run_bot_event_task
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


class _MemQueue:
    def __init__(self) -> None:
        self.items: list[tuple[str, int, float]] = []

    def put(self, delivery, attempt, expires):
        self.items.append((delivery, attempt, expires))
        return True


def _raw_email(sender: str, subject: str, body: str) -> bytes:
    msg = email.message.EmailMessage()
    msg["From"] = sender
    msg["To"] = "boss@example.com"
    msg["Subject"] = subject
    msg["Date"] = "Sat, 05 Dec 2026 20:00:00 +0800"
    msg.set_content(body)
    return msg.as_bytes()


def test_mail_scan_routes_new_mail_into_bot_event_and_summarizes(tmp_path, monkeypatch):
    stores = SQLiteRuntimeStores(tmp_path)
    stores.registry().register(
        BotCard(
            bot_id="mailbot",
            name="邮箱助手",
            duty="邮箱通知",
            system_prompt="过滤广告，重要邮件提取发件人/主题/核心摘要通知老板。",
        )
    )

    outbox = Notifications(tmp_path)
    plan = SimpleNamespace(endpoint="imap.qq.com", username_format="%EMAILADDRESS%")
    outbox.subscribe(
        "mailbot",
        "qq.com",
        "acc-1",
        plan,
        (10, 21),
        "qq",
        "qq-peer-1",
        b"sealed-qq-binding",
        account_binding="local",
    )

    raw_bytes = _raw_email("hr@acme.test", "终面时间确认", "请于本周五 14:00 参加系统架构终面。")

    class FakeImapClient:
        def search(self, criteria):
            return [22]

        def fetch(self, uids, fields):
            return {22: {b"BODY[]": raw_bytes}}

    @contextmanager
    def fake_inbox(*args, **kwargs):
        yield None, FakeImapClient(), {b"UIDVALIDITY": 10, b"UIDNEXT": 23, b"EXISTS": 22}

    monkeypatch.setattr(mail, "_granted_inbox", fake_inbox)

    mem_q = _MemQueue()
    notify_wf.scan(tmp_path, mem_q)

    # Smart routing advances last_uid without emitting the legacy static template delivery
    assert mem_q.items == []
    sub, = outbox.subscriptions()
    assert sub["last_uid"] == 22

    # Instead, a bot_event task with parsed email preview is queued for mailbot
    q = queue_for(tmp_path)
    lease = q.claim("w-mail", pool="light")
    assert lease is not None
    payload = lease.task.payload
    assert payload["kind"] == "bot_event"
    assert payload["event_kind"] == "mail_arrival"
    assert payload["bot_id"] == "mailbot"
    assert "终面时间确认" in payload["summary"]
    assert "hr@acme.test" in payload["summary"]

    # Run bot event turn: Bot summarizes email content -> proactive notification queued
    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda self, schema, system, prompt, cancel, adapter, *, stage, long_form=False, **kw: MuseSolveStep(
            action="finish",
            answer="收到重要邮件！发件人：hr@acme.test，主题：终面时间确认，核心内容：周五 14:00 系统架构终面。",
        ),
    )
    done = run_bot_event_task(tmp_path, stores, q, lease, threading.Event())
    assert done.status == "completed"

    pending = outbox.pending(time.time() + 1, lane="notifications")
    assert len(pending) == 1
    with outbox.db.connect() as con:
        content = con.execute("SELECT content FROM notices JOIN deliveries d ON d.notice=notices.id WHERE d.id=?", (pending[0]["id"],)).fetchone()[0]
    assert "【邮箱助手】" in content
    assert "终面时间确认" in content


def test_mail_arrival_silent_filter_skips_notification(tmp_path, monkeypatch):
    from deepheart.entrypoints.triggers import submit_bot_event

    stores = SQLiteRuntimeStores(tmp_path)
    stores.registry().register(
        BotCard(
            bot_id="mailbot",
            name="邮箱助手",
            duty="邮箱通知",
            system_prompt="广告邮件静默忽略。",
        )
    )
    outbox = Notifications(tmp_path)
    plan = SimpleNamespace(endpoint="imap.qq.com", username_format="%EMAILADDRESS%")
    outbox.subscribe("mailbot", "qq.com", "acc-2", plan, (10, 5), "qq", "qq-peer-2", b"sealed-qq", account_binding="local")
    sub, = outbox.subscriptions()

    receipt = submit_bot_event(
        tmp_path,
        f"mail-sub:{sub['id']}",
        "uid-6-6",
        bot_id="mailbot",
        channel="mail",
        event_kind="mail_arrival",
        title="收到 1 封新邮件（qq.com）",
        summary="发件人：promo@ads.test | 主题：双十二全场五折 | 摘要：限时促销快来买",
        data={"provider": "qq.com", "subscription_id": sub["id"], "uids": [6], "notify_bindings": [sub["id"]]},
    )

    q = queue_for(tmp_path)
    lease = q.claim("w-mail", pool="light")
    assert lease is not None and lease.task.task_id == receipt.task_id

    monkeypatch.setattr(
        ControllerModels,
        "structured",
        lambda *a, **kw: MuseSolveStep(action="finish", answer="[SILENT] 促销广告邮件已按规则静默过滤"),
    )
    done = run_bot_event_task(tmp_path, stores, q, lease, threading.Event())
    assert done.status == "completed"
    assert outbox.pending(time.time() + 1, lane="notifications") == []

    logs = MuseStore(tmp_path).recent_activities("mailbot", limit=5)
    assert logs[0]["action_type"] == "mail_event"
    assert logs[0]["status"] == "filtered"
