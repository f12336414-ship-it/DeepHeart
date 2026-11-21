from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Mapping
from urllib.parse import urlsplit

from .store import EffectNotStarted, _json


Decision = Literal["allow", "require_approval", "deny"]
_DECISIONS = {"allow", "require_approval", "deny"}
_DEFAULT = {"git_publication": {"default": "allow", "rules": []}}


class RiskDenied(EffectNotStarted):
    """The controller has no authority to start this action."""


def _target_key(remote: str) -> tuple:
    if remote.startswith("https://"):
        parts = urlsplit(remote)
        if (not parts.hostname or parts.username or parts.password or not parts.path.strip("/")
                or parts.query or parts.fragment or any(char.isspace() for char in remote)):
            raise ValueError("Policy destinations must be explicit HTTPS repositories without credentials or queries")
        return ("https", parts.hostname, parts.port or 443, parts.path.rstrip("/"))
    path = Path(remote)
    if not path.is_absolute():
        raise ValueError("A local policy destination must be an absolute repository path")
    return ("local", os.path.normcase(str(path.resolve())))


@dataclass(frozen=True, slots=True)
class RiskPolicy:
    digest: str
    default: Decision
    rules: dict[tuple[tuple, str | None], Decision]

    @classmethod
    def load(cls) -> RiskPolicy:
        filename = os.environ.get("FASTBOT_RISK_POLICY")
        document = _DEFAULT
        try:
            if filename:
                path = Path(filename)
                if not path.is_absolute() or path.is_symlink():
                    raise ValueError("Risk policy must be a regular file at an absolute controller path")
                with path.open("rb") as file:
                    details = os.fstat(file.fileno())
                    if (not stat.S_ISREG(details.st_mode) or (os.name == "posix"
                            and (details.st_uid != os.getuid() or details.st_mode & 0o022))):
                        raise ValueError("Risk policy must be writable only by the controller")
                    raw = file.read(65_537)
                if len(raw) > 65_536:
                    raise ValueError("Risk policy exceeds 64 KiB")
                document = json.loads(raw)
            if not isinstance(document, dict) or set(document) != {"git_publication"}:
                raise ValueError("Policy options exist only for the supported git_publication action")
            git = document["git_publication"]
            if (not isinstance(git, dict) or set(git) != {"default", "rules"}
                    or git["default"] not in _DECISIONS or not isinstance(git["rules"], list)):
                raise ValueError("Git publication policy needs a default decision and rules")
            rules = {}
            for rule in git["rules"]:
                if (not isinstance(rule, dict) or set(rule) != {"remote", "branch", "decision"}
                        or not isinstance(rule["remote"], str) or not rule["remote"] or rule["decision"] not in _DECISIONS
                        or (rule["branch"] is not None and (not isinstance(rule["branch"], str) or not rule["branch"].strip()))):
                    raise ValueError("A Git publication rule needs an exact remote, branch or null, and decision")
                key = (_target_key(rule["remote"]), rule["branch"])
                if key in rules:
                    raise ValueError("Duplicate Git publication policy scope")
                rules[key] = rule["decision"]
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise RiskDenied(f"Invalid controller risk policy: {exc}") from exc
        digest = hashlib.sha256(_json(document).encode("utf-8")).hexdigest()
        return cls(digest, git["default"], rules)

    def decide(self, action: str, remote: str, branch: str) -> Decision:
        if action != "git_publication":
            raise RiskDenied("No authorized execution adapter supports this action")
        target = _target_key(remote)
        return self.rules.get((target, branch), self.rules.get((target, None), self.default))


@dataclass(frozen=True, slots=True)
class PublicationApproval:
    action: dict
    decision: Decision

    @property
    def digest(self) -> str:
        return hashlib.sha256(_json(self.action).encode("utf-8")).hexdigest()

    def pause_detail(self) -> dict:
        return {"kind": "approval_required", "action": self.action, "action_sha256": self.digest}


class ApprovalNeeded(EffectNotStarted):
    def __init__(self, approval: PublicationApproval) -> None:
        self.approval = approval
        super().__init__("This Git publication needs approval for the current policy, destination and reviewed tree")


def publication_approval(
    action_task: str, source_thread: str, record: Mapping, *, force: bool = False,
) -> PublicationApproval:
    policy = RiskPolicy.load()
    remote, branch = record["remote"], record["branch"]
    decision = policy.decide("git_publication", remote, branch)
    if decision == "deny":
        raise RiskDenied("Controller risk policy denies publication to this destination and branch")
    if force:
        decision = "require_approval"
    identity = _target_key(remote)
    if identity[0] == "local":
        try:
            directory = Path(remote).stat()
        except OSError as exc:
            raise RiskDenied("The configured local publication destination cannot be verified") from exc
        identity += (directory.st_dev, directory.st_ino)
    return PublicationApproval({
        "kind": "git_publication", "task_id": action_task, "source_thread": source_thread,
        "remote": remote, "branch": branch, "tree": record["tree"], "base_commit": record["base_commit"],
        "steer_version": record["steer_version"], "policy_sha256": policy.digest,
        "destination_sha256": hashlib.sha256(_json(identity).encode("utf-8")).hexdigest(),
    }, decision)
