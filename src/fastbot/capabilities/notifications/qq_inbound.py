"""QQ SDK gateway. Only verified, explicitly enabled C2C senders can enter the inbox."""

import asyncio
import logging
import re

from qqbot_agent_sdk import EventParser, QQApiClient, QQWebSocket, WSCallbacks


def quoted_message(raw):
    alias = None
    for field in (raw.get("message_scene") or {}).get("ext") or []:
        if isinstance(field, str):
            name, _, value = field.partition("=")
            if name == "ref_msg_idx" and value:
                alias = value
                break
    if raw.get("message_type") == 103:
        elems = raw.get("msg_elements") or []
        first = elems[0] if elems and isinstance(elems[0], dict) else {}
        alias = alias or first.get("msg_idx") or "unresolved-qq-quote"
        marker = re.search(r"通知编号\s+FB-([0-9a-f]{10})\b", str(first.get("content", "")))
        if marker:
            return str(alias) + "\n" + marker[1]
    return alias


def receive_qq(app, event_type, raw, receive):
    if event_type == "C2C_MESSAGE_CREATE":
        event = EventParser.parse(event_type, raw)
        if event and event.chat_scope == "c2c" and event.user_id == event.chat_id:
            return receive(app, event.user_id, event.message_id, event.content, quoted_message(raw))
    return None


async def listen(app, secret, receive):
    logging.getLogger("qqbot_agent_sdk").setLevel(logging.CRITICAL)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    api = QQApiClient(app, secret)
    session = [None, None]
    loop = asyncio.get_running_loop()
    fatal = asyncio.Event()
    ready = asyncio.Event()

    async def message(event_type, raw):
        receive_qq(app, event_type, raw, receive)

    def set_session(session_id, seq):
        session[:] = [session_id, seq]

    def disconnected():
        print("QQ gateway disconnected", flush=True)

    def connected():
        loop.call_soon_threadsafe(ready.set)
        print("QQ gateway ready", flush=True)

    callbacks = WSCallbacks(
        on_message_event=message,
        on_connected=connected,
        on_disconnected=disconnected,
        on_fatal_error=lambda *_: loop.call_soon_threadsafe(fatal.set),
        get_token=api.ensure_token_sync,
        get_session=lambda: tuple(session),
        set_session=set_session,
        set_heartbeat_interval=lambda _: None,
        clear_token=api.clear_token,
        fail_pending=lambda _: None,
        get_gateway_url=api.get_gateway_url_sync,
    )
    gateway = QQWebSocket(callbacks)
    gateway.start(await asyncio.to_thread(api.get_gateway_url_sync), loop)
    try:
        await asyncio.wait_for(ready.wait(), 40)
        await fatal.wait()
        raise RuntimeError("QQ gateway rejected the subscription")
    finally:
        await gateway.async_stop()
