"""Exercise capability registration at worker, private chat and browser trust boundaries."""

import asyncio
import hashlib
import re
from dataclasses import replace
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from deepheart.bots.skills import skill_catalog
from deepheart.capabilities import discovery, mcp_accounts
from deepheart.capabilities.connections import ConnectionUnavailable
from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.entrypoints.channels import LocalChannels
from deepheart.entrypoints.web.app import create_app
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import identity
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows import capability_discovery, mcp_session, message_routing
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.worker import CodingWorker
from test_capability_approval_chat import APP, bind, mark_delivered
from test_live_personas import PrivateChat
from test_mcp_session import configure_planner, recruitment


REQUEST = "帮我找测试工程师岗位，投递前给我确认"
BOT = "analyst"


def submit(root, *, requires="write", channel=None, peer="owner", bot=BOT, simulated=False, service="recruitment"):
    channels = LocalChannels(root)
    RelayEngine(root).require_readonly_bot(bot)
    payload = {"kind": "connection", "bot_id": bot, "request": REQUEST, "tool_call": {
        "tool": "capability.discover", "arguments": {
            "service": service, "requires": requires,
            "intent": "execute", "operation": REQUEST,
        }}}
    key = uuid4().hex
    if channel:
        store = Conversations(root)
        binding = bind(store, channel, peer)
        if bot != BOT:
            store.configure(binding, APP, peer, [BOT, bot], channel=channel)
        key = store.receive(APP, peer, key, REQUEST, channel=channel, simulated=simulated)
        store.pin(key, {"entry_bot": BOT, "bot": bot, "ref": None})
        store.submitted(key)
        payload["chat_context"] = {"inbound": key, "ref": None}
    return channels.queue.submit(payload, task_id=key, pool="light")


def work(root, task):
    for _ in range(10):
        if task.status != "queued":
            return task
        next_task = CodingWorker(root, "registry-test", lambda: pytest.fail("unexpected coding task"),
                                 pool="light").run_once()
        assert next_task and next_task.task_id == task.task_id
        task = next_task
    pytest.fail("task never reached an approval or result")


def stage(task, name):
    assert task.status == "paused", (task.status, task.error)
    assert task.pause_detail["action"]["kind"] == name, task.pause_detail
    return task.pause_detail["action"]


def approve(root, task, *, once=False):
    return LocalChannels(root).approve(task.task_id, pause_version=task.pause_version,
                                      action_sha256=task.pause_detail["action_sha256"], use_once=once)


def account_form(task):
    assert task.status == "paused" and task.pause_detail["kind"] == "connection_authorization", task
    return task


def legacy_install(root):
    """The historical QQ prompt explicitly said this task only and had no registry field."""
    channels = LocalChannels(root)
    original = submit(root, channel="qq")
    bundle = asyncio.run(mcp_accounts.account_manifest("recruitment", discovery.PUBLISHERS["recruitment"], "write"))
    action = {"kind": "enable_capability", "task": original.task_id, "name": bundle["name"], "source": bundle["source"],
              "candidate": bundle, "arguments": {}, "content_sha256": None}
    lease = channels.queue.claim("legacy", pool="light")
    assert lease.task.task_id == original.task_id
    return channels.queue.pause(lease, {"kind": "approval_required", "action": action,
                                       "action_sha256": discovery.digest(action), "summary": "仅为本任务启用"})


