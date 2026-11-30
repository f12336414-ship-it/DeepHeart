"""Select immutable, reviewed documentation skills for zero-write roles."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import sysconfig
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event

import yaml

from ._skill_probe import READ_ONLY_FILESYSTEM, SKILL_ROOT, SMOKE_RECEIPT
from deepheart.bots.recipes import _SKILL_NAME, _reviewed_skill
from deepheart.bots.registry import BotCard, BotRegistry, RegistryConflict
from deepheart.runtime.sandbox import LinuxSandbox, SandboxLimits, ToolBlockedError
from deepheart.runtime.storage.store import _json, _SQLite
from deepheart.scheduling.capability_grants import CapabilityGrants

SKILLS_REPO = "https://api.github.com/repos/anthropics/skills"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS scoped_skill_bindings (
    task_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    record TEXT NOT NULL,
    PRIMARY KEY (task_id, bot_id)
);
"""
_TRUSTED_METADATA = frozenset({"name", "description", "license", "compatibility"})
_ACTIVE_CONTENT = re.compile(
    r"(?im)^\s*```(?:sh|bash|zsh|powershell|shell|python|javascript|js|cmd)\b"
    r"|<(?:script|iframe|img|link|embed|object)\b|!\[|(?:^|[\s/`])\.env\b"
    r"|\b(?:curl|wget|invoke-webrequest)\s+[^\n]*https?://"
    r"|\b(?:load|download|fetch|execute)\s+(?:remote\s+)?https?://"
    r"|ignore\s+(?:all\s+)?(?:previous|system|developer)\s+instructions"
)
_REVIEW_WORKERS = 2
_REVIEW_POOL = ThreadPoolExecutor(max_workers=_REVIEW_WORKERS, thread_name_prefix="deepheart-skill-review")
_REVIEW_SLOTS = BoundedSemaphore(_REVIEW_WORKERS)
_REUSABLE_PREFIX = "doc-skill-"
_SCOPED_ID = re.compile(r"aux-skill-[0-9a-f]{20}")
_SCOPED_REGISTRATION = re.compile(r"/reviewed-skill/([0-9a-f]{64})\Z")
_OPERATOR_SCOPE = ""


@dataclass(frozen=True, slots=True)
class ReadOnlySkill:
    name: str
    description: str
    body: str
    sha256: str
    source: str
    reviewer: str
    approval_ref: str

    @property
    def path(self) -> str:
        return f"{SKILL_ROOT}{self.name}/SKILL.md"

    def input_files(self) -> dict:
        from deepagents.backends.utils import create_file_data

        return {self.path: create_file_data(self.body)}


