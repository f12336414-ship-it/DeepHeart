"""Drive new specialist approvals through the same inbox, replies and worker as a private chat."""

from threading import Event
from types import SimpleNamespace

import pytest

from deepheart.capabilities import discovery
from deepheart.entrypoints.channels import LocalChannels
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import identity
from deepheart.workflows import message_routing
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.worker import CodingWorker


REQUEST = "我需要在猎聘求职，能不能帮我在猎聘进行自动求职，约好时间面试我来"


@pytest.mark.parametrize("channel", ["qq", "weixin"])
def test_create_before_discovery_and_resume_same_request(tmp_path, monkeypatch, channel):
    app, peer = "approval-test", "owner"
    channels = LocalChannels(tmp_path)
    RelayEngine(tmp_path).require_readonly_bot("analyst")
    store = Conversations(tmp_path)
    binding = identity("analyst", channel, app, peer)
    store.configure(binding, app, peer, ["analyst"], channel=channel, new_binding=("analyst", b"test"))
    worker = CodingWorker(tmp_path, "test-worker", lambda: None, pool="light")
    decision = {"bot": "analyst", "tool": "capability.discover", "arguments": {
        "service": "liepin", "operation": "求职和约面", "requires": "write", "intent": "execute"}}
    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter",
                        lambda *_: SimpleNamespace(select_tool=lambda *_a, **_k: decision))
    lookups = []

    def empty_catalog(*args, **kwargs):
        lookups.append(args[1].service)
        return [], [], ["公开目录"], []

    monkeypatch.setattr(discovery, "search_catalogs", empty_catalog)

    def say(mid, text):
        key = store.receive(app, peer, mid, text, channel=channel, sealed_context=b"test" if channel == "weixin" else None)
        message_routing.dispatch(tmp_path, store, channels, key, Event())
        return key

    key = say("request", REQUEST)
    first = worker.run_once()
    assert first.status == "paused" and first.pause_detail["action"]["kind"] == "create_specialist"
    new_bot = first.pause_detail["action"]["recipient"]["bot_id"]
    with pytest.raises(KeyError):
        channels.stores.registry().get(new_bot)
    assert not lookups

    def delivered(task, prefix):
        message_routing.collect(store, channels)
        rid = identity("reply", key, f"pause-{task.pause_version}")
        with store.db.connect() as conn:
            lines = conn.execute("SELECT content FROM chat_replies WHERE id=?", (rid,)).fetchone()[0].splitlines()
        from deepheart.scheduling.notifications import Notifications
        import time
        notices = Notifications(tmp_path)
        assert notices.claim(rid, 0, time.time(), "replies")
        assert notices.begin_send(rid, 0, time.time())
        notices.finish(rid, 0, "accepted", receipt="ok-" + rid)
        return next(line for line in lines if line.startswith(prefix))

    confirm = delivered(first, "确认创建 ")
    say("approval", confirm)
    second = worker.run_once()
    assert second.task_id == key and second.payload["bot_id"] == new_bot
    assert store.authorized(key, new_bot) and lookups == ["liepin"]
    assert second.status == "paused" and second.pause_detail["action"]["kind"] == "retry_discovery"
    retry = delivered(second, "确认重查 ")
    say("expired-command", confirm)
    assert worker.run_once() is None
    say("retry", retry)
    third = worker.run_once()
    assert third.task_id == key and third.pause_version == second.pause_version + 1
    assert lookups == ["liepin", "liepin"]