def test_qq_approval_reuses_registration_only_for_original_binding(tmp_path, monkeypatch, recruitment):
    configure_planner(monkeypatch, "booked", REQUEST)
    channels = LocalChannels(tmp_path)
    store = Conversations(tmp_path)
    first = work(tmp_path, submit(tmp_path, channel="qq"))
    action = stage(first, "enable_capability")
    assert action["registry"]
    assert "当前私聊账号" in first.pause_detail["summary"]
    message_routing.collect(store, channels)
    reply = identity("reply", first.task_id, f"pause-{first.pause_version}")
    with store.db.connect() as db:
        prompt, = db.execute("SELECT content FROM chat_replies WHERE id=?", (reply,)).fetchone()
    command = re.search(r"确认安装 [0-9a-f]{12}", prompt)
    assert command, prompt
    mark_delivered(tmp_path, reply)
    received = store.receive(APP, "owner", "confirm-first", command.group(), channel="qq")
    message_routing.dispatch(tmp_path, store, channels, received, Event())
    first = account_form(work(tmp_path, channels.status(first.task_id)))
    # Deliberately connect this test account to the newly displayed persistent bot/binding grant.
    verified = mcp_session.authorize_session(tmp_path, channels.queue, first, first.pause_version, "local-test-grant")
    revision = first.payload["mcp_session"]["bundle"]["revision"]
    assert channels.queue.mcp_grant(verified.task_id, revision)
    channels.cancel(first.task_id)
    next_task = work(tmp_path, submit(tmp_path, channel="qq"))
    assert stage(next_task, "call_capability")["name"] == "apply"
    bots = channels.stores.registry()
    other_bot = bots.register(replace(bots.get(BOT), bot_id="other-reader", name="另一个助手"))
    stage(work(tmp_path, submit(tmp_path, channel="qq", bot=other_bot.bot_id)), "grant_capability")
    stage(work(tmp_path, submit(tmp_path, channel="qq", peer="second-owner")), "grant_capability")
    simulated = work(tmp_path, submit(tmp_path, channel="qq", simulated=True))
    stage(simulated, "grant_capability")
    assert "后台模拟会话" in simulated.pause_detail["summary"]
    stage(work(tmp_path, submit(tmp_path, channel="weixin")), "grant_capability")
    local = work(tmp_path, submit(tmp_path))
    stage(local, "grant_capability")
    assert "本机控制台" in local.pause_detail["summary"]
    assert not recruitment


def test_browser_owner_is_part_of_reuse_scope(tmp_path, monkeypatch, recruitment):
    configure_planner(monkeypatch, "booked", REQUEST)
    app = create_app(tmp_path)
    channels = LocalChannels(tmp_path)
    with (TestClient(app, base_url="http://127.0.0.1") as owner,
          TestClient(app, base_url="http://127.0.0.1") as other):
        def request(client):
            response = client.post("/api/v1/tasks/dispatch", json={"request": REQUEST, "bot_id": BOT})
            assert response.status_code == 201, response.text
            return work(tmp_path, channels.status(response.json()["task_id"]))

        first = request(owner)
        stage(first, "enable_capability")
        assert "当前网页身份" in first.pause_detail["summary"]
        body = {"pause_version": first.pause_version, "action_sha256": first.pause_detail["action_sha256"]}
        path = f"/api/v1/tasks/{first.task_id}/approve"
        assert other.post(path, json=body).status_code == 404
        assert owner.post(path, json=body).status_code == 200
        account_form(work(tmp_path, channels.status(first.task_id)))
        account_form(request(owner))
        stage(request(other), "grant_capability")
        assert not recruitment


def test_qq_routes_second_request_to_same_registered_specialist(tmp_path, monkeypatch, recruitment):
    """Run the native inbound parser, worker and reply queue twice with the QQ transport replaced."""
    configure_planner(monkeypatch, "booked", REQUEST)
    RelayEngine(tmp_path).require_readonly_bot(BOT)
    chat = PrivateChat(tmp_path, "qq")
    first, reply = chat.send(REQUEST)
    for verb in ("创建", "安装"):
        decision = re.search(rf"确认{verb} [0-9a-f]{{12}}", reply)
        assert decision, reply
        _, ack = chat.send(decision.group())
        assert "继续原任务" in ack
        current = work(tmp_path, chat.channels.status(first.task_id))
        message_routing.collect(chat.store, chat.channels)
        reply = chat.reply(first.task_id, "1")
    account_form(current)
    assert "#grant=" in reply
    original_bot = current.payload["bot_id"]
    chat.channels.cancel(first.task_id)
    message_routing.collect(chat.store, chat.channels)
    chat.reply(first.task_id, "1")
    second, reply = chat.send(REQUEST)
    assert second.task_id != first.task_id and second.payload["bot_id"] == original_bot
    account_form(second)
    assert "#grant=" in reply and "确认安装" not in reply
    assert not recruitment


