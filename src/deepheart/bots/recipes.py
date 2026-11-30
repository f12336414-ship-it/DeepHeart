from __future__ import annotations

import gzip
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from deepheart.bots.lifecycle.cold_storage import restore_bot
from deepheart.runtime.models.model_router import MODEL_TIERS
from .registry import BotCard, BotRegistry
from deepheart.runtime.storage.store import _json


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]{0,63}\Z")
_SKILL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_ENV_NAME = re.compile(r"[A-Z_][A-Z_0-9]{0,79}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_CONTENT_LIMIT = 64 * 1024
_SCHEMA = """
CREATE TABLE IF NOT EXISTS imported_bot_recipes (
    bot_id TEXT PRIMARY KEY NOT NULL,
    digest TEXT NOT NULL,
    bundle TEXT NOT NULL,
    reviewer TEXT,
    approval_reference TEXT
);
"""


def _names(values: Iterable[str], pattern: re.Pattern[str], label: str) -> list[str]:
    values = tuple(values)
    if any(not isinstance(value, str) or not pattern.fullmatch(value) for value in values):
        raise ValueError(f"Invalid {label} name")
    return sorted(set(values))


def _reviewed_skill(
    root: Path, approved: Mapping[str, str], name: str,
) -> dict[str, str]:
    if not _SKILL_NAME.fullmatch(name) or name not in approved:
        raise PermissionError(f"Local skill {name!r} has no approved source")
    digest = approved[name]
    if not _DIGEST.fullmatch(digest):
        raise PermissionError(f"Review does not cover this version of local skill {name!r}")
    skill = root / name / "SKILL.md"
    if skill.parent.is_symlink() or skill.is_symlink() or not skill.is_file():
        raise PermissionError(f"Local skill {name!r} must be a regular, reviewed SKILL.md")
    return {"name": name, **_approved_content(skill, digest)}


def _approved_content(path: Path, digest: str) -> dict[str, str]:
    if not _DIGEST.fullmatch(digest):
        raise PermissionError("Public recipe content must have its approved SHA-256 digest")
    content = read_recipe_content(path)
    if hashlib.sha256(content).hexdigest() != digest:
        raise PermissionError("Recipe content does not match its approved digest or size")
    return {"text": content.decode("utf-8"), "sha256": digest}


def read_recipe_content(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise PermissionError("Recipe content must be a regular file")
    with path.open("rb") as file:
        content = file.read(_CONTENT_LIMIT + 1)
    if not content or len(content) > _CONTENT_LIMIT:
        raise PermissionError("Recipe content must be nonempty and at most 64 KiB")
    return content


def export_recipe(
    card: BotCard,
    *,
    skill_root: Path,
    approved_skills: Mapping[str, str],
    skills: Iterable[str] = (),
    env_names: Iterable[str] = (),
    public_prompt: Path | None = None,
    approved_prompt: str | None = None,
) -> dict[str, Any]:
    """Bundle only explicitly designated public copies of prompts and local skills."""
    if (public_prompt is None) != (approved_prompt is None):
        raise ValueError("A public prompt and its approved SHA-256 digest must be provided together")
    prompt = _approved_content(public_prompt, approved_prompt) if public_prompt and approved_prompt else None
    return {
        "schema": 2,
        "blueprint": {"bot_id": card.bot_id, "name": card.name, "duty": card.duty, "version": card.version,
                      "prompt": prompt, **({"model_tier": card.model_tier} if card.model_tier is not None else {})},
        "manifest": {"tools": _names(card.tools, _NAME, "tool"),
                     "permissions": _names(card.permissions, _NAME, "capability")},
        "skills": [_reviewed_skill(skill_root, approved_skills, name) for name in _names(skills, _SKILL_NAME, "skill")],
        "env.spec": _names(env_names, _ENV_NAME, "environment variable"),
    }


def validate_recipe(recipe: Mapping[str, Any]) -> None:
    if set(recipe) != {"schema", "blueprint", "manifest", "skills", "env.spec"} or recipe["schema"] != 2:
        raise ValueError("Invalid Bot recipe format")
    blueprint, manifest = recipe["blueprint"], recipe["manifest"]
    if not isinstance(blueprint, dict) or set(blueprint) - {"model_tier"} != {"bot_id", "name", "duty", "version", "prompt"}:
        raise ValueError("Invalid Bot blueprint")
    if "model_tier" in blueprint and blueprint["model_tier"] not in MODEL_TIERS:
        raise ValueError("Unsupported bot model tier")
    if blueprint["prompt"] is not None:
        _verify_content(blueprint["prompt"], {"text", "sha256"})
    if not isinstance(manifest, dict) or set(manifest) - {"dependencies"} != {"tools", "permissions"}:
        raise ValueError("Invalid Bot recipe capability manifest")
    dependencies = manifest.get("dependencies", [])
    if not isinstance(dependencies, list) or len(dependencies) > 32:
        raise ValueError("Invalid Bot capability dependencies")
    seen = set()
    for dep in dependencies:
        if (not isinstance(dep, dict) or set(dep) != {"id", "version", "kind", "name"}
                or not all(isinstance(value, str) for value in dep.values())
                or not _DIGEST.fullmatch(dep["id"]) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", dep["version"])
                or dep["kind"] not in {"skill", "mcp"} or not 1 <= len(dep["name"]) <= 160 or dep["id"] in seen):
            raise ValueError("Invalid or duplicate Bot capability dependency")
        seen.add(dep["id"])
    for field, pattern in (
        (recipe["env.spec"], _ENV_NAME), (manifest["tools"], _NAME), (manifest["permissions"], _NAME),
    ):
        if not isinstance(field, list):
            raise ValueError("Bot recipe names must be lists")
        _names(field, pattern, "recipe")
    if not isinstance(recipe["skills"], list) or len(recipe["skills"]) > 20:
        raise ValueError("Bot recipe skills must be a list")
    names = set()
    for pin in recipe["skills"]:
        _verify_content(pin, {"name", "text", "sha256"})
        if not isinstance(pin["name"], str) or not _SKILL_NAME.fullmatch(pin["name"]) or pin["name"] in names:
            raise ValueError("Invalid or duplicate local skill name")
        names.add(pin["name"])
    if (
        any(not isinstance(blueprint[field], str) or len(blueprint[field]) > 500 for field in ("bot_id", "name", "duty"))
        or type(blueprint["version"]) is not int or blueprint["version"] < 1
    ):
        raise ValueError("Invalid Bot blueprint metadata")
    BotCard(blueprint["bot_id"], blueprint["name"], blueprint["duty"], "")


def import_recipe(
    registry: BotRegistry, recipe: Mapping[str, Any], *, bot_id: str | None = None,
    community_install: tuple[str, dict, str] | None = None,
) -> BotCard:
    """Register a quarantined recipe. Imported requests never become effective grants."""
    validate_recipe(recipe)
    blueprint = recipe["blueprint"]
    card = BotCard(bot_id or blueprint["bot_id"], blueprint["name"], blueprint["duty"], "", status="archived")
    serialized = _json(recipe)
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    op_id = f"recipe-import/{card.bot_id}/{digest}"
    with registry._db.write() as conn:
        conn.execute(_SCHEMA)
        registered = registry._register_in_tx(conn, card, operation_id=op_id)
        prior = conn.execute("SELECT digest FROM imported_bot_recipes WHERE bot_id = ?", (card.bot_id,)).fetchone()
        if prior is not None:
            if prior["digest"] != digest:
                raise ValueError(f"Bot {card.bot_id!r} already belongs to another imported recipe")
        else:
            conn.execute(
                "INSERT INTO imported_bot_recipes (bot_id, digest, bundle) VALUES (?, ?, ?)",
                (card.bot_id, digest, serialized),
            )
        if community_install is not None:
            issuer, source, receipt = community_install
            if source["sha256"] != digest:
                raise ValueError("社区版本摘要与导入包不一致。")
            conn.execute(
                "INSERT INTO community_bot_installs VALUES (?, ?, ?, ?) ON CONFLICT(bot_id) DO NOTHING",
                (card.bot_id, issuer, _json(source), receipt),
            )
            rejected = conn.execute("DELETE FROM community_receipt_errors WHERE bot_id=? AND retry_at IS NULL RETURNING bot_id",
                                    (card.bot_id,)).fetchone()
            if rejected:
                conn.execute("UPDATE community_bot_installs SET source=?, pending_receipt=? WHERE bot_id=? AND issuer=?",
                             (_json(source), receipt, card.bot_id, issuer))
    return registered


def _cold_bundle(conn, bot_id: str, expected_digest: str) -> dict[str, Any] | None:
    cold = conn.execute("SELECT digest, payload FROM bot_cold_storage WHERE task_scope = '' AND bot_id = ?", (bot_id,)).fetchone()
    if cold is None or not cold["payload"]:
        return None
    if hashlib.sha256(cold["payload"]).hexdigest() != cold["digest"]:
        raise PermissionError("Cold recipe failed its integrity check")
    record = json.loads(gzip.decompress(cold["payload"]))
    recipe_raw = record.get("recipe")
    if not isinstance(recipe_raw, str) or hashlib.sha256(recipe_raw.encode("utf-8")).hexdigest() != expected_digest:
        raise PermissionError("Cold imported recipe no longer matches its quarantined digest")
    return json.loads(recipe_raw)


def inspect_import(registry: BotRegistry, bot_id: str) -> dict[str, Any]:
    with registry._db.write() as conn:
        conn.execute(_SCHEMA)
        row = conn.execute("SELECT * FROM imported_bot_recipes WHERE bot_id = ?", (bot_id,)).fetchone()
        if row is None:
            raise KeyError(f"Bot {bot_id!r} has no imported recipe")
        bundle = json.loads(row["bundle"]) if row["bundle"] else _cold_bundle(conn, bot_id, row["digest"])
    return {"bot_id": bot_id, "digest": row["digest"], "bundle": bundle,
            "reviewer": row["reviewer"], "approval_reference": row["approval_reference"]}


def approve_import(
    registry: BotRegistry, bot_id: str, *, digest: str, reviewer: str, approval_reference: str,
) -> BotCard:
    """Apply a reviewed bundle's prompt under the imported bot's existing zero authority."""
    with registry._db.write() as conn:
        conn.execute(_SCHEMA)
        row = conn.execute("SELECT * FROM imported_bot_recipes WHERE bot_id = ?", (bot_id,)).fetchone()
        if row is None:
            raise KeyError(f"Bot {bot_id!r} has no imported recipe")
        if row["reviewer"] is not None:
            raise PermissionError("This imported recipe has already been approved")
        if row["digest"] != digest or not reviewer.strip() or not approval_reference.strip():
            raise PermissionError("Recipe approval must bind the exact bundle digest and an operator review reference")
        if not row["bundle"]:
            usage = conn.execute("SELECT cooling FROM bot_usage WHERE task_scope = '' AND bot_id = ?", (bot_id,)).fetchone()
            reg_row = conn.execute("SELECT card FROM bot_registry WHERE task_scope = '' AND bot_id = ?", (bot_id,)).fetchone()
            if usage is not None and reg_row is not None and usage["cooling"] == "cold":
                restore_bot(conn, bot_id, reg_row["card"])
                conn.execute("UPDATE bot_usage SET cooling = 'archived' WHERE task_scope = '' AND bot_id = ?", (bot_id,))
    imported = inspect_import(registry, bot_id)
    if imported["reviewer"] is not None:
        raise PermissionError("This imported recipe has already been approved")
    if imported["digest"] != digest or not reviewer.strip() or not approval_reference.strip():
        raise PermissionError("Recipe approval must bind the exact bundle digest and an operator review reference")
    current = registry.get(bot_id)
    if current.tools or current.permissions:
        raise PermissionError("Automatic recipe approval requires a zero-capability imported bot")
    bundle = imported["bundle"]
    if bundle is None:
        raise PermissionError("Purged recipe content cannot be approved")
    blueprint = bundle["blueprint"]
    prompt = blueprint["prompt"]
    sections = [prompt["text"]] if prompt else []
    sections.extend(f"## Reviewed skill: {skill['name']}\n\n{skill['text']}" for skill in bundle["skills"])
    approved_prompt = "\n\n".join(sections)
    approved_card = replace(current, system_prompt=approved_prompt, model_tier=blueprint.get("model_tier"))
    if current != approved_card:
        proposed = registry.propose_version(approved_card, expected_version=current.version)
        current = registry.promote_version(
            bot_id, proposed.card.version, expected_version=current.version, evidence=f"{reviewer}: {approval_reference} ({digest})",
        )
    with registry._db.write() as conn:
        conn.execute(
            "UPDATE imported_bot_recipes SET reviewer = ?, approval_reference = ? WHERE bot_id = ? AND digest = ?",
            (reviewer, approval_reference, bot_id, digest),
        )
    return current


def _verify_content(asset: Any, fields: set[str]) -> None:
    if not isinstance(asset, dict) or set(asset) != fields or not isinstance(asset["text"], str) or not isinstance(asset["sha256"], str):
        raise ValueError("Invalid bundled recipe content")
    data = asset["text"].encode("utf-8")
    if not data or len(data) > _CONTENT_LIMIT or hashlib.sha256(data).hexdigest() != asset["sha256"]:
        raise PermissionError("Bundled recipe content does not match its digest or size")
