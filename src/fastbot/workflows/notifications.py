"""Mail discovery, queue publication and channel delivery are independent steps."""

import asyncio
import time

from fastbot.capabilities.notifications import mail
from fastbot.capabilities.notifications.qq import SendFailure, send_qq
from fastbot.runtime.connection_grants import GrantCipher
from fastbot.scheduling.notifications import Notifications

CHANNELS = {"qq": ("api.bot.qq.com", send_qq)}


def scan(root, queue):
    if not (root / "notifications.sqlite").exists():
        return
    store = Notifications(root)
    for sub in store.subscriptions():
        try:
            validity, uids = mail.changes(root, sub)
        except (mail.ConnectionUnavailable, ValueError, OSError):
            store.read_failed(sub, time.time())
            continue
        store.commit_page(sub, validity, uids)
    publish(store, queue)


def publish(store, queue, lane="notifications"):
    for row in store.pending(time.time(), lane):
        if queue.put(row["id"], row["attempt"], row["expires"]):
            store.published(row["id"], row["attempt"], time.time())


def take_and_send(root, queue, channels=None, *, lane="notifications"):
    item = queue.take()
    if item is None:
        return False
    delivery, attempt = item
    store = Notifications(root)
    target = store.claim(delivery, attempt, time.time(), lane)
    if target is None:
        return True
    try:
        provider, send = (CHANNELS if channels is None else channels)[target["channel"]]
        credentials = GrantCipher(root).open(target["bot"], target["channel"], provider,
                                            target["id"], target["sealed"])
    except Exception:
        store.finish(delivery, attempt, "failed", error="invalid_channel_binding")
        return True
    try:
        options = {"reply_to": target["reply_to"], "sequence": target["sequence"]} if lane=="replies" else {}
        receipt = asyncio.run(send(credentials, target["content"], **options))
        if not isinstance(receipt, str) or not receipt.strip():
            raise SendFailure("unknown", "no_platform_receipt")
    except SendFailure as exc:
        retry = exc.state == "pending" and attempt < 8
        state = "pending" if retry else ("failed" if exc.state == "pending" else exc.state)
        store.finish(delivery, attempt, state, error=str(exc), retry_at=time.time()+min(3600, 30*2**attempt))
    except Exception:
        store.finish(delivery, attempt, "unknown", error="unconfirmed_send")
    else:
        store.finish(delivery, attempt, "accepted", receipt=receipt, quote_alias=getattr(receipt, "quote_alias", None))
    return True