def test_read_and_write_profiles_remain_separately_registered(tmp_path, recruitment):
    first = work(tmp_path, submit(tmp_path, requires="read"))
    stage(first, "enable_capability")
    account_form(work(tmp_path, approve(tmp_path, first)))
    writable = work(tmp_path, submit(tmp_path, requires="write"))
    stage(writable, "enable_capability")
    account_form(work(tmp_path, approve(tmp_path, writable)))
    account_form(work(tmp_path, submit(tmp_path, requires="read")))
    account_form(work(tmp_path, submit(tmp_path, requires="write")))
    assert not recruitment


@pytest.mark.parametrize("legacy", [True, False], ids=["original-qq-action", "explicit-once"])
def test_single_task_install_never_retains_its_account(tmp_path, recruitment, legacy):
    pause = legacy_install(tmp_path) if legacy else work(tmp_path, submit(tmp_path, channel="qq"))
    form = account_form(work(tmp_path, approve(tmp_path, pause, once=not legacy)))
    channels = LocalChannels(tmp_path)
    mcp_session.authorize_session(tmp_path, channels.queue, form, form.pause_version, "local-test-grant")
    channels.cancel(form.task_id)
    later = work(tmp_path, submit(tmp_path, channel="qq"))
    assert later.status == "paused" and later.pause_detail["action"]["kind"] in {"enable_capability", "grant_capability"}
    assert later.pause_detail["action"].get("registry")
    account_form(work(tmp_path, approve(tmp_path, later)))
    assert not recruitment


def test_late_single_task_approval_cannot_downgrade_another_bindings_registered_version(tmp_path, monkeypatch, recruitment):
    old = legacy_install(tmp_path)
    monkeypatch.setitem(discovery.PUBLISHERS["recruitment"], "tools", {"resume", "search"})
    current = work(tmp_path, submit(tmp_path))
    stage(current, "enable_capability")
    account_form(work(tmp_path, approve(tmp_path, current)))
    old_outcome = work(tmp_path, approve(tmp_path, old))
    assert old_outcome.status in {"failed", "paused"}
    assert (old_outcome.pause_detail or {}).get("kind") != "connection_authorization"
    account_form(work(tmp_path, submit(tmp_path)))
    assert not recruitment


def test_disabling_registered_tool_invalidates_an_older_install_prompt(tmp_path, recruitment):
    old = work(tmp_path, submit(tmp_path))
    entry = stage(old, "enable_capability")["registry"]
    registry = CapabilityRegistry(tmp_path)
    registry.set_state(entry["id"], entry["version"], "disabled")
    registry.set_state(entry["id"], entry["version"], "registered")
    outcome = work(tmp_path, approve(tmp_path, old))
    assert outcome.status in {"failed", "paused"}
    assert (outcome.pause_detail or {}).get("kind") != "connection_authorization"
    stage(work(tmp_path, submit(tmp_path)), "grant_capability")
    assert not recruitment


def test_revoking_grant_blocks_pending_write(tmp_path, monkeypatch, recruitment):
    configure_planner(monkeypatch, "booked", REQUEST)
    initial = work(tmp_path, submit(tmp_path))
    entry = stage(initial, "enable_capability")["registry"]
    login = account_form(work(tmp_path, approve(tmp_path, initial)))
    queue = LocalChannels(tmp_path).queue
    authorized = mcp_session.authorize_session(tmp_path, queue, login, login.pause_version, "local-test-grant")
    pending = work(tmp_path, authorized)
    assert stage(pending, "call_capability")["name"] == "apply"
    assert not recruitment
    registry = CapabilityRegistry(tmp_path)
    registry.set_grant(entry["id"], entry["version"], BOT, "local", False)
    outcome = work(tmp_path, approve(tmp_path, pending))
    assert outcome.status in {"failed", "paused"} and not recruitment
    next_task = work(tmp_path, submit(tmp_path))
    stage(next_task, "grant_capability")
    assert "本机控制台对此版本的长期授权已关闭" in next_task.pause_detail["summary"]


