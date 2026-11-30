"""Real-model QQ office journeys, with the recipient and Tencent transport isolated."""

from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from deepheart.entrypoints.conversations import run
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.workflows import message_routing
from deepheart.workflows.notifications import CHANNELS, publish, take_and_send
from test_live_personas import PrivateChat, finish_work, pytestmark, root
from test_office_journeys import _EXCEL, _PDF, _SLIDES, _check_file


@pytest.mark.parametrize("suffix,request_text", [(".xlsx", _EXCEL), (".pptx", _SLIDES), (".pdf", _PDF)],
                         ids=["excel", "ppt", "pdf"])
def test_operator_qq_request_delivers_generated_file_to_its_own_binding(root, capsys, suffix, request_text):
    chat = PrivateChat(root, "qq", peer="office-recipient")
    PrivateChat(root, "qq", peer="other-person")
    args = SimpleNamespace(notify_action="simulate", bot="analyst", binding=chat.binding, text=request_text)
    assert run(args, root) == 0
    key = capsys.readouterr().out.strip()
    chat.store.publish(chat.inbox)
    assert chat.inbox.take() == (key, 0)
    message_routing.dispatch(root, chat.store, chat.channels, key, Event())
    task = finish_work(root, chat.channels, key)
    assert task.status == "completed" and task.result.get("tool") == "document.create_file"
    message_routing.collect(chat.store, chat.channels)

    received = []
    async def mock_qq_delivery(grant, content, *, reply_to, sequence, document, before_send):
        assert grant == chat.grant and reply_to is None and sequence >= 1
        before_send()
        received.append(document)
        return "mock-qq-office-receipt"

    notices = Notifications(root)
    publish(notices, chat.outbox, lane="replies")
    assert take_and_send(root, chat.outbox, {"qq": (CHANNELS["qq"][0], mock_qq_delivery)}, lane="replies")
    document, = received
    assert document.artifact_id == task.result["file_artifact"] and Path(document.filename).suffix.lower() == suffix
    _check_file(document.content, suffix)
    with notices.db.connect() as con:
        row = con.execute("SELECT binding,state,receipt FROM deliveries WHERE notice=?",
                          (identity("reply", key, "final"),)).fetchone()
    assert tuple(row) == (chat.binding, "accepted", "mock-qq-office-receipt")