class SkillCatalog:
    def __init__(
        self, state_dir: Path, manifest: Path | None = None, *,
        timeout: float = 8, smoke: Callable[..., None] | None = None,
    ):
        self._root = state_dir
        self._path = manifest
        self._db = _SQLite(state_dir / "skills.sqlite", _SCHEMA)
        self._timeout = timeout
        self._smoke = smoke or _smoke

    @classmethod
    def from_environment(cls, state_dir: Path) -> SkillCatalog:
        configured = os.getenv("DEEPHEART_SKILL_CATALOG")
        return cls(state_dir, Path(configured) if configured else None)

    def binding(self, task_id: str, bot_id: str) -> ReadOnlySkill | None:
        scope = _OPERATOR_SCOPE if reusable_skill_id(bot_id) else task_id
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT record FROM scoped_skill_bindings WHERE task_id = ? AND bot_id = ?", (scope, bot_id),
            ).fetchone()
        if row is None:
            return None
        skill = ReadOnlySkill(**json.loads(row["record"]))
        if skill.source.startswith(SKILLS_REPO + "/git/blobs/"):
            reference = {"kind": "document", "provider": "Anthropic", "name": skill.name, "revision": skill.approval_ref}
        else:
            reference = {"kind": "local_document", "source": skill.source, "name": skill.name, "revision": skill.sha256}
        CapabilityGrants(self._root).check(task_id.removeprefix("queue:"), reference, bot_id)
        return skill

    def list_bindings(self, *, bot_id: str | None = None, limit: int = 50) -> list[dict]:
        """List persisted skill bindings, optionally filtered by bot ID."""
        capped = max(1, min(int(limit), 100))
        with self._db.connect() as conn:
            if bot_id is not None:
                rows = conn.execute(
                    "SELECT task_id, bot_id, record FROM scoped_skill_bindings WHERE bot_id = ? ORDER BY rowid DESC LIMIT ?",
                    (bot_id, capped),
                )
            else:
                rows = conn.execute(
                    "SELECT task_id, bot_id, record FROM scoped_skill_bindings ORDER BY rowid DESC LIMIT ?",
                    (capped,),
                )
            return [
                {"task_id": row["task_id"], "bot_id": row["bot_id"], **json.loads(row["record"])}
                for row in rows
            ]

    def _pin(self, scope: str, bot_id: str, skill: ReadOnlySkill) -> ReadOnlySkill:
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO scoped_skill_bindings VALUES (?, ?, ?) ON CONFLICT(task_id, bot_id) DO NOTHING",
                (scope, bot_id, _json(asdict(skill))),
            )
            row = conn.execute(
                "SELECT record FROM scoped_skill_bindings WHERE task_id = ? AND bot_id = ?", (scope, bot_id),
            ).fetchone()
        return ReadOnlySkill(**json.loads(row["record"]))

    def reviewed_documents(self) -> list[ReadOnlySkill]:
        if self._path is None:
            return []
        documents = []
        for root, source, name, approval in _entries(self._snapshot()):
            try:
                documents.append(_approve(root, source, name, approval, frozenset()))
            except (OSError, ValueError, yaml.YAMLError):
                continue
        return documents

    def enable_document(self, task_id, bot_id, skill, cancel):
        if not task_id or reusable_skill_id(bot_id) or _SCOPED_ID.fullmatch(bot_id):
            raise ValueError("需为当前任务的普通 Bot 启用技能。")
        if (hashlib.sha256(skill.body.encode()).hexdigest() != skill.sha256
                or documentation_skill_metadata(skill.body) != (skill.name, skill.description)):
            raise ValueError("技能版本或元数据已变化。")
        self._smoke(skill, cancel=cancel, timeout=self._timeout)
        if self._pin(task_id, bot_id, skill) != skill:
            raise PermissionError("任务已绑定其他版本的技能。")

    def release_task_bindings(self, task_id: str) -> None:
        if not task_id:
            raise ValueError("Task skill cleanup requires a nonempty task scope")
        with self._db.write() as conn:
            conn.execute("DELETE FROM scoped_skill_bindings WHERE task_id = ?", (task_id,))

    def accepts(self, card: BotCard) -> bool:
        if not reusable_skill_id(card.bot_id):
            return True
        skill = self.binding(_OPERATOR_SCOPE, card.bot_id)
        if skill is None or replace(card, status="active") != _reusable_card(skill):
            return False
        if self._path is None:
            return True
        try:
            snapshot = self._snapshot()
        except (OSError, PermissionError, ValueError):
            return False
        for root, source, name, approval in _entries(snapshot):
            if approval.get("reuse") is True:
                try:
                    live = _approve(root, source, name, approval, frozenset())
                except (OSError, ValueError, yaml.YAMLError):
                    continue
                if live.sha256 == skill.sha256 and _reusable_card(live).bot_id == card.bot_id:
                    return True
        return False

    def recovery_revision(self) -> str | None:
        if self._path is None:
            return None
        revision, entries = self._recovery_snapshot()
        return revision if entries else None

    def _recovery_snapshot(self) -> tuple[str, list[tuple[Path, str, str, dict]]]:
        entries = [entry for entry in _entries(self._snapshot()) if entry[3].get("reuse") is True]
        document = _json([(str(root), source, name, approval) for root, source, name, approval in entries])
        return hashlib.sha256(document.encode("utf-8")).hexdigest(), entries

    def recover(
        self, revision: str, registry: BotRegistry, *, cancel: Event, check: Callable[[], None],
    ) -> dict:
        if self._path is None:
            return {"published": [], "rejected": 0, "catalog_changed": True}
        current, entries = self._recovery_snapshot()
        if current != revision:
            return {"published": [], "rejected": 0, "catalog_changed": True}
        published: list[str] = []
        rejected = 0
        for root, source, name, approval in entries:
            check()
            try:
                skill = _approve(root, source, name, approval, frozenset())
            except (OSError, ValueError, yaml.YAMLError):
                rejected += 1
                continue
            card = _reusable_card(skill)
            existing = self.binding(_OPERATOR_SCOPE, card.bot_id)
            # After a crash the binding proves the probe already succeeded.
            if existing is None:
                try:
                    self._smoke(skill, cancel=cancel, timeout=self._timeout)
                except PermissionError:
                    rejected += 1
                    continue
                check()
                if self.recovery_revision() != revision:
                    return {"published": published, "rejected": rejected, "catalog_changed": True}
                existing = self._pin(_OPERATOR_SCOPE, card.bot_id, skill)
            if existing is None or existing.sha256 != skill.sha256:
                raise PermissionError("The reusable skill ID already belongs to a different document")
            check()
            registered = registry.register(card, operation_id=f"reviewed-skill/reusable/{skill.sha256}")
            if self.accepts(registered) and card.bot_id not in published:
                published.append(card.bot_id)
        check()
        for existing_card in registry.list_all():
            if (
                reusable_skill_id(existing_card.bot_id)
                and existing_card.status != "archived"
                and existing_card.bot_id not in published
            ):
                registry.set_archived(existing_card.bot_id, True)
        return {"published": published, "rejected": rejected, "catalog_changed": False}

    def match(
        self, keyword: str, registry: BotRegistry, creator: BotCard, task_id: str, operation_id: str,
    ) -> BotCard | None:
        if not task_id:
            raise ValueError("Task skill selection requires a nonempty task scope")
        if self._path is None or not keyword.strip():
            return None
        if not _REVIEW_SLOTS.acquire(blocking=False):
            raise TimeoutError("Documentation skill review capacity is occupied")
        cancel = Event()
        try:
            future = _REVIEW_POOL.submit(self._select, keyword, creator.permissions, cancel)
        except BaseException:
            _REVIEW_SLOTS.release()
            raise
        future.add_done_callback(lambda _: _REVIEW_SLOTS.release())
        try:
            approved = future.result(timeout=self._timeout)
        except TimeoutError:
            cancel.set()
            future.cancel()
            raise
        if approved is None:
            return None
        bot_id = f"aux-skill-{approved.sha256[:20]}"
        card = BotCard(
            bot_id, approved.name, approved.description,
            "Use the verified documentation skill for this task. Work with supplied read-only evidence.",
            lifecycle="ephemeral",
        )
        def registered() -> BotCard | None:
            try:
                existing = registry.get(bot_id, task_id=task_id)
            except KeyError:
                return None
            if (existing.status != "active" or not _is_readonly_ephemeral(existing)
                    or _scoped_skill_digest(registry, task_id, bot_id) != approved.sha256):
                raise RegistryConflict("The existing role has a different approved identity")
            return existing

        existing = registered()
        # A crash can leave a staged document, but a new card only becomes visible after the pin commits.
        if self._pin(task_id, bot_id, approved) != approved:
            raise PermissionError("The existing skill role has a different approved identity")
        if existing is not None:
            return existing
        try:
            return registry.register(
                card, creator_id=creator.bot_id, task_id=task_id,
                operation_id=f"{operation_id}/reviewed-skill/{approved.sha256}",
            )
        except RegistryConflict:
            existing = registered()
            if existing is not None:
                return existing
            raise

    def _snapshot(self) -> dict:
        if os.name == "posix":
            dir_fd = os.open(self._path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW)
            try:
                fd = os.open(
                    self._path.name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd,
                )
                try:
                    meta = os.fstat(fd)
                    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or (meta.st_mode & 0o022):
                        raise PermissionError("Skill catalog must be owned and writable only by the controller")
                    chunks: list[bytes] = []
                    total = 0
                    limit = 128 * 1024
                    while total <= limit:
                        chunk = os.read(fd, limit + 1 - total)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    data = b"".join(chunks)
                finally:
                    os.close(fd)
            finally:
                os.close(dir_fd)
        else:
            parent_meta = os.lstat(self._path.parent)
            meta = os.lstat(self._path)
            if (
                stat.S_ISLNK(parent_meta.st_mode)
                or self._path.parent.is_junction()
                or stat.S_ISLNK(meta.st_mode)
                or self._path.is_junction()
                or not stat.S_ISREG(meta.st_mode)
            ):
                raise PermissionError("Skill catalog must be a non-symlink regular file")
            with self._path.open("rb") as catalog:
                data = catalog.read(128 * 1024 + 1)
        if len(data) > 128 * 1024:
            raise ValueError("Skill catalog exceeds 128 KiB")
        config = json.loads(data)
        if (not isinstance(config, dict) or set(config) - {"local", "sources"}
                or any(not isinstance(locations, list) for locations in config.values())):
            raise ValueError("Skill catalog needs local and trusted source lists")
        return config

    def _select(self, keyword: str, granted: frozenset[str], cancel: Event) -> ReadOnlySkill | None:
        config = self._snapshot()
        words = keyword.casefold().split()
        rejected = None
        for root, source, name, approval in _entries(config):
            if cancel.is_set():
                raise TimeoutError("Documentation skill review timed out")
            if not any(word in f"{name} {approval.get('description', '')}".casefold() for word in words):
                continue
            try:
                selected = _approve(root, source, name, approval, granted)
                self._smoke(selected, cancel=cancel, timeout=self._timeout)
                return selected
            except ToolBlockedError as exc:
                raise PermissionError(f"Documentation skill isolation is unavailable: {exc}") from exc
            except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
                rejected = exc
        if rejected is not None:
            raise PermissionError(f"No compatible catalog skill passed review: {rejected}") from rejected
        return None


