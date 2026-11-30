import hashlib
from dataclasses import replace

import pytest
from mcp import types

from deepheart.bots.registry import BotCard, BotRegistry
from deepheart.capabilities import discovery, workflow_skills
from deepheart.capabilities.mcp_accounts import _manifest
from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.task_ownership import task_binding
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import identity
from deepheart.scheduling.scheduler import queue_for


def test_bundled_instructions_pin_bytes_and_declare_both_integrations():
    (candidate, skill), = workflow_skills.bundled_skills()
    assert candidate["name"] == skill.name == "liepin-projects"
    assert candidate["kind"] == "local_document" and candidate["provider"] == "DeepHeart"
    assert candidate["source"] == skill.source == "deepheart:workflow/liepin-projects"
    assert candidate["revision"] == skill.sha256 == hashlib.sha256(skill.body.encode()).hexdigest()
    assert {d["kind"] for d in candidate["dependencies"]} == {"account_mcp", "paired_desktop"}
    assert "Windows" in candidate["runtime"] and "每次写入" in candidate["permission"]


def test_center_lists_workflow_dependencies_without_accessing_either(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow_skills, "desktop", lambda *_a, **_k: pytest.fail("listing opened a desktop"))
    monkeypatch.setattr(discovery, "search_catalogs", lambda *_a, **_k: pytest.fail("bundled skill fetched a catalog"))
    registry = CapabilityRegistry(tmp_path)
    (candidate, _), = workflow_skills.bundled_skills()
    registry.discover("liepin-projects", "guidance")
    entry = next(i for i in registry.inventory()["entries"] if i["name"] == "liepin-projects")
    assert entry["dependencies"] == [d["label"] for d in candidate["dependencies"]]
    assert not entry["grants"] and entry["runtime"] == candidate["runtime"]
    registry.set_state(entry["id"], entry["version"], "disabled", generation=entry["generation"])
    assert next(i for i in registry.inventory()["entries"] if i["id"] == entry["id"])["status"] == "disabled"


def paired_task(root, *, recipient="owner", grant=True, pair=True, wrong_owner=False):
    queue, registry = queue_for(root), CapabilityRegistry(root)
    (candidate, skill), = workflow_skills.bundled_skills()
    role = BotRegistry(root / "relay.sqlite")
    bot = "recruiter"
    if not role.list_all():
        role.register(BotCard(bot, "招聘助手", "核对项目", "按附件核对项目"))
    binding = identity(bot, "qq", "example", recipient)
    chat = Conversations(root)
    chat.configure(binding, "example", recipient, [bot], new_binding=(bot, b"fixture"))
    task_id = chat.receive("example", recipient, "source", "补齐项目")
    chat.pin(task_id, {"bot": bot})
    chat.submitted(task_id)
    provider = discovery.publishers(root)["liepin"]
    bundle = _manifest("liepin", provider, "read",
                       [types.Tool(name=name, inputSchema={"type": "object"}) for name in ("my-resume", "user-search-job")])
    queue.submit({"bot_id": bot, "kind": "connection", "chat_context": {"inbound": task_id},
                  "mcp_session": {"bundle": bundle}}, task_id=task_id, pool="light")
    if grant:
        login = queue.pause(queue.claim("test", pool="light"),
                            {"kind": "connection_authorization", "connector": "account_mcp"})
        sealed = GrantCipher(root).seal(bot, "account_mcp", "liepin", "other" if wrong_owner else task_id,
                                       [provider["endpoint"], bundle["revision"], "test-only"])
        queue.authorize_mcp(task_id, login.pause_version, bundle["revision"], sealed)
    review = queue.pause(queue.claim("test", pool="light"),
                         {"kind": "approval_required", "action": {"kind": "review_record", "task": task_id}})
    if pair:
        review = queue.pair_project_window(task_id, review.pause_version,
                                           {"file": "示例.pdf", "fingerprint": "a" * 64}, start=False)
    for item, doc in ((candidate, skill), (bundle, None)):
        ref = registry.observe(item, doc)
        registry.set_state(ref["id"], ref["version"], "registered")
    return review, registry, candidate, binding


def screen(action, *, fingerprint):
    assert action == "attachment-controls" and fingerprint == "a" * 64
    return {"site": "c.liepin.com", "fingerprint": fingerprint, "source": "示例.pdf"}


def check(root, task, registry):
    return workflow_skills.check_workflow(root, task, "liepin-projects", registry=registry, binding_for=task_binding)


def test_legacy_pair_pins_one_execution_without_a_reusable_grant(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow_skills, "desktop", screen)
    task, registry, candidate, binding = paired_task(tmp_path)
    assert check(tmp_path, task, registry).name == "liepin-projects"
    assert not registry.check(task.task_id, candidate, "recruiter", binding)["persistent"]
    assert not registry.ticket(candidate, "recruiter", binding)["granted"]
    assert check(tmp_path, task, registry).sha256 == candidate["revision"]
    other, _, _, _ = paired_task(tmp_path, recipient="other", pair=False)
    with pytest.raises(PermissionError, match="配对"):
        check(tmp_path, other, registry)
    forged = replace(other, payload={**other.payload, "mcp_session": task.payload["mcp_session"]})
    with pytest.raises(PermissionError, match="变化"):
        check(tmp_path, forged, registry)


def test_disable_during_desktop_check_prevents_task_pin(tmp_path, monkeypatch):
    task, registry, candidate, binding = paired_task(tmp_path)
    def disable_while_checking(action, *, fingerprint):
        ref = registry.ticket(candidate, "recruiter", binding)
        registry.set_state(ref["id"], ref["version"], "disabled")
        return screen(action, fingerprint=fingerprint)
    monkeypatch.setattr(workflow_skills, "desktop", disable_while_checking)
    with pytest.raises(PermissionError):
        check(tmp_path, task, registry)
    with registry.db.connect() as db:
        assert db.execute("SELECT count(*) FROM capability_task_uses WHERE task=?", (task.task_id,)).fetchone()[0] == 0


@pytest.mark.parametrize("problem", [
    "missing-account", "wrong-task-account", "missing-window", "changed-window", "channel-revoked",
    "skill-disabled", "skill-revoked", "mcp-disabled", "mcp-revoked", "archived-bot",
])
def test_workflow_stops_before_any_read_or_write_effect(tmp_path, monkeypatch, problem):
    task, registry, candidate, binding = paired_task(
        tmp_path, grant=problem != "missing-account", pair=problem != "missing-window",
        wrong_owner=problem == "wrong-task-account",
    )
    def read_window(action, *, fingerprint):
        assert problem == "changed-window"
        return {**screen(action, fingerprint=fingerprint), "fingerprint": "b" * 64}
    monkeypatch.setattr(workflow_skills, "desktop", read_window)
    if problem.endswith("disabled") or problem in ("skill-revoked", "mcp-revoked"):
        item = candidate if problem.startswith("skill") else task.payload["mcp_session"]["bundle"]
        ticket = registry.ticket(item, "recruiter", binding)
        if problem.endswith("disabled"):
            registry.set_state(ticket["id"], ticket["version"], "disabled")
        else:
            registry.set_grant(ticket["id"], ticket["version"], "recruiter", binding, False)
    if problem == "channel-revoked":
        Conversations(tmp_path).disable(binding)
    if problem == "archived-bot":
        BotRegistry(tmp_path / "relay.sqlite").set_archived("recruiter", True)
    with pytest.raises(PermissionError):
        check(tmp_path, task, registry)
