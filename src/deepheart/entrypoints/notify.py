"""Local operator entry points for durable new-mail subscriptions."""

import asyncio
import json
import signal
from threading import Event

from deepheart.scheduling.notification_queue import NotificationQueue
from deepheart.scheduling.notifications import Notifications
from deepheart.workflows.notifications import publish, scan, take_and_send


def configure(parser):
    commands = parser.add_subparsers(dest="notify_action", required=True)
    weixin = commands.add_parser("pair-weixin", help="bind personal Weixin chat to DeepHeart")
    weixin.add_argument("--bot", help="entry Bot (defaults to the current primary Bot)")
    pair = commands.add_parser("pair-qq", help="bind the scanning QQ account to an authorized inbox")
    pair.add_argument("--bot", required=True)
    pair.add_argument("--provider", default="qq.com")
    pair.add_argument(
        "--chat-only", action="store_true", help="bind QQ private chat without an email subscription"
    )
    for name in ("status", "stop"):
        sub = commands.add_parser(name)
        sub.add_argument("--bot", required=True)
        if name == "stop":
            sub.add_argument("--subscription", required=True)
    commands.add_parser("scan", help="poll all subscribed inboxes and publish ready deliveries")
    commands.add_parser("worker", help="consume ready notifications")
    for name in ("enable-chat", "disable-chat", "simulate"):
        command = commands.add_parser(name)
        command.add_argument("--bot", required=True)
        command.add_argument("--binding")
        if name == "enable-chat":
            command.add_argument("--allow-bot", action="append", default=[])
        if name == "simulate":
            command.add_argument(
                "--text", required=True, help="inject a local QQ event and deliver its real reply"
            )
    commands.add_parser("listen", help="receive QQ and Weixin private messages")
    commands.add_parser("chat-worker", help="route inbound messages and deliver replies")


def run(args, root):
    if args.notify_action == "pair-weixin":
        from .weixin_pair import pair

        return asyncio.run(pair(root, args.bot))
    if args.notify_action in {"enable-chat", "disable-chat", "simulate", "listen", "chat-worker"}:
        from . import conversations

        return conversations.run(args, root)
    if args.notify_action == "pair-qq":
        from .notify_pair import pair

        return asyncio.run(pair(root, args.bot, args.provider, chat_only=args.chat_only))
    if args.notify_action == "status":
        print(json.dumps(Notifications(root).status(args.bot), ensure_ascii=False))
        return 0
    if args.notify_action == "stop":
        return 0 if Notifications(root).stop(args.bot, args.subscription) else 1
    queue = NotificationQueue.configured(root)
    if args.notify_action == "scan":
        scan(root, queue)
        return 0
    from deepheart.scheduling.conversations import Conversations
    from deepheart.workflows.message_routing import collect
    from .channels import LocalChannels

    replies = NotificationQueue.configured(root, "replies")
    conversations = Conversations(root)
    notifications = Notifications(root)
    channels = LocalChannels(root)
    stopping = Event()
    previous = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    try:
        while not stopping.is_set():
            collect(conversations, channels)
            conversations.acknowledge_waiting()
            publish(notifications, replies, "replies")
            replied = take_and_send(root, replies, lane="replies")
            publish(notifications, queue)
            if not take_and_send(root, queue) and not replied:
                stopping.wait(1)
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0
