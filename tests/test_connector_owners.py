"""Built-in accounts, interactive requests and existing push subscriptions have distinct owners."""
from contextlib import contextmanager
from hashlib import sha256
import time
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from deepheart.capabilities import connections
from deepheart.capabilities.notifications import mail
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.web.app import create_app
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.workflows.connections import authorize_connection
from deepheart.workflows.connector_selection import validate_call, ToolCall
from deepheart.workflows.worker import CodingWorker
from test_connections import FixtureInbox


@pytest.fixture
def mailbox(monkeypatch):
    opened = []
    plan = connections.ConnectionPlan("example.org", "imap.example.org", "只读邮箱", username_format="%EMAILADDRESS%")
    monkeypatch.setattr(connections.ImapConnector, "discover", lambda self, provider: plan)

    @contextmanager
    def inbox(self, plan, address, secret):
        assert secret == "fixture-" + address
        opened.append(address)
        message = f"Subject: {address}\r\nFrom: sender@example.org\r\n\r\nBody for {address}".encode()
        client = FixtureInbox({7: (message, 18)})
        yield connections.VerifiedAccount(address, "verified"), client, {b"UIDVALIDITY": 5, b"EXISTS": 1}

    monkeypatch.setattr(connections.ImapConnector, "_inbox", inbox)
    return opened


def test_independent_browsers_use_their_own_accounts_on_the_same_bot(tmp_path, monkeypatch, mailbox):
    def select(state, stores, task, cancel, factory):
        return validate_call(ToolCall(tool="imap.read_inbox", arguments_json='{"mailbox":"example.org"}'),
                             connections.installed_connectors(), task.payload["request"])
    monkeypatch.setattr("deepheart.workflows.connector_selection.select_tool", select)
    app = create_app(tmp_path)
    worker = CodingWorker(tmp_path, "mail-test", lambda: None, pool="light")
    with TestClient(app, base_url="http://127.0.0.1") as first, TestClient(app, base_url="http://127.0.0.1") as second:
        def read(client):
            reply = client.post("/api/v1/tasks/dispatch", json={"request": "查 example.org 邮箱", "bot_id": "analyst"})
            assert reply.status_code == 201
            return worker.run_once()

        for client, account in [(first, "alice@example.org"), (second, "bob@example.org")]:
            before = list(mailbox)
            request = read(client)
            assert request.pause_detail["kind"] == "connection_authorization" and mailbox == before
            response = client.post(f"/api/v1/tasks/{request.task_id}/connection/authorize",
                                   json={"pause_version": request.pause_version, "account": account,
                                         "secret": "fixture-" + account})
            assert response.status_code == 200 and account in response.json()["result"]["summary"]
        assert "alice@example.org" in read(first).result["summary"]
        assert "bob@example.org" in read(second).result["summary"]


def test_qq_and_weixin_credentials_follow_the_verified_peer_and_channel(tmp_path, mailbox):
    chat = Conversations(tmp_path)
    queue = LocalChannels(tmp_path).queue
    worker = CodingWorker(tmp_path, "mail-test", lambda: None, pool="light")
    peers = [("qq", "A"), ("qq", "B"), ("weixin", "A"), ("weixin", "B")]
    for channel, peer in peers:
        binding = identity("analyst", channel, "app", peer)
        chat.configure(binding, "app", peer, ["analyst"], channel=channel, new_binding=("analyst", b"fixture"))

    def read(channel, peer, *, simulated=False):
        request = "查 example.org 邮箱"
        tid = chat.receive("app", peer, uuid4().hex, request, channel=channel, simulated=simulated,
                           sealed_context=b"fixture" if channel == "weixin" else None)
        chat.pin(tid, {"bot": "analyst", "ref": None})
        chat.submitted(tid)
        queue.submit({"kind": "connection", "bot_id": "analyst", "request": request,
                      "chat_context": {"inbound": tid, "ref": None},
                      "tool_call": {"tool": "imap.read_inbox", "arguments": {"mailbox": "example.org"}}},
                     task_id=tid, pool="light")
        return worker.run_once()

    for channel, peer in peers:
        before = list(mailbox)
        request = read(channel, peer)
        assert request.pause_detail["kind"] == "connection_authorization" and mailbox == before
        address = f"{channel}-{peer}@example.org"
        verified = authorize_connection(queue, tmp_path, request.task_id, request.pause_version, address, "fixture-" + address)
        assert address in verified.result["summary"]
    for channel, peer in reversed(peers):
        assert f"{channel}-{peer}@example.org" in read(channel, peer).result["summary"]
    alice = identity("analyst", "qq", "app", "A")
    bob = identity("analyst", "qq", "app", "B")
    account, sealed = next(iter(queue.connection_grants("analyst", "imap", "example.org", alice).items()))
    with pytest.raises(ValueError, match="不匹配"):
        GrantCipher(tmp_path).open_account("analyst", "imap", "example.org", bob, account, sealed)
    simulated = read("qq", "A", simulated=True)
    assert simulated.pause_detail["kind"] == "connection_authorization"
    binding = identity("analyst", "qq", "app", "A")
    chat.disable(binding)
    with pytest.raises(PermissionError):
        authorize_connection(queue, tmp_path, simulated.task_id, simulated.pause_version,
                             "qq-A@example.org", "fixture-qq-A@example.org")
    assert queue.connection_inventory("analyst", "local") == []


