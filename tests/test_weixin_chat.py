import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from deepheart.capabilities.notifications import weixin
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import identity
from deepheart.workflows.notifications import take_and_send


@pytest.mark.parametrize(("body", "state", "reason"), [
    (b'{"ret":0}', "accepted", None),
    (b'', "unknown", "weixin_missing_receipt"),
    (b'{}', "unknown", "weixin_missing_receipt"),
    (b'{"ret":false}', "unknown", "weixin_missing_receipt"),
    (b'{"ret":0,"errcode":-2}', "failed", "weixin_rejected_-2"),
])
def test_send_requires_platform_acknowledgment(monkeypatch, body, state, reason):
    async def respond(transport, request):
        assert request.url.path == "/ilink/bot/sendmessage"
        return httpx.Response(200, content=body)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    grant = ["bot", "test-token", "peer", "https://" + weixin.PROVIDER]
    reply = weixin.send_weixin(grant, "probe", reply_to="inbound", context_token="turn")
    if state == "accepted":
        assert asyncio.run(reply) == identity("bot", "peer", "inbound", 1)
    else:
        with pytest.raises(weixin.SendFailure, match=reason) as failure:
            asyncio.run(reply)
        assert failure.value.state == state


def test_scanned_peer_queue_and_reply_stay_on_weixin_across_replay(tmp_path, monkeypatch):
    store = Conversations(tmp_path)
    cipher = GrantCipher(tmp_path)
    grant = ["app", "secret", "owner", "https://" + weixin.PROVIDER]
    for channel in ["weixin", "qq"]:
        binding = identity("analyst", channel, "app", "owner")
        sealed = cipher.seal("analyst", channel, weixin.PROVIDER, binding, grant)
        store.configure(binding, "app", "owner", ["analyst"], channel=channel, new_binding=("analyst", sealed))
    row = next(b for b in store.bindings() if b["channel"] == "weixin")
    incoming = {"message_id": 42, "from_user_id": "owner", "to_user_id": "app", "message_type": 1,
                "context_token": "turn-token", "item_list": [{"type": 1, "text_item": {"text": "你好"}}]}
    page = {"ret": 0, "get_updates_buf": "checkpoint", "msgs": [
        incoming, incoming, dict(incoming, from_user_id="stranger"), dict(incoming, group_id="group"),
        dict(incoming, message_type=2)]}
    cursors, sent = [], []

    async def respond(transport, request):
        body = json.loads(await request.aread())
        if request.url.path == "/ilink/bot/getupdates":
            cursor = body["get_updates_buf"]
            cursors.append(cursor)
            if cursor:
                raise asyncio.CancelledError
            return httpx.Response(200, json=page)
        assert request.url.path == "/ilink/bot/sendmessage"
        sent.append(body["msg"])
        return httpx.Response(200, json={"ret": 0})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(weixin.listen_weixin(tmp_path, store, row, grant))
    assert cursors == ["", "checkpoint", "checkpoint"]
    with store.db.connect() as con:
        entries = list(con.execute("SELECT id,binding FROM chat_inbox"))
        assert len(entries) == 1 and entries[0]["binding"] == row["id"]
    mid = entries[0]["id"]
    assert store.receive("app", "owner", "42", "QQ问候") != mid
    store.pin(mid, {"bot": "analyst"})
    store.reply(mid, "你好，微信", bot="analyst")
    outbox = SimpleNamespace(take=lambda: (identity("reply", mid, "final"), 0))
    take_and_send(tmp_path, outbox, lane="replies")
    assert len(sent) == 1 and sent[0]["to_user_id"] == "owner"
    assert sent[0]["item_list"][0]["text_item"]["text"] == "你好，微信"
    assert sent[0]["context_token"] == "turn-token"
    with store.db.connect() as con:
        assert con.execute("SELECT state FROM deliveries").fetchone()[0] == "accepted"
