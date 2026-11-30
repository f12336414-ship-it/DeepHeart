"""Two tasks may reach the same login at different sides of the callback transaction."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.web.app import create_app
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.scheduler import TaskConflict, TaskQueue
from deepheart.workflows import connector_selection, mcp_session
from deepheart.workflows.worker import CodingWorker
from test_mcp_session import recruitment
from test_registry_task_scopes import BOT, account_form, approve, submit, work


def waiting(root, *, once=False, **scope):
    task = work(root, submit(root, requires="read", **scope))
    if task.pause_detail["kind"] == "approval_required":
        task = work(root, approve(root, task, once=once))
    return account_form(task)


def authorize(root, queue, task):
    return mcp_session.authorize_session(root, queue, task, task.pause_version, "local-test-grant")


def test_one_login_wakes_only_eligible_first_account_waiters(tmp_path, recruitment):
    channels = LocalChannels(tmp_path)
    bots = channels.stores.registry()
    # Different types of private inbox entries have separate scopes, even with the same recipient.
    source = waiting(tmp_path, channel="qq")
    first = waiting(tmp_path, channel="qq")
    expired = waiting(tmp_path, channel="qq")
    cancelled = channels.cancel(waiting(tmp_path, channel="qq").task_id)
    external = waiting(tmp_path, channel="qq", peer="other-owner")
    simulated = waiting(tmp_path, channel="qq", simulated=True)
    bots.register(replace(bots.get(BOT), bot_id="reader-two", name="第二个助手"))
    different_bot = waiting(tmp_path, channel="qq", bot="reader-two")
    other_origin = waiting(tmp_path, channel="weixin")
    with Conversations(tmp_path).db.write() as db:
        db.execute("UPDATE chat_inbox SET expires=0 WHERE id=?", (expired.task_id,))
    assert authorize(tmp_path, channels.queue, source).status == "queued"
    assert channels.status(first.task_id).status == "queued"
    assert channels.status(cancelled.task_id).status == "cancelled"
    for other in (expired, external, simulated, different_bot, other_origin):
        assert channels.status(other.task_id).status == "paused"
    assert not recruitment
    with pytest.raises((TaskConflict, ValueError)):
        authorize(tmp_path, channels.queue, first)


def test_single_task_grant_is_not_woken_by_durable_login(tmp_path, recruitment):
    channels = LocalChannels(tmp_path)
    transient = waiting(tmp_path, once=True)
    source = waiting(tmp_path)
    authorize(tmp_path, channels.queue, source)
    assert channels.status(transient.task_id).status == "paused"
    assert not recruitment


def test_browser_login_wakes_same_cookie_in_new_conversation_only(tmp_path, monkeypatch, recruitment):
    request = "请读取招聘服务上能查到的测试工程师职位。"
    call = {"tool": "capability.discover", "arguments_json": json.dumps({
        "service": "recruitment", "requires": "read", "intent": "execute", "operation": request})}
    monkeypatch.setattr(connector_selection, "resolve_assistant_acp_adapter",
                        lambda *args: SimpleNamespace(select_tool=lambda *a, **kw: call))
    app, channels = create_app(tmp_path), LocalChannels(tmp_path)

    def form(client):
        submission = client.post("/api/v1/tasks/dispatch", json={"request": request, "bot_id": BOT})
        submission.raise_for_status()
        task = work(tmp_path, channels.status(submission.json()["task_id"]))
        if task.pause_detail["kind"] == "approval_required":
            approved = client.post(f"/api/v1/tasks/{task.task_id}/approve",
                                   json={"pause_version": task.pause_version, "action_sha256": task.pause_detail["action_sha256"]})
            approved.raise_for_status()
            task = work(tmp_path, channels.status(task.task_id))
        return account_form(task)

    with (TestClient(app, base_url="http://127.0.0.1") as owner,
          TestClient(app, base_url="http://127.0.0.1") as other):
        source = form(owner)
        same_browser = form(owner)
        other_browser = form(other)
        callback = f"/api/v1/tasks/{source.task_id}/connection/authorize"
        body = {"pause_version": source.pause_version, "account": "", "secret": "local-test-grant"}
        assert other.post(callback, json=body).status_code == 404
        assert owner.post(callback, json=body).status_code == 200
        assert channels.status(same_browser.task_id).status == "queued"
        assert channels.status(other_browser.task_id).status == "paused"
    assert not recruitment


def test_callback_between_missing_check_and_pause_cannot_lose_wakeup(tmp_path, monkeypatch, recruitment):
    channels = LocalChannels(tmp_path)
    queue = channels.queue
    source = waiting(tmp_path)
    other = submit(tmp_path, requires="read")
    wait = TaskQueue.wait_for_mcp_account
    observed = []

    def callback_before_pause(self, lease, detail):
        if lease.task.task_id == other.task_id:
            observed.append(authorize(tmp_path, queue, source).task_id)
        return wait(self, lease, detail)

    monkeypatch.setattr(TaskQueue, "wait_for_mcp_account", callback_before_pause)
    worker = CodingWorker(tmp_path, "concurrent", lambda: None, pool="light")
    assert worker.run_once().status == "queued"  # Pin the MCP version.
    outcome = worker.run_once()
    assert outcome.task_id == other.task_id and outcome.status == "queued"
    assert outcome.pause_detail is None and observed == [source.task_id]
    assert not recruitment


def test_resume_never_auto_replaces_task_account_or_approved_effect(tmp_path, recruitment):
    channels = LocalChannels(tmp_path)
    source = waiting(tmp_path)
    prior_account = waiting(tmp_path)
    reserved_write = waiting(tmp_path)
    past_review = waiting(tmp_path)
    db = channels.queue._db
    revision = source.payload["mcp_session"]["bundle"]["revision"]
    # Simulate checkpoint data restored before the callback; eligibility must be checked at commit.
    with db.write() as conn:
        conn.execute("INSERT INTO task_mcp_grants VALUES(?,?,?)", (prior_account.task_id, revision, b"previous-account"))
        conn.execute("INSERT INTO task_deliveries VALUES(?,?)", (reserved_write.task_id, "{}"))
        conn.execute("UPDATE tasks SET payload=json_set(payload,'$.mcp_session.reviewed',1) WHERE task_id=?", (past_review.task_id,))
    authorize(tmp_path, channels.queue, source)
    for task in (prior_account, reserved_write, past_review):
        assert channels.status(task.task_id).status == "paused"
    assert channels.queue.mcp_grant(prior_account.task_id, revision) == b"previous-account"
    assert not recruitment


def test_stale_account_form_cannot_replace_a_newer_shared_login(tmp_path, recruitment):
    channels = LocalChannels(tmp_path)
    queue = channels.queue
    origin = waiting(tmp_path)
    follower = waiting(tmp_path)
    authorize(tmp_path, queue, origin)
    channels.cancel(origin.task_id)
    lease = queue.claim("reader", pool="light")
    assert lease.task.task_id == follower.task_id
    bundle = follower.payload["mcp_session"]["bundle"]
    rev = bundle["revision"]
    sealed = queue.pin_mcp_account(lease, rev)
    assert GrantCipher(tmp_path).open(BOT, "account_mcp", bundle["provider"], follower.task_id, sealed)[-1] == "local-test-grant"
    registry = CapabilityRegistry(tmp_path)
    replacement = registry.sealed_account(follower, bundle, "local", "different-test-account")
    with queue._db.write() as conn:
        conn.execute("UPDATE capability_permissions SET ciphertext=? WHERE id=? AND version=? AND bot_id=? AND binding=?",
                     replacement[:5])
    assert queue.pin_mcp_account(lease, rev) == sealed
    paused = queue.pause(lease, mcp_session._auth_detail(bundle, "授权已过期", persistent=True))
    authorize(tmp_path, queue, paused)
    assert registry.saved_account(follower, bundle, "local") == "different-test-account"
    assert not recruitment
