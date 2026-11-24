import hashlib
import json

import pytest

from deepheart.entrypoints.cli import main
from deepheart.bots.recipes import approve_import, import_recipe, inspect_import
from deepheart.bots.registry import BotCard, BotRegistry


def test_reviewed_roundtrip_excludes_private_payload_and_imports_without_grants(tmp_path, monkeypatch, capsys):
    root = tmp_path / "skills"
    skill = root / "release-notes" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Reviewed writing instructions", encoding="utf-8")
    approved = {"release-notes": hashlib.sha256(skill.read_bytes()).hexdigest()}
    approved_file = tmp_path / "reviewed.json"
    approved_file.write_text(json.dumps(approved), encoding="utf-8")
    prompt_file = tmp_path / "public-prompt.md"
    prompt_file.write_text("Public prompt for release notes", encoding="utf-8")
    prompt_hash = hashlib.sha256(prompt_file.read_bytes()).hexdigest()
    monkeypatch.setenv("DEEPHEART_PROVIDER_TOKEN", "credential-never-exported")
    card = BotCard("docs", "Docs", "Write release notes", "private-prompt-with-memory", tools=("write",),
                   permissions={"edit"}, model_tier="long_context")
    sender = tmp_path / "sender-state"
    receiver = tmp_path / "receiver-state"
    BotRegistry(sender / "relay.sqlite").register(card)
    assert main(["--state-dir", str(sender), "bot", "export", "docs", "--skill-root", str(root),
                 "--approved-skills", str(approved_file), "--skill", "release-notes", "--env-name", "DEEPHEART_PROVIDER_TOKEN",
                 "--public-prompt", str(prompt_file), "--prompt-sha256", prompt_hash]) == 0
    exported = capsys.readouterr().out
    recipe = json.loads(exported)
    assert "private-prompt-with-memory" not in exported and "credential-never-exported" not in exported
    assert "# Reviewed writing instructions" in exported and "Public prompt for release notes" in exported

    bundle = tmp_path / "handoff.json"
    bundle.write_text(exported, encoding="utf-8")
    skill.unlink()
    prompt_file.unlink()
    assert main(["--state-dir", str(receiver), "bot", "import", str(bundle)]) == 0
    written = json.loads(capsys.readouterr().out)
    assert written["status"] == "archived" and written["permissions"] == []
    registry = BotRegistry(receiver / "relay.sqlite", tool_permissions={"write": {"edit"}})
    imported = registry.get("docs")
    assert imported.status == "archived" and imported.tools == () and imported.permissions == frozenset()
    assert imported.system_prompt == ""
    assert imported.model_tier is None
    assert import_recipe(registry, recipe) == imported
    assert registry.lookup("Docs") == []
    assert main(["--state-dir", str(receiver), "bot", "revive", "docs"]) == 1
    with pytest.raises(PermissionError):
        approve_import(registry, "docs", digest="wrong", reviewer="owner", approval_reference="review:1")
    data = inspect_import(registry, "docs")
    assert data["digest"] == written["sha256"] and data["reviewer"] is None
    approved_bot = approve_import(registry, "docs", digest=data["digest"], reviewer="owner", approval_reference="review:1")
    assert "Public prompt for release notes" in approved_bot.system_prompt
    assert "# Reviewed writing instructions" in approved_bot.system_prompt
    assert approved_bot.status == "archived" and approved_bot.permissions == frozenset()
    assert approved_bot.model_tier == card.model_tier
    assert main(["--state-dir", str(receiver), "bot", "revive", "docs"]) == 0
    assert registry.effective_tools("docs") == ()

    recipe["skills"][0]["text"] = "# Changed after review"
    with pytest.raises(PermissionError):
        import_recipe(registry, recipe, bot_id="docs2")
    with pytest.raises(ValueError):
        import_recipe(registry, {**recipe, "memory": "untrusted raw memory"})


def test_import_recipe_atomic_rollback_no_double_approve_and_cold_archive(tmp_path):
    import hashlib
    import sqlite3

    from deepheart.bots.lifecycle.cold_storage import pack_bot
    from deepheart.bots.recipes import approve_import, import_recipe, inspect_import
    from deepheart.bots.registry import BotRegistry

    prompt_text = "Public cold-restorable recipe prompt"
    prompt_sha = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()

    def make_recipe(bot_id: str) -> dict:
        return {
            "schema": 2,
            "blueprint": {
                "bot_id": bot_id,
                "name": f"Name {bot_id}",
                "duty": "Read imported reference",
                "version": 1,
                "prompt": {"text": prompt_text, "sha256": prompt_sha},
                "model_tier": "fast",
            },
            "manifest": {"tools": [], "permissions": []},
            "skills": [],
            "env.spec": [],
        }

    registry = BotRegistry(tmp_path / "relay.sqlite")
    import_recipe(registry, make_recipe("seed-import"))
    digest = inspect_import(registry, "seed-import")["digest"]
    approve_import(registry, "seed-import", digest=digest, reviewer="owner", approval_reference="rev:1")
    with pytest.raises(PermissionError, match="already been approved"):
        approve_import(registry, "seed-import", digest=digest, reviewer="owner", approval_reference="rev:2")

    with registry._db.write() as conn:
        conn.execute(
            "CREATE TRIGGER abort_import BEFORE INSERT ON imported_bot_recipes "
            "WHEN NEW.bot_id = 'atomic-fail' BEGIN SELECT RAISE(ABORT, 'abort import'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="abort import"):
        import_recipe(registry, make_recipe("atomic-fail"))
    with pytest.raises(KeyError):
        registry.get("atomic-fail")

    import_recipe(registry, make_recipe("cold-import"))
    with registry._db.write() as conn:
        pack_bot(conn, "cold-import", now=100.0, purge=False)
        conn.execute("UPDATE bot_usage SET cooling = 'cold' WHERE task_scope = '' AND bot_id = 'cold-import'")
    cold_info = inspect_import(registry, "cold-import")
    assert cold_info["bundle"] is not None
    approved = approve_import(
        registry, "cold-import", digest=cold_info["digest"], reviewer="owner", approval_reference="rev:cold",
    )
    assert prompt_text in approved.system_prompt
    revived = registry.set_archived("cold-import", False)
    assert revived.status == "active"