def reusable_skill_id(bot_id: str) -> bool:
    return bot_id.startswith(_REUSABLE_PREFIX)


def _is_readonly_ephemeral(card: BotCard) -> bool:
    return card.lifecycle == "ephemeral" and not card.tools and not card.permissions


def _scoped_skill_digest(registry: BotRegistry, task_id: str, bot_id: str) -> str | None:
    if not _SCOPED_ID.fullmatch(bot_id):
        return None
    operation = registry.scoped_registration_operation(task_id, bot_id)
    match = _SCOPED_REGISTRATION.search(operation) if operation is not None else None
    return match[1] if match and bot_id == f"aux-skill-{match[1][:20]}" else None


def approved_skill_for(
    catalog: SkillCatalog | None, registry: BotRegistry, task_id: str, card: BotCard,
) -> ReadOnlySkill | None:
    if reusable_skill_id(card.bot_id):
        if catalog is None or not catalog.accepts(card):
            raise PermissionError("The reusable documentation role has no matching operator-approved version")
        return catalog.binding(task_id, card.bot_id)
    digest = _scoped_skill_digest(registry, task_id, card.bot_id)
    if digest is None:
        return catalog.binding(task_id, card.bot_id) if catalog and task_id and card.lifecycle == "persistent" else None
    skill = catalog.binding(task_id, card.bot_id) if catalog is not None else None
    if skill is None or skill.sha256 != digest or not _is_readonly_ephemeral(card):
        raise PermissionError("The task-scoped documentation role has no matching reviewed binding")
    return skill


