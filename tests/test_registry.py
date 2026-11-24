from dataclasses import FrozenInstanceError, replace

import pytest

from deepheart.bots.registry import BotCard, BotRegistry, RegistryConflict


def test_factory_prompt_only_initializes_unclaimed_builtin_names(tmp_path):
    registry = BotRegistry(tmp_path / "state.db")
    original = BotCard("analyst", "Analyst", "Analyze", "First prompt")
    registry.ensure_builtin(original)
    candidate = registry.propose_version(replace(original, system_prompt="Operator prompt"), expected_version=1)
    active = registry.promote_version("analyst", candidate.card.version, expected_version=1, evidence="test")
    registry.ensure_builtin(replace(original, system_prompt="New factory prompt"))
    assert registry.get("analyst") == active
    assert registry.get_version("analyst", 1) == original
    claimed = replace(original, bot_id="other")
    registry.register(claimed)
    with pytest.raises(RegistryConflict):
        registry.ensure_builtin(claimed)


def test_directory_is_create_only_and_replay_safe_across_restarts(tmp_path):
    db = tmp_path / "state.db"
    seed = BotCard("coder", "编码", "写代码", "私有提示", tools=["code"], permissions={"edit"})
    BotRegistry(db).register(seed, operation_id="seed/coder")
    registry = BotRegistry(db)
    assert registry.register(seed, operation_id="seed/coder") == seed
    with pytest.raises(FrozenInstanceError):
        registry.get("coder").name = "changed"
    with pytest.raises(RegistryConflict):
        registry.register(replace(seed, duty="different"), operation_id="seed/coder")
    with pytest.raises(RegistryConflict):
        registry.register(seed)
    assert registry.lookup("代码") == [{"bot_id": "coder", "name": "编码", "duty": "写代码", "tools": ("code",)}]
    registry.set_archived("coder", True)
    assert BotRegistry(db).get("coder").status == "archived"
    assert registry.lookup("code") == []
    assert registry.set_archived("coder", False).status == "active"


def test_tool_delegation_checks_trusted_requirements_and_runtime_grants(tmp_path):
    registry = BotRegistry(tmp_path / "state.db", tool_permissions={"code": {"edit"}, "review": {"read", "audit"}})
    parent = BotCard("coder", "Coder", "Code", "prompt", tools=("code", "review", "undeclared"), permissions={"edit", "read"})
    registry.register(parent)
    assert registry.effective_tools(parent.bot_id) == ("code",)
    assert registry.effective_tools(parent.bot_id, permissions={"read", "audit", "admin"}) == ()

    child = BotCard("worker", "Worker", "Code", "subtask", tools=("code",), permissions={"edit"}, lifecycle="ephemeral")
    with pytest.raises(PermissionError):
        registry.register(child, creator_id="coder")
    with pytest.raises(PermissionError):
        registry.register(child, creator_id="coder", task_id="first", creator_permissions={"read", "audit"})
    with pytest.raises(PermissionError):
        registry.register(child, creator_id="coder", task_id="first", creator_tools={"review"})
    with pytest.raises(PermissionError):
        registry.register(replace(child, tools=("review",)), creator_id="coder", task_id="first")
    with pytest.raises(RegistryConflict):
        registry.register(replace(child, bot_id="coder"), creator_id="coder", task_id="first")
    registry.register(child, creator_id="coder", task_id="first", operation_id="hop/1/spawn")
    assert registry.effective_tools(child.bot_id, task_id="first") == ("code",)
    with pytest.raises(KeyError):
        registry.get(child.bot_id)
    with pytest.raises(KeyError):
        registry.get(child.bot_id, task_id="other")
    registry.register(replace(child, name="Other worker"), creator_id="coder", task_id="other")
    assert registry.get(child.bot_id, task_id="other").name == "Other worker"
    with pytest.raises(RegistryConflict):
        registry.register(replace(child, bot_id="different"), creator_id="coder", task_id="first", operation_id="hop/1/spawn")


def test_candidate_promotion_rollback_and_seed_replay_preserve_history(tmp_path):
    db = tmp_path / "state.db"
    registry = BotRegistry(db)
    seed = BotCard("coder", "Coder", "Code", "first prompt", tools=("code",), permissions={"edit"})
    registry.register(seed, operation_id="seed/coder")
    with pytest.raises(PermissionError):
        registry.propose_version(replace(seed, permissions={"edit", "publish"}), expected_version=1)
    second = registry.propose_version(replace(seed, system_prompt="new prompt"), expected_version=1)
    assert second.card.version == 2 and second.evidence is None
    assert registry.get("coder") == seed
    with pytest.raises(ValueError):
        registry.promote_version("coder", 2, expected_version=1, evidence="")
    approved = registry.promote_version("coder", 2, expected_version=1, evidence="eval:repeatable")
    assert approved.system_prompt == "new prompt"
    restarted = BotRegistry(db)
    assert restarted.register(seed, operation_id="seed/coder") == approved
    reverted = restarted.rollback_version("coder", 1, expected_version=2, evidence="eval:regression")
    assert reverted == seed
    assert [version.card.version for version in restarted.list_versions("coder")] == [1, 2]
    assert restarted.propose_version(replace(seed, system_prompt="next"), expected_version=1).card.version == 3


def test_cooling_respects_reservation_and_pinned_seed(tmp_path):
    registry = BotRegistry(tmp_path / "state.db")
    registry.register(BotCard("seed", "Seed", "Pinned", "protected"), operation_id="seed/default")
    registry.register(BotCard("other", "Other", "Control", "private"))
    now = registry.usage("other").last_used
    assert registry.cool_unreserved(reserved_bot_ids={"other"}, now=now + 601) == []
    assert registry.cool_unreserved(now=now + 601)[0].cooling == "idle"
    assert registry.get("other").status == "active"
    assert registry.cool_unreserved(now=now + 31 * 86400)[0].cooling == "archived"
    assert registry.lookup("Other") == []
    assert registry.cool_unreserved(now=now + 91 * 86400)[0].cooling == "cold"
    assert registry.cool_unreserved(now=now + 181 * 86400)[0].cooling == "purged"
    assert registry.usage("seed").cooling == "active"
    with pytest.raises(RegistryConflict):
        registry.revive("other")
