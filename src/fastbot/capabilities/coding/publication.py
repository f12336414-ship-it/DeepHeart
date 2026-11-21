"""Publish an approved Git tree with a guarded ref update and a durable receipt."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit

from fastbot.runtime.storage.store import EffectNotStarted, EffectStore
from .workspace import Workspace, WorkspaceError, _git

_READ_TIMEOUT = 30
_PUSH_TIMEOUT = 120
_RECONCILE_DEPTH = 256
_DEFAULT_LOCAL_CONFIG = frozenset({
    "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
    "core.symlinks", "core.ignorecase", "core.precomposeunicode", "extensions.objectformat",
    "remote.origin.url", "remote.origin.fetch",
})


def canonical_https_remote_key(url: str) -> tuple[str, str, int, str]:
    """Return a canonical HTTPS remote identity tuple (scheme, host, port, path)."""
    if not isinstance(url, str) or not url or any(ord(char) <= 32 or char in {"\\", "%"} for char in url):
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    try:
        parts = urlsplit(url)
        port = 443 if parts.port is None else parts.port
    except ValueError as exc:
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters") from exc
    if (
        parts.scheme.lower() != "https" or not parts.hostname
        or parts.username is not None or parts.password is not None
        or not 1 <= port <= 65535 or parts.query or parts.fragment
    ):
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    try:
        host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters") from exc
    if not host or host.startswith(".") or ".." in host:
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    raw_path = parts.path.rstrip("/")
    if not raw_path.startswith("/"):
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    segments = raw_path[1:].split("/")
    if not segments or any(segment in {"", ".", ".."} for segment in segments):
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    if segments[-1].lower().endswith(".git"):
        trimmed = segments[-1][:-4]
        if not trimmed:
            raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
        segments[-1] = trimmed
    canonical_path = "/" + "/".join(segments)
    return "https", host, port, canonical_path


def validate_branch_name(branch: str) -> str:
    """Validate a bare Git branch name (without refs/heads/ prefix)."""
    if (
        not isinstance(branch, str) or not branch or branch != branch.strip()
        or any(ord(char) <= 32 for char in branch) or branch.startswith("refs/")
    ):
        raise WorkspaceError("Use an explicit Git branch name without whitespace or refs/ prefix")
    _git("check-ref-format", f"refs/heads/{branch}")
    return branch


def _https_identity(url: str) -> tuple[str, str, int, str]:
    return canonical_https_remote_key(url)


@dataclass(frozen=True, slots=True)
class _Target:
    url: str
    ref: str
    local: bool

    @classmethod
    def parse(cls, remote: str, branch: str) -> _Target:
        validate_branch_name(branch)
        ref = f"refs/heads/{branch}"
        if remote[:8].lower() == "https://":
            _scheme, host, port, _canonical_path = _https_identity(remote)
            parts = urlsplit(remote)
            raw_path = parts.path.rstrip("/")
            netloc = f"[{host}]" if ":" in host else host
            if port != 443:
                netloc = f"{netloc}:{port}"
            normalized = urlunsplit(("https", netloc, raw_path, "", ""))
            return cls(normalized, ref, False)
        path = Path(remote)
        if not path.is_absolute():
            raise WorkspaceError("Publication requires an absolute local bare repository path or an HTTPS URL")
        path = path.resolve(strict=True)
        bare = _git("-C", str(path), "rev-parse", "--is-bare-repository").strip()
        git_dir = _git("-C", str(path), "rev-parse", "--absolute-git-dir").strip()
        if bare != b"true" or Path(os.fsdecode(git_dir)).resolve() != path:
            raise WorkspaceError("The local publication destination must be a bare Git repository")
        return cls(str(path), ref, True)

    def config(self) -> dict[str, str]:
        if self.local:
            return {"protocol.file.allow": "always"}
        config = {"http.followRedirects": "false", "credential.helper": ""}
        authorization = os.getenv("FASTBOT_GIT_AUTHORIZATION")
        authorized_remote = os.getenv("FASTBOT_GIT_AUTH_REMOTE")
        if authorization and authorized_remote and _https_identity(authorized_remote) == _https_identity(self.url):
            if any(ord(char) < 32 or ord(char) > 126 for char in authorization):
                raise WorkspaceError("Invalid dedicated Git authorization header")
            config[f"http.{self.url}.extraHeader"] = f"Authorization: {authorization}"
        return config

    def validate_local_receiver(self) -> None:
        if not self.local:
            return
        path = Path(self.url)
        config_file = path / "config"
        hooks = path / "hooks"
        if config_file.is_symlink() or hooks.is_symlink():
            raise WorkspaceError("The local bare repository has an unsupported config or hooks path")
        if os.name == "posix":
            uid = os.getuid()
            for candidate in (path, config_file, hooks):
                try:
                    metadata = os.lstat(candidate)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != uid or metadata.st_mode & 0o022:
                    raise WorkspaceError("The local bare repository must be owned and writable only by the controller")
        if hooks.exists() and (not hooks.is_dir() or any(not entry.name.endswith(".sample") for entry in hooks.iterdir())):
            raise WorkspaceError("Local publication targets with active hook files are unsupported")
        entries = _git("-C", self.url, "config", "--local", "--no-includes", "--null", "--name-only", "--list")
        names = {item.decode("utf-8").lower() for item in entries.split(b"\0") if item}
        if not names <= _DEFAULT_LOCAL_CONFIG:
            raise WorkspaceError("Local publication targets with custom Git configuration are unsupported")


def publication_destination(remote: str, branch: str, *, validate_receiver: bool = True) -> dict[str, str]:
    target = _Target.parse(remote, branch)
    if validate_receiver:
        target.validate_local_receiver()
    return {"remote": target.url, "branch": branch}


def _prepare_commit(workspace: Workspace, tree: str, task_id: str) -> str:
    if tree == _git(workspace.objects, "rev-parse", f"{workspace.base}^{{tree}}").decode().strip():
        return workspace.base
    ref = f"refs/fastbot/delivery/{tree}"
    prior = _git(workspace.objects, "for-each-ref", "--format=%(objectname)", ref).decode().strip()
    if prior:
        return prior
    commit = _git(
        workspace.objects, "-c", "user.name=FastBot", "-c", "user.email=fastbot@localhost",
        "commit-tree", tree, "-p", workspace.base, "-m", f"FastBot task {task_id}",
    ).decode().strip()
    _git(workspace.objects, "update-ref", ref, commit)
    return commit


def publish_tree(
    workspace: Workspace, tree: str, task_id: str, remote: str, branch: str, effects: EffectStore,
    *, authorize: Callable[[], None] | None = None,
) -> dict[str, str]:
    target = _Target.parse(remote, branch)
    config = target.config()
    commit = effects.execute(
        json.dumps([task_id, "prepare_publication", tree]),
        {"base": workspace.base, "tree": tree},
        lambda _: _prepare_commit(workspace, tree, task_id),
        reconcile=lambda _: _prepare_commit(workspace, tree, task_id),
    )
    receipt = {
        "task_id": task_id, "status": "published", "remote": target.url,
        "ref": target.ref, "commit": commit, "base_commit": workspace.base,
    }

    def remote_tip() -> str | None:
        target.validate_local_receiver()
        output = _git(
            workspace.objects, "ls-remote", "--refs", "--", target.url, target.ref,
            config=config, timeout=_READ_TIMEOUT,
        )
        if not output:
            return None
        revisions = [line.split(b"\t") for line in output.splitlines()]
        matches = [oid.decode("ascii") for oid, ref in revisions if ref == target.ref.encode("utf-8")]
        return matches[0] if len(matches) == 1 else None

    def reconcile(_operation_id: str):
        observed = remote_tip()
        if observed == commit:
            return receipt
        if not observed or observed == workspace.base:
            return None
        if target.local:
            return receipt if _contains(f"--git-dir={target.url}", commit, observed) else None
        with TemporaryDirectory(prefix="reconcile-", dir=workspace.root) as temp:
            object_format = _git(workspace.objects, "rev-parse", "--show-object-format").decode().strip()
            _git("init", "--bare", "--template=", f"--object-format={object_format}", temp)
            repository = f"--git-dir={temp}"
            try:
                _git(
                    repository, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                    "--filter=blob:none", f"--depth={_RECONCILE_DEPTH}", "--", target.url, observed,
                    config=config, timeout=_READ_TIMEOUT,
                )
            except WorkspaceError:
                _git(
                    repository, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                    "--", target.url, f"+{target.ref}:refs/remotes/origin/tip",
                    config=config, timeout=_READ_TIMEOUT,
                )
                observed = _git(repository, "rev-parse", "refs/remotes/origin/tip").decode().strip()
                if observed == commit:
                    return receipt
            return receipt if _contains(repository, commit, observed) else None

    def push(_operation_id: str):
        if authorize is not None:
            authorize()
        try:
            observed = remote_tip()
        except WorkspaceError as exc:
            raise EffectNotStarted(f"Could not inspect publication target: {exc}") from exc
        if observed == commit:
            return receipt
        if observed != workspace.base:
            raise EffectNotStarted(
                f"Publication target changed: expected {workspace.base}, found {observed or 'no branch'}"
            )
        try:
            target.validate_local_receiver()
        except WorkspaceError as exc:
            raise EffectNotStarted(str(exc)) from exc
        if authorize is not None:
            authorize()
        try:
            _git(
                workspace.objects, "push", f"--force-with-lease={target.ref}:{workspace.base}",
                "--", target.url, f"{commit}:{target.ref}", config=config, timeout=_PUSH_TIMEOUT,
            )
        except WorkspaceError as exc:
            message = str(exc).lower()
            markers = (
                "authentication failed", "permission denied", "could not read username",
                "the requested url returned error: 401", "the requested url returned error: 403",
                "[remote rejected]", "[rejected]", "stale info",
            )
            if any(marker in message for marker in markers):
                try:
                    current_tip = remote_tip()
                except WorkspaceError:
                    current_tip = None
                if current_tip != commit:
                    raise EffectNotStarted(f"Publication was rejected by the remote: {exc}") from exc
            raise
        return receipt

    request = {key: receipt[key] for key in ("remote", "ref", "commit", "base_commit")}
    return effects.execute(
        json.dumps([task_id, "publish", tree, target.url, target.ref]), request, push, reconcile=reconcile,
    )


def _contains(repository: str, ancestor: str, tip: str) -> bool:
    try:
        _git(repository, "merge-base", "--is-ancestor", ancestor, tip, timeout=_READ_TIMEOUT)
    except WorkspaceError:
        return False
    return True
