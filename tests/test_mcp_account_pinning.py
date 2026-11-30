"""Keep one service account throughout a multi-step task, including after another login."""
import json

import pytest

from deepheart.capabilities import mcp_accounts
from deepheart.capabilities.connections import ConnectionUnavailable
from deepheart.entrypoints.channels import LocalChannels
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows import liepin_projects, mcp_session
from deepheart.workflows.worker import CodingWorker
from test_liepin_projects import authorized_task
from test_mcp_session import recruitment
from test_registry_task_scopes import account_form, approve, stage, submit, work


@pytest.fixture
def service(monkeypatch, recruitment):
    calls, rejected = [], set()

    async def call(spec, bundle, name, arguments, secret, *, before_write=None):
        calls.append((name, secret))
        if secret in rejected:
            raise mcp_accounts.AccountRequired("401 Unauthorized")
        if before_write:
            before_write()
        return f"{name}-{secret}"

    def plan(root, models, system, prompt, schema, stopping):
        data = json.loads(prompt)
        if schema is mcp_session.Plan:
            second = "apply" if "apply" in data["tools"] else "search"
            return schema(steps=[{"goal": "查岗位", "tool": "search"}, {"goal": "进一步处理", "tool": second}])
        if schema is mcp_session.Inputs:
            field = "role" if data["step"]["tool"] == "search" else "job_id"
            return schema(arguments_json=json.dumps({field: "job-28"}))
        assert schema is mcp_session.Coverage
        return schema()

    monkeypatch.setattr(mcp_accounts, "call_account_tool", call)
    monkeypatch.setattr(mcp_session, "_ask", plan)
    monkeypatch.setattr(mcp_session, "read_answer", lambda root, models, request, result, stopping: result)
    return calls, rejected


def login(root, paused, secret):
    queue = LocalChannels(root).queue
    return mcp_session.authorize_session(root, queue, paused, paused.pause_version, secret)


def one_turn(root, task_id):
    worker = CodingWorker(root, "account-pin-test", lambda: pytest.fail("unexpected coding"), pool="light")
    try:
        task = worker.run_once()
        assert task.task_id == task_id
        return task
    finally:
        worker.mark_stopped()


@pytest.mark.parametrize("access", ["read", "write"])
def test_fresh_tasks_use_current_account_but_inflight_business_stays_on_original(tmp_path, service, access):
    calls, rejected = service
    channels = LocalChannels(tmp_path)
    first = work(tmp_path, submit(tmp_path, requires=access))
    stage(first, "enable_capability")
    seed = account_form(work(tmp_path, approve(tmp_path, first)))
    channels.cancel(login(tmp_path, seed, "account-A").task_id)

    # Keep a real account-renewal form pending while the previous token can still serve another task.
    rejected.add("account-A")
    renewal = account_form(work(tmp_path, submit(tmp_path, requires=access)))
    rejected.clear()
    task = submit(tmp_path, requires=access)
    for _ in range(8):
        task = one_turn(tmp_path, task.task_id)
        if task.payload.get("mcp_session", {}).get("completed"):
            break
    assert len(task.payload["mcp_session"]["completed"]) == 1
    if access == "write":
        task = work(tmp_path, task)
        stage(task, "call_capability")

    channels.cancel(login(tmp_path, renewal, "account-B").task_id)
    calls.clear()
    if access == "write":
        task = approve(tmp_path, task)
    completed = work(tmp_path, task)
    assert completed.status == "completed"
    assert calls == [("apply" if access == "write" else "search", "account-A")]

    calls.clear()
    next_task = work(tmp_path, submit(tmp_path, requires=access))
    assert calls and {account for _, account in calls} == {"account-B"}
    if access == "write":
        channels.cancel(next_task.task_id)
    calls.clear()
    other = work(tmp_path, submit(tmp_path, channel="qq", peer="other-owner", requires=access))
    stage(other, "grant_capability")
    assert not calls


def test_old_inflight_write_without_a_pinned_account_requires_a_new_task(tmp_path, service):
    calls, _ = service
    channels = LocalChannels(tmp_path)
    initial = work(tmp_path, submit(tmp_path))
    seed = account_form(work(tmp_path, approve(tmp_path, initial)))
    channels.cancel(login(tmp_path, seed, "account-A").task_id)
    task = work(tmp_path, submit(tmp_path))
    stage(task, "call_capability")
    # Earlier versions stored only the shared grant. Recreate that persisted task representation.
    with channels.queue._db.write() as db:
        db.execute("DELETE FROM task_mcp_grants WHERE task_id=?", (task.task_id,))
    calls.clear()
    response = work(tmp_path, approve(tmp_path, task))
    assert response.status == "paused" and response.pause_detail["kind"] == "connection_discovery"
    assert "原账号" in response.pause_detail["summary"]
    assert not calls


def test_recover_original_account_preserves_new_binding_and_rejects_substitution(tmp_path, service):
    calls, rejected = service
    channels = LocalChannels(tmp_path)
    initial = work(tmp_path, submit(tmp_path, requires="read"))
    seed = account_form(work(tmp_path, approve(tmp_path, initial)))
    channels.cancel(login(tmp_path, seed, "account-A").task_id)
    rejected.add("account-A")
    renewal = account_form(work(tmp_path, submit(tmp_path, requires="read")))
    rejected.clear()
    task = submit(tmp_path, requires="read")
    for _ in range(8):
        task = one_turn(tmp_path, task.task_id)
        if task.payload.get("mcp_session", {}).get("completed"):
            break
    assert len(task.payload["mcp_session"]["completed"]) == 1
    channels.cancel(login(tmp_path, renewal, "account-B").task_id)
    rejected.add("account-A")
    calls.clear()
    repair = account_form(work(tmp_path, task))
    assert calls == [("search", "account-A")]
    assert repair.pause_detail["require_original_account"] and repair.pause_detail["reconnect_original"]
    calls.clear()
    with pytest.raises(ConnectionUnavailable, match="原凭据"):
        login(tmp_path, repair, "account-B")
    assert not calls
    rejected.clear()
    assert work(tmp_path, login(tmp_path, repair, "account-A")).status == "completed"
    assert calls and all(account == "account-A" for _, account in calls)
    calls.clear()
    assert work(tmp_path, submit(tmp_path, requires="read")).status == "completed"
    assert calls and all(account == "account-B" for _, account in calls)


def test_project_sync_cannot_borrow_shared_login_for_unpinned_task(tmp_path, monkeypatch):
    queue = LocalChannels(tmp_path).queue
    task = authorized_task(tmp_path, "hiring")
    with queue._db.write() as db:
        db.execute("DELETE FROM task_mcp_grants WHERE task_id=?", (task.task_id,))
    monkeypatch.setattr(liepin_projects.CapabilityRegistry, "saved_account", lambda *_: "another-account")
    with pytest.raises(TaskConflict, match="原猎聘账号"):
        liepin_projects._account(tmp_path, queue, task)
