"""Operator commands and long-running local channel workers."""

import asyncio
from functools import partial
import signal
from uuid import uuid4

from deepheart.capabilities.notifications.qq_inbound import listen, receive_qq
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notification_queue import NotificationQueue
from deepheart.entrypoints.channels import LocalChannels


def credentials(root, row):
    from deepheart.workflows.notifications import CHANNELS

    return GrantCipher(root).open(row["bot"], row["channel"], CHANNELS[row["channel"]][0], row["id"], row["sealed"])


async def receive_loop(root, store):
    sessions = {}
    try:
        while True:
            apps = {}
            for row in store.bindings():
                grant = credentials(root, row)
                if row["channel"] == "qq":
                    app, secret, _ = grant
                    apps[("qq", app)] = (secret, listen, (app, secret, store.receive))
                elif row["channel"] == "weixin":
                    from deepheart.capabilities.notifications.weixin import listen_weixin
                    apps[("weixin", row["id"])] = (row["sealed"], listen_weixin, (root, store, row, grant))
            for key in list(sessions):
                token, task = sessions[key]
                if task.done() or key not in apps or apps[key][0] != token:
                    task.cancel()
                    failure, = await asyncio.gather(task, return_exceptions=True)
                    if isinstance(failure, Exception):
                        print(f"{key[0]} listener stopped: {type(failure).__name__}", flush=True)
                    del sessions[key]
            for key, (token, listener, params) in apps.items():
                if key not in sessions:
                    sessions[key] = (token, asyncio.create_task(listener(*params)))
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
            raise ValueError("请选择一个有效的私聊绑定。")
        row = rows[0]
        if args.notify_action == "disable-chat":
            store.disable(row["id"])
        elif args.notify_action == "simulate":
            if row["channel"] != "qq":
                raise ValueError("微信回复需要真实入站消息。")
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
            app, _, recipient, *_ = credentials(root, row)
            store.configure(row["id"], app, recipient, bots, channel=row["channel"])
        return 0
    from deepheart.workflows.message_routing import dispatch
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
                stopping.wait(0.15)
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0