@pytest.mark.parametrize("change", ["disable-reenable", "revoke-regrant"])
def test_old_task_cannot_resume_on_revoked_account_consent(tmp_path, monkeypatch, recruitment, change):
    channels = LocalChannels(tmp_path)
    pause = legacy_install(tmp_path)
    login = account_form(work(tmp_path, approve(tmp_path, pause)))
    queued = mcp_session.authorize_session(tmp_path, channels.queue, login, login.pause_version, "local-test-grant")
    bundle = queued.payload["mcp_session"]["bundle"]
    binding = Conversations(tmp_path).authorized_binding(queued.task_id, BOT)
    registry = CapabilityRegistry(tmp_path)
    registry.load_installed()
    entry = registry.ticket(bundle, BOT, binding)
    assert entry["status"] == "registered"
    if change == "disable-reenable":
        registry.set_state(entry["id"], entry["version"], "disabled")
        registry.set_state(entry["id"], entry["version"], "registered")
    else:
        registry.set_grant(entry["id"], entry["version"], BOT, binding, False)
        registry.set_grant(entry["id"], entry["version"], BOT, binding, True)

    async def unexpected_account_call(*args, **kwargs):
        pytest.fail("retired account approval reached the provider")

    monkeypatch.setattr(mcp_accounts, "call_account_tool", unexpected_account_call)
    outcome = work(tmp_path, queued)
    assert outcome.status == "failed" and "重新授权" in outcome.error


def test_scope_change_does_not_reuse_previous_bundle_or_stale_grant(tmp_path, monkeypatch, recruitment):
    first = work(tmp_path, submit(tmp_path))
    stage(first, "enable_capability")
    account_form(work(tmp_path, approve(tmp_path, first)))
    spec = discovery.PUBLISHERS["recruitment"]
    monkeypatch.setitem(spec, "tools", {"resume", "search"})
    changed = work(tmp_path, submit(tmp_path))
    stage(changed, "enable_capability")
    assert changed.pause_detail["action"]["candidate"]["revision"] != first.pause_detail["action"]["candidate"]["revision"]
    assert not recruitment


def test_open_account_session_can_accept_a_new_contract_on_its_original_task(tmp_path, monkeypatch, recruitment):
    original = work(tmp_path, submit(tmp_path))
    stage(original, "enable_capability")
    approve(tmp_path, original)
    pending = CodingWorker(tmp_path, "start-session", lambda: None, pool="light").run_once()
    assert pending.status == "queued" and "mcp_session" in pending.payload
    spec = discovery.PUBLISHERS["recruitment"]
    monkeypatch.setitem(spec, "tools", {"resume", "search"})
    monkeypatch.setitem(spec, "review", {"tool": "resume", "subject": "简历", "next_action": "查岗位",
                                        "criteria": "核对工作经历"})
    update = work(tmp_path, pending)
    new = stage(update, "enable_capability")
    assert new["candidate"]["revision"] != original.pause_detail["action"]["candidate"]["revision"]
    current = account_form(work(tmp_path, approve(tmp_path, update)))
    assert current.task_id == original.task_id
    assert current.payload["mcp_session"]["bundle"]["revision"] == new["candidate"]["revision"]
    assert not recruitment


