import asyncio
from types import SimpleNamespace

import pytest
from weixin_channel.models import GetUpdatesResponse

from deepheart.capabilities.notifications import weixin
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import identity
from deepheart.workflows.notifications import take_and_send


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
    page = GetUpdatesResponse.model_validate({"ret": 0, "get_updates_buf": "checkpoint", "msgs": [
        incoming, incoming, dict(incoming, from_user_id="stranger"), dict(incoming, group_id="group"),
        dict(incoming, message_type=2)]})
    cursors, sent = [], []

    class Transport:
        def __init__(self, **kwargs):
            assert kwargs["token"] == "secret"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get_updates(self, cursor):
            cursors.append(cursor)
            if cursor:
                raise asyncio.CancelledError
            return page

        async def send_text(self, **kwargs):
            sent.append(kwargs)

    monkeypatch.setattr(weixin, "WeixinApi", Transport)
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
    assert sent[0]["text"] == "你好，微信" and sent[0]["context_token"] == "turn-token"
    with store.db.connect() as con:
        assert con.execute("SELECT state FROM deliveries").fetchone()[0] == "accepted"
