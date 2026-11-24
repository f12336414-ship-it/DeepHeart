"""Personal Weixin text chat over Tencent iLink, scoped to the scanning user."""

import asyncio
from urllib.parse import urlsplit

from weixin_channel.api import WeixinApi
from weixin_channel.errors import WeixinApiError, WeixinSessionExpired
from weixin_channel.models import MessageItemType

from deepheart.capabilities.notifications.qq import SendFailure
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.notifications import identity

PROVIDER = "ilinkai.weixin.qq.com"


def service_origin(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or not host.endswith(".weixin.qq.com")
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("微信返回了无效的服务地址。")
    return f"https://{host}"


async def listen_weixin(root, store, row, grant):
    app, token, recipient, origin = grant
    binding = row["id"]
    cipher = GrantCipher(root)
    with store.db.connect() as con:
        saved = con.execute("SELECT cursor FROM chat_poll_cursors WHERE binding=?", (binding,)).fetchone()
    cursor = saved[0] if saved else ""
    async with WeixinApi(base_url=service_origin(origin), token=token) as api:
        while True:
            try:
                page = await api.get_updates(cursor)
            except WeixinSessionExpired:
                print("微信登录已过期，请重新扫码。", flush=True)
                await asyncio.sleep(3600)
                continue
            for msg in page.msgs:
                if (not msg.is_user_message or msg.is_group_message or msg.sender_id != recipient
                        or (msg.to_user_id and msg.to_user_id != app) or not msg.context_token):
                    continue
                mid = str(msg.message_id or msg.client_id or "")
                content = "\n".join(i.text_item.text for i in msg.item_list
                                    if i.item_type() == MessageItemType.TEXT and i.text_item and i.text_item.text)
                if mid and content:
                    sealed = cipher.seal(row["bot"], "weixin", PROVIDER, identity("inbound", binding, mid),
                                         [msg.context_token])
                    store.receive(app, recipient, mid, content, channel="weixin", sealed_context=sealed)
            if page.get_updates_buf and page.get_updates_buf != cursor:
                cursor = page.get_updates_buf
                with store.db.write() as con:
                    con.execute("INSERT INTO chat_poll_cursors VALUES(?,?) ON CONFLICT(binding) "
                                "DO UPDATE SET cursor=excluded.cursor", (binding, cursor))
            if not page.msgs:
                await asyncio.sleep(1)


async def send_weixin(grant, content, *, reply_to=None, sequence=1, context_token=None):
    app, token, recipient, origin = grant
    if not reply_to or not context_token:
        raise SendFailure("failed", "weixin_missing_reply_context")
    client_id = identity(app, recipient, reply_to, sequence)
    async with WeixinApi(base_url=service_origin(origin), token=token) as api:
        try:
            await api.send_text(to_user_id=recipient, text=content, context_token=context_token, client_id=client_id)
        except WeixinApiError as exc:
            if exc.status_code == 429:
                raise SendFailure("pending", "weixin_rate_limited") from exc
            if exc.errcode or (exc.status_code is not None and 400 <= exc.status_code < 500):
                raise SendFailure("failed", "weixin_rejected") from exc
            raise SendFailure("unknown", "weixin_unconfirmed") from exc
    return client_id