def test_disabled_registered_account_never_probes_with_credentials(tmp_path, monkeypatch, recruitment):
    first = work(tmp_path, submit(tmp_path))
    entry = stage(first, "enable_capability")["registry"]
    form = account_form(work(tmp_path, approve(tmp_path, first)))
    CapabilityRegistry(tmp_path).set_state(entry["id"], entry["version"], "disabled")
    calls = []
    actual = mcp_accounts.call_account_tool

    async def observe(*args, **kwargs):
        calls.append(args[2])
        return await actual(*args, **kwargs)

    monkeypatch.setattr(mcp_accounts, "call_account_tool", observe)
    queue = LocalChannels(tmp_path).queue
    with pytest.raises((PermissionError, TaskConflict, ConnectionUnavailable, ValueError)):
        mcp_session.authorize_session(tmp_path, queue, form, form.pause_version, "local-test-grant")
    assert calls == []
    assert queue.mcp_grant(form.task_id, form.payload["mcp_session"]["bundle"]["revision"]) is None


def test_disabled_or_revoked_skill_cannot_be_loaded_between_install_and_next_hop(tmp_path, monkeypatch):
    text = "---\nname: guide\ndescription: A reviewed guide\n---\nUse the supplied record."
    sha = hashlib.sha256(text.encode()).hexdigest()
    document = skill_catalog.ReadOnlySkill("guide", "A reviewed guide", text, sha, "local-review", "owner", "v1")
    monkeypatch.setattr(skill_catalog.SkillCatalog, "reviewed_documents", lambda self: [document])
    monkeypatch.setattr(skill_catalog, "_smoke", lambda *args, **kwargs: None)
    monkeypatch.setattr(discovery, "public_documents", lambda: [])
    monkeypatch.setattr(capability_discovery, "select_candidate", lambda *args: capability_discovery.Selection(index=0))
    first = work(tmp_path, submit(tmp_path, service="guide", requires="guidance"))
    entry = stage(first, "enable_capability")["registry"]
    approve(tmp_path, first)
    handed_off = CodingWorker(tmp_path, "install-skill", lambda: None, pool="light").run_once()
    assert handed_off.status == "queued" and handed_off.payload["kind"] == "assistance"
    channels = LocalChannels(tmp_path)
    bots = channels.stores.registry()

    def bound_skill():
        return skill_catalog.approved_skill_for(channels.stores.skills(), bots, "queue:" + first.task_id, bots.get(BOT))

    assert bound_skill().sha256 == document.sha256
    CapabilityRegistry(tmp_path).set_state(entry["id"], entry["version"], "disabled")
    try:
        remaining = bound_skill()
    except PermissionError:
        remaining = None
    assert remaining is None


def test_admin_discovers_write_metadata_without_granting_the_caller_an_execution_binding(tmp_path, monkeypatch):
    spec = {"aliases": {"private-messages"}, "source": "https://example.org/docs", "endpoint": "https://example.org/mcp",
            "tools": set(), "write_tools": {"send": "receipt"}, "write_bindings": {"only-this-bound-identity"}}
    candidate = {"kind": "mcp", "provider": "private-messages", "name": "send", "access": "write",
                 "schema": {"type": "object"}, "revision": "b" * 64, "source": spec["source"],
                 "endpoint": spec["endpoint"], "permission": "send one message"}
    calls = []

    async def list_only(provider, config, access, expected=None, arguments=None):
        assert (provider, config, access) == ("private-messages", spec, "write")
        assert expected is None and arguments is None
        calls.append("tools/list")
        return [candidate]

    monkeypatch.setattr(discovery, "publishers", lambda root: {"private-messages": spec})
    monkeypatch.setattr(discovery, "_mcp", list_only)
    registry = CapabilityRegistry(tmp_path)
    entry, = registry.discover("private-messages", "write")
    assert calls == ["tools/list"]
    registry.set_state(entry["id"], entry["version"], "registered")
    registry.set_grant(entry["id"], entry["version"], BOT, "local", True)
    task = work(tmp_path, submit(tmp_path, service="private-messages"))
    assert task.status in {"failed", "paused"}
    assert (task.pause_detail or {}).get("action", {}).get("kind") != "call_capability"
    assert calls == ["tools/list"]