def test_old_unowned_grant_only_polls_the_original_active_subscription(tmp_path, monkeypatch):
    queue = LocalChannels(tmp_path).queue
    notifications = Notifications(tmp_path)
    cipher = GrantCipher(tmp_path)
    address, key = "old@example.org", "mailbox-hash"
    sealed = cipher.seal("mail", "imap", "example.org", key, ["imap.example.org", address, "fixture"])
    with queue._db.write() as db:
        db.execute("CREATE TABLE connection_grants(bot_id,connector,provider,account,ciphertext)")
        db.execute("INSERT INTO connection_grants VALUES(?,?,?,?,?)", ("mail", "imap", "example.org", key, sealed))
    sub = identity("mail", "example.org", key, "INBOX")
    with notifications.db.write() as db:
        db.execute("INSERT INTO bindings VALUES('recipient','mail','qq',?)", (b"fixture",))
        db.execute("INSERT INTO subscriptions(id,bot,provider,account,endpoint,username_format,validity,last_uid,retention) "
                   "VALUES(?,'mail','example.org',?,'imap.example.org','%EMAILADDRESS%',5,7,60)", (sub, key))
        db.execute("INSERT INTO targets VALUES(?,'recipient',5,7)", (sub,))
    assert queue.connection_grants("mail", "imap", "example.org", "recipient") == {}
    assert queue.connection_grants("mail", "imap", "example.org", "local") == {}
    assert queue.original_notification_grant("unknown", "mail", "example.org", key) is None
    opened = []
    @contextmanager
    def inbox(self, plan, account, secret):
        opened.append(account)
        assert secret == "fixture"
        yield None, FixtureInbox({}), {b"UIDVALIDITY": 6}
    monkeypatch.setattr(connections.ImapConnector, "_inbox", inbox)
    row, = notifications.subscriptions()
    assert mail.changes(tmp_path, row) == (6, [])
    assert opened == [address]
    assert notifications.stop("mail", sub)
    with pytest.raises(connections.ConnectionUnavailable):
        mail.changes(tmp_path, row)
    assert opened == [address]


def test_received_notice_can_be_read_after_granting_its_mailbox_in_that_chat(tmp_path, mailbox):
    chat = Conversations(tmp_path)
    queue = LocalChannels(tmp_path).queue
    store = Notifications(tmp_path)
    address = "notices@example.org"
    account = sha256(address.encode()).hexdigest()
    binding = identity("analyst", "qq", "app", "owner")
    plan = connections.ConnectionPlan("example.org", "imap.example.org", "只读邮箱", username_format="%EMAILADDRESS%")
    chat.configure(binding, "app", "owner", ["analyst"], new_binding=("analyst", b"test-binding"))
    sub_id = store.subscribe("analyst", plan.provider, account, plan, (5, 6), "qq", binding, b"test-binding")
    sub, = store.subscriptions()
    assert sub["id"] == sub_id and sub["account_binding"] == "local"
    store.commit_page(sub, 5, [7])
    notice = identity(sub_id, 5, 7)
    delivery = identity(notice, binding)
    assert store.claim(delivery, 0, time.time())
    assert store.begin_send(delivery, 0, time.time())
    store.finish(delivery, 0, "accepted", receipt="fixture-notice")
    request = chat.receive("app", "owner", "followup", "内容呢", quoted="fixture-notice")
    chat.pin(request, {"bot": "analyst", "ref": notice})
    chat.submitted(request)
    queue.submit({"kind": "connection", "bot_id": "analyst", "request": "内容呢",
                  "chat_context": {"inbound": request, "ref": notice},
                  "tool_call": {"tool": "imap.read_message", "arguments": {"field": "content"}}},
                 task_id=request, pool="light")
    task = CodingWorker(tmp_path, "mail-test", lambda: None, pool="light").run_once()
    assert task.pause_detail["kind"] == "connection_authorization" and mailbox == []
    with pytest.raises(connections.ConnectionUnavailable, match="所属"):
        authorize_connection(queue, tmp_path, request, task.pause_version, "other@example.org", "fixture-other@example.org")
    assert queue.connection_inventory("analyst", binding) == []
    result = authorize_connection(queue, tmp_path, request, task.pause_version, address, "fixture-" + address)
    assert result.status == "completed" and result.result["summary"] == "正文：Body for " + address
    assert queue.connection_inventory("analyst", "local") == []
