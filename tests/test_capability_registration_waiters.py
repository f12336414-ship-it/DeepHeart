from dataclasses import replace

import pytest

from deepheart.capabilities import discovery
from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.entrypoints.channels import LocalChannels
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.scheduler import TaskConflict, TaskQueue
from deepheart.workflows import mcp_session
from deepheart.workflows.worker import CodingWorker
from test_mcp_session import configure_planner, recruitment
from test_registry_task_scopes import BOT, REQUEST, account_form, approve, stage, submit, work


def worker(root):
    return CodingWorker(root, "read-registration", lambda: pytest.fail("unexpected coding task"), pool="light")


def test_persistent_read_consent_requeues_only_matching_initial_registrations(tmp_path, monkeypatch, recruitment):
    channels = LocalChannels(tmp_path)
    source = work(tmp_path, submit(tmp_path, requires="read", channel="qq"))
    registry = channels.stores.registry()
    registry.register(replace(registry.get(BOT), bot_id="second-reader", name="另一个助手"))
    same = work(tmp_path, submit(tmp_path, requires="read", channel="qq"))
    others = [
        work(tmp_path, submit(tmp_path, requires="read", channel="qq", peer="another")),
        work(tmp_path, submit(tmp_path, requires="read", channel="qq", bot="second-reader")),
        work(tmp_path, submit(tmp_path, requires="read", channel="qq", simulated=True)),
        work(tmp_path, submit(tmp_path, requires="read", channel="weixin")),
        work(tmp_path, submit(tmp_path, requires="write", channel="qq")),
    ]
    with monkeypatch.context() as changed_version:
        changed_version.setitem(discovery.PUBLISHERS["recruitment"], "tools", {"search", "resume"})
        other_version = work(tmp_path, submit(tmp_path, requires="read", channel="qq"))
    assert stage(other_version, "enable_capability")["registry"]["version"] != stage(same, "enable_capability")["registry"]["version"]
    others.append(other_version)
    expired = work(tmp_path, submit(tmp_path, requires="read", channel="qq"))
    with Conversations(tmp_path).db.write() as db:
        db.execute("UPDATE chat_inbox SET expires=0 WHERE id=?", (expired.task_id,))
    others.append(expired)
    stage(same, "enable_capability")
    approve(tmp_path, source)
    assert worker(tmp_path).run_once().task_id == source.task_id
    awakened = channels.status(same.task_id)
    assert awakened.status == "queued"
    assert awakened.approval is None and awakened.pause_detail is None
    with pytest.raises((TaskConflict, ValueError)):
        approve(tmp_path, same)
    for _ in range(4):
        worker(tmp_path).run_once()
    for item in (source, same):
        account_form(channels.status(item.task_id))
    for other in others:
        stage(channels.status(other.task_id), "enable_capability")
    assert not recruitment


def test_single_use_grant_leaves_other_registration_for_consent(tmp_path, recruitment):
    source = work(tmp_path, submit(tmp_path, requires="read"))
    same = work(tmp_path, submit(tmp_path, requires="read"))
    account_form(work(tmp_path, approve(tmp_path, source, once=True)))
    stage(LocalChannels(tmp_path).status(same.task_id), "enable_capability")
    account_form(work(tmp_path, approve(tmp_path, same, once=True)))
    assert not recruitment


@pytest.mark.parametrize("change", ["reenable_package", "revoke_permission"])
def test_old_single_use_form_cannot_cross_reactivation_or_revocation(tmp_path, recruitment, change):
    source = work(tmp_path, submit(tmp_path, requires="read"))
    same = work(tmp_path, submit(tmp_path, requires="read"))
    ticket = stage(same, "enable_capability")["registry"]
    account_form(work(tmp_path, approve(tmp_path, source, once=True)))
    registry = CapabilityRegistry(tmp_path)
    if change == "reenable_package":
        registry.set_state(ticket["id"], ticket["version"], "disabled")
        registry.set_state(ticket["id"], ticket["version"], "registered")
    else:
        registry.set_grant(ticket["id"], ticket["version"], BOT, "local", False)
    outcome = work(tmp_path, approve(tmp_path, same, once=True))
    assert outcome.status == "failed" and "mcp_session" not in outcome.payload
    assert not recruitment


