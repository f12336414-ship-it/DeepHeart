import hashlib
import json

import pytest

from fastbot.cli import main
from fastbot.recipes import approve_import, import_recipe, inspect_import
from fastbot.registry import BotCard, BotRegistry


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
    monkeypatch.setenv("FASTBOT_PROVIDER_TOKEN", "credential-never-exported")
    card = BotCard("docs", "Docs", "Write release notes", "private-prompt-with-memory", tools=("write",),
                   permissions={"edit"}, model_tier="long_context")
    sender = tmp_path / "sender-state"
    receiver = tmp_path / "receiver-state"
    BotRegistry(sender / "relay.sqlite").register(card)
    assert main(["--state-dir", str(sender), "bot", "export", "docs", "--skill-root", str(root),
                 "--approved-skills", str(approved_file), "--skill", "release-notes", "--env-name", "FASTBOT_PROVIDER_TOKEN",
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
