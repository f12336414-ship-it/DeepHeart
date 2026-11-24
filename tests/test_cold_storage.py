import gzip
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from deepheart.bots.lifecycle.optimization import OptimizationStore
from deepheart.bots.registry import BotCard, BotRegistry, RegistryConflict
from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.workflows.runtime_gc import collect_runtime


def test_dormant_recipe_is_compressed_restored_and_eventually_erased(tmp_path):
    db = tmp_path / "relay.sqlite"
    registry = BotRegistry(db, tool_permissions={"edit": {"write"}})
    original = BotCard("historian", "Historian", "Review", "persistent procedure\n" * 400,
                       tools=("edit",), permissions={"write"})
    registry.register(original, operation_id="historian-register")
    draft = registry.propose_version(replace(original, system_prompt="new " + original.system_prompt), expected_version=1)
    reviewed = registry.promote_version(original.bot_id, draft.card.version, expected_version=1, evidence="eval:1")
    origin = registry.usage(original.bot_id).last_used
    registry.cool_unreserved(now=origin + 91 * 86400)
    archived = registry.get(original.bot_id)
    assert archived.status == "archived" and archived.system_prompt == "" and registry.effective_tools(original.bot_id) == ()
    with closing(sqlite3.connect(db)) as conn:
        packed, digest = conn.execute("SELECT payload, digest FROM bot_cold_storage").fetchone()
    assert len(packed) < 1000 and len(digest) == 64
    assert json.loads(gzip.decompress(packed))["current"] is not None
    assert registry.register(original, operation_id="historian-register") == archived
    restored = BotRegistry(db, tool_permissions={"edit": {"write"}}).revive(original.bot_id)
    assert restored == reviewed and registry.effective_tools(original.bot_id) == ("edit",)
    assert registry.get_version(original.bot_id, 1) == original
    assert registry.list_versions(original.bot_id)[-1].evidence == "eval:1"

    origin = registry.usage(original.bot_id).last_used
    registry.cool_unreserved(now=origin + 91 * 86400)
    memory = MemoryStore(tmp_path / "memory.sqlite")
    principal = MemoryPrincipal("task", "historian", "project", True)
    candidate = memory.save_candidate(principal, "lesson", "Keep completed records", source_ref="test-proof")
    memory.confirm_candidate(candidate, verifier="owner", evidence="test-proof")
    registry.cool_unreserved(now=origin + 181 * 86400)
    with closing(sqlite3.connect(db)) as conn:
        packed, audit = conn.execute("SELECT payload, digest FROM bot_cold_storage").fetchone()
    assert packed is None and len(audit) == 64
    assert registry.list_versions(original.bot_id)[-1].evidence == "eval:1"
    assert memory.search(MemoryPrincipal("new", "peer", "project"), "completed records")[0]["verified"]
    with pytest.raises(RegistryConflict):
        registry.revive(original.bot_id)


def test_periodic_collection_keeps_live_trial_and_cold_integrity_matters(tmp_path):
    registry = BotRegistry(tmp_path / "relay.sqlite")
    for bot in ("trial", "unused"):
        registry.register(BotCard(bot, bot, "Test", "private role configuration"))
    OptimizationStore(tmp_path).stage(registry, "trial", "space")
    collected = collect_runtime(tmp_path, now=registry.usage("unused").last_used + 100 * 86400)
    assert [item.bot_id for item in collected.bot_states_changed] == ["unused"]
    assert registry.usage("trial").cooling == "active"
    assert registry.usage("unused").cooling == "cold"
    with closing(sqlite3.connect(tmp_path / "relay.sqlite")) as conn, conn:
        conn.execute("UPDATE bot_cold_storage SET payload = ? WHERE bot_id = 'unused'", (b"tampered",))
    with pytest.raises(PermissionError):
        registry.revive("unused")
    assert registry.get("unused").status == "archived"