def test_regrant_wakes_current_tickets_but_never_superseded_permission_epoch(tmp_path, recruitment):
    channels, registry = LocalChannels(tmp_path), CapabilityRegistry(tmp_path)
    discovery_form = work(tmp_path, submit(tmp_path, requires="read"))
    package = stage(discovery_form, "enable_capability")["registry"]
    registry.set_state(package["id"], package["version"], "registered")
    stale = work(tmp_path, submit(tmp_path, requires="read"))
    stage(stale, "grant_capability")
    registry.set_grant(package["id"], package["version"], BOT, "local", False)
    source = work(tmp_path, submit(tmp_path, requires="read"))
    current = work(tmp_path, submit(tmp_path, requires="read"))
    assert stage(source, "grant_capability")["registry"]["epoch"] > 0
    approve(tmp_path, source)
    worker(tmp_path).run_once()
    assert channels.status(current.task_id).status == "queued"
    for old in (stale, discovery_form):
        assert channels.status(old.task_id).status == "paused"
    assert not recruitment


def test_read_consent_leaves_actual_write_confirmation_pending(tmp_path, monkeypatch, recruitment):
    channels = LocalChannels(tmp_path)
    configure_planner(monkeypatch, "booked", REQUEST)
    write = work(tmp_path, submit(tmp_path, requires="write"))
    form = account_form(work(tmp_path, approve(tmp_path, write, once=True)))
    authorized = mcp_session.authorize_session(tmp_path, channels.queue, form, form.pause_version, "local-test-grant")
    confirmation = work(tmp_path, authorized)
    stage(confirmation, "call_capability")
    source = work(tmp_path, submit(tmp_path, requires="read"))
    work(tmp_path, approve(tmp_path, source))
    stage(channels.status(write.task_id), "call_capability")
    assert not recruitment


@pytest.mark.parametrize("change", ["grant", "package"])
def test_worker_rechecks_after_wake_before_pinning_or_reading(tmp_path, recruitment, change):
    source = work(tmp_path, submit(tmp_path, requires="read"))
    same = work(tmp_path, submit(tmp_path, requires="read"))
    ticket = stage(same, "enable_capability")["registry"]
    channels, registry = LocalChannels(tmp_path), CapabilityRegistry(tmp_path)
    approve(tmp_path, source)
    assert worker(tmp_path).run_once().task_id == source.task_id
    assert channels.status(same.task_id).status == "queued"
    channels.cancel(source.task_id)
    if change == "grant":
        registry.set_grant(ticket["id"], ticket["version"], BOT, "local", False)
    else:
        registry.set_state(ticket["id"], ticket["version"], "disabled")
    outcome = work(tmp_path, channels.status(same.task_id))
    if change == "grant":
        stage(outcome, "grant_capability")
    else:
        assert outcome.status == "failed"
    assert "mcp_session" not in outcome.payload and not recruitment


def test_registration_between_capability_lookup_and_pause_cannot_lose_wakeup(tmp_path, monkeypatch, recruitment):
    source = work(tmp_path, submit(tmp_path, requires="read"))
    same = submit(tmp_path, requires="read")
    wait = TaskQueue.wait_for_read_registration
    def approve_source_before_pause(queue, lease, detail):
        if lease.task.task_id == same.task_id:
            approve(tmp_path, source)
            assert worker(tmp_path).run_once().task_id == source.task_id
        return wait(queue, lease, detail)
    monkeypatch.setattr(TaskQueue, "wait_for_read_registration", approve_source_before_pause)
    awakened = worker(tmp_path).run_once()
    assert awakened.task_id == same.task_id and awakened.status == "queued"
    assert awakened.approval is None and awakened.pause_detail is None and not recruitment
