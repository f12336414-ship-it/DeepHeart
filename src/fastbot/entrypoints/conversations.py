"""Operator commands and long-running local channel workers."""

import asyncio
from contextlib import suppress
from functools import partial
import signal
from uuid import uuid4

from fastbot.capabilities.notifications.qq_inbound import listen, receive_qq
from fastbot.runtime.connection_grants import GrantCipher
from fastbot.scheduling.conversations import Conversations
from fastbot.scheduling.notification_queue import NotificationQueue
from fastbot.entrypoints.channels import LocalChannels


def credentials(root, row):
    return GrantCipher(root).open(row["bot"], row["channel"], "api.bot.qq.com", row["id"], row["sealed"])


async def receive_loop(root, store):
    sessions = {}
    try:
        while True:
            apps = {}
            for row in store.bindings():
                app, secret, _ = credentials(root, row)
                apps[app] = secret
            for app in list(sessions):
                token, task = sessions[app]
                if task.done() or apps.get(app) != token:
                    task.cancel()
                    with suppress(asyncio.CancelledError, RuntimeError, OSError):
                        await task
                    del sessions[app]
            for app, secret in apps.items():
                if app not in sessions:
                    sessions[app] = (secret, asyncio.create_task(listen(app, secret, store.receive)))
            await asyncio.sleep(5)
    finally:
        for _, task in sessions.values():
            task.cancel()
        await asyncio.gather(*(task for _, task in sessions.values()), return_exceptions=True)


def run(args, root):
    store = Conversations(root)
    if args.notify_action == "listen":
        asyncio.run(receive_loop(root, store))
        return 0
    channels = LocalChannels(root)
    if args.notify_action in ("enable-chat", "disable-chat", "simulate"):
        rows = [r for r in store.bindings(args.bot) if not args.binding or r["id"] == args.binding]
        if len(rows) != 1:
            raise ValueError("请选择一个有效的 QQ 绑定。")
        row = rows[0]
        if args.notify_action == "disable-chat":
            store.disable(row["id"])
        elif args.notify_action == "simulate":
            if not row["enabled"]:
                raise ValueError("该 QQ 绑定尚未启用私聊。")
            app, _, recipient = credentials(root, row)
            raw = {"id": uuid4().hex, "author": {"user_openid": recipient}, "content": args.text}
            key = receive_qq(app, "C2C_MESSAGE_CREATE", raw, partial(store.receive, simulated=True))
            if not key:
                raise ValueError("模拟消息未被接收。")
            print(key)
        else:
            bots = {args.bot, *args.allow_bot}
            for bot in bots:
                card = channels.stores.registry().get(bot)
                if not card.is_readonly_role or card.status != "active":
                    raise ValueError("聊天入口只接受已启用的只读 Bot。")
            app, _, recipient = credentials(root, row)
            store.configure(row["id"], app, recipient, bots)
        return 0
    from fastbot.workflows.message_routing import dispatch
    from threading import Event

    inbox = NotificationQueue.configured(root, "inbox")
    stopping = Event()
    previous = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    try:
        while not stopping.is_set():
            store.publish(inbox)
            item = inbox.take()
            if item:
                dispatch(root, store, channels, item[0], stopping)
            else:
                stopping.wait(1)
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0