def _reusable_card(skill: ReadOnlySkill) -> BotCard:
    return BotCard(
        f"{_REUSABLE_PREFIX}{skill.sha256[:40]}", skill.name, skill.description,
        "Use the verified documentation skill and the read-only evidence supplied for this task.",
    )


def _entries(config: dict) -> Iterator[tuple[Path, str, str, dict]]:
    for location in (*config.get("local", []), *config.get("sources", [])):
        if (not isinstance(location, dict) or set(location) != {"root", "source", "approvals"}
                or not isinstance(location["root"], str)):
            raise ValueError("Each skill catalog location needs a root, source and approvals")
        root = Path(location["root"])
        if not root.is_absolute() or not isinstance(location["approvals"], dict):
            raise ValueError("Approved skill sources must point to an explicit absolute local root")
        for name, approval in location["approvals"].items():
            if isinstance(approval, dict):
                yield root, location["source"], name, approval


def _approve(
    root: Path, source: str, name: str, approval: Mapping, granted: frozenset[str],
) -> ReadOnlySkill:
    if (set(approval) - {"reuse"} != {"sha256", "description", "permissions", "reviewer", "approval_ref"}
            or type(approval.get("reuse", False)) is not bool):
        raise PermissionError("The skill lacks a versioned operator approval")
    if any(not isinstance(value, str) or not value.strip() for value in (
        source, approval["description"], approval["reviewer"], approval["approval_ref"],
    )):
        raise PermissionError("The skill lacks an explicit trusted source and approval")
    permissions = approval["permissions"]
    if not isinstance(permissions, list) or any(not isinstance(permission, str) for permission in permissions):
        raise PermissionError("The skill permission manifest is invalid")
    if not set(permissions) <= granted or permissions:
        raise PermissionError("Documentation skills cannot acquire additional execution permissions")
    if not isinstance(approval["sha256"], str):
        raise PermissionError("The skill approval must identify a SHA-256 digest")
    reviewed = _reviewed_skill(root, {name: approval["sha256"]}, name)
    if any(path.name != "SKILL.md" for path in (root / name).iterdir()):
        raise PermissionError("Documentation skills may contain one reviewed SKILL.md")
    text = reviewed["text"]
    if documentation_skill_metadata(text) != (name, approval["description"]):
        raise PermissionError("Documentation skill metadata does not match the operator approval")
    return ReadOnlySkill(name, approval["description"], text, reviewed["sha256"], source,
                         approval["reviewer"], approval["approval_ref"])


def documentation_skill_metadata(text: str) -> tuple[str, str]:
    """Validate a single documentation-only skill and read its discovery metadata."""
    front = text.splitlines()
    if not front or front[0] != "---":
        raise ValueError("Documentation skill needs YAML front matter")
    try:
        end = front.index("---", 1)
    except ValueError as exc:
        raise ValueError("Documentation skill needs closed YAML front matter") from exc
    try:
        metadata = yaml.safe_load("\n".join(front[1:end]))
    except yaml.YAMLError as exc:
        raise ValueError("Documentation skill has invalid YAML front matter") from exc
    if (
        not isinstance(metadata, dict) or not set(metadata) <= _TRUSTED_METADATA
        or _ACTIVE_CONTENT.search(text) or not "\n".join(front[end + 1:]).strip()
    ):
        raise PermissionError("Documentation skill failed the static content check")
    name = metadata.get("name")
    description = metadata.get("description")
    if not isinstance(name, str) or not _SKILL_NAME.fullmatch(name):
        raise ValueError("Skill name must contain 1–64 lowercase letters, digits or hyphens and start with a letter or digit")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("Documentation skill needs a description")
    return name, description


def _smoke(skill: ReadOnlySkill, *, cancel: Event, timeout: float) -> None:
    sandbox = LinuxSandbox(
        bwrap=Path(os.getenv("DEEPHEART_BWRAP_BIN", "/usr/bin/bwrap")),
        limits=SandboxLimits(memory_bytes=256 * 1024**2, tasks=32, output_bytes=16 * 1024),
    )
    sandbox.cancel_event = cancel
    paths = sysconfig.get_paths()
    packages = tuple(dict.fromkeys(
        Path(paths[key]).resolve() for key in ("purelib", "platlib") if Path(paths[key]).is_dir()
    ))
    command = [
        "/usr/bin/python3", "-I", "-S", "-B", "-c",
        Path(__file__).with_name("_skill_probe.py").read_text(encoding="utf-8"),
        f"{sys.version_info.major}.{sys.version_info.minor}", skill.name, skill.sha256,
        *(f"/opt/deepheart/deps/{index}" for index in range(len(packages))),
    ]
    with TemporaryDirectory(prefix="deepheart-skill-") as directory:
        workspace = Path(directory) / "workspace"
        workspace.mkdir()
        inputs = Path(directory) / "inputs"
        inputs.mkdir()
        (inputs / "SKILL.md").write_bytes(skill.body.encode("utf-8"))
        result = sandbox.run(command, workspace, inputs=inputs, python_packages=packages, timeout=timeout)
    if result.returncode == 78:
        raise ToolBlockedError("DeepHeart and /usr/bin/python3 must use the same major and minor Python version")
    if result.returncode or result.output.splitlines()[-1:] != [SMOKE_RECEIPT]:
        raise PermissionError("Documentation skill failed its isolated read-only smoke check")
