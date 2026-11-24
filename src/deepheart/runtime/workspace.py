"""Git objects stay in the controller. Tools receive only checked-out files."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile, mkdtemp
from typing import Iterator


class WorkspaceError(RuntimeError):
    pass


class WorkspaceLimitError(WorkspaceError):
    pass


_MAX_CANDIDATE_BYTES = 256 * 1024**2
_MAX_FILE_BYTES = 64 * 1024**2
_MAX_CANDIDATE_PATHS = 50_000
_MAX_PATCH_BYTES = 8 * 1024**2
_GIT_RUNTIME_ENV = frozenset({
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
    "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
})


def repository_root(source: Path) -> Path:
    source = source.resolve(strict=True)
    return Path(
        os.fsdecode(_git("-C", str(source), "rev-parse", "--show-toplevel")).rstrip("\r\n")
    ).resolve()


def repository_head(repo_root: Path) -> str:
    try:
        return _git("-C", str(repo_root), "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    except WorkspaceError as exc:
        raise WorkspaceError("The source repository must have an initial commit") from exc


def _git(
    *args: str,
    index: Path | None = None,
    max_output_bytes: int | None = None,
    config: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> bytes:
    env = {name: value for name, value in os.environ.items() if name.upper() in _GIT_RUNTIME_ENV}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
    )
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if config:
        env["GIT_CONFIG_COUNT"] = str(len(config))
        for i, (key, value) in enumerate(config.items()):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
    try:
        if max_output_bytes is not None:
            return _read_git_output(args, env, max_output_bytes, config)
        result = subprocess.run(
            ["git", *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceError("Git command timed out") from exc
    except OSError as exc:
        raise WorkspaceError(f"Cannot run Git: {exc}") from exc
    if result.returncode != 0:
        message = _redact_git_message(result.stderr.decode("utf-8", errors="replace").strip(), config)
        raise WorkspaceError(message or "Git failed")
    return result.stdout


def _redact_git_message(message: str, config: Mapping[str, str] | None) -> str:
    for key, value in (config or {}).items():
        if key.lower().endswith(".extraheader") and value:
            candidates = [value]
            _, _, bare = value.partition(":")
            bare = bare.strip()
            if bare:
                candidates.append(bare)
                parts = bare.split(None, 1)
                if len(parts) == 2 and parts[1].strip():
                    candidates.append(parts[1].strip())
            for candidate in candidates:
                message = re.sub(re.escape(candidate), "[private header]", message, flags=re.IGNORECASE)
    return message


def _read_git_output(
    args: tuple[str, ...], env: dict[str, str], limit: int, config: Mapping[str, str] | None = None,
) -> bytes:
    with TemporaryFile() as errors, subprocess.Popen(
        ["git", *args], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors
    ) as process:
        assert process.stdout is not None
        data = process.stdout.read(limit + 1)
        if len(data) > limit:
            process.kill()
            raise WorkspaceLimitError(f"Candidate patch exceeds {limit} bytes")
        if process.wait() != 0:
            errors.seek(0)
            message = _redact_git_message(errors.read(8192).decode("utf-8", errors="replace").strip(), config)
            raise WorkspaceError(message or "Git failed")
        return data


@dataclass(frozen=True)
class Workspace:
    root: Path
    base: str

    @property
    def coder(self) -> Path:
        return self.root / "coder"

    @property
    def objects(self) -> str:
        return f"--git-dir={self.root / 'repo.git'}"

    @classmethod
    def create(cls, workspaces: Path, source: Path, *, base: str | None = None) -> Workspace:
        repo_root = repository_root(source)
        if workspaces.resolve().is_relative_to(repo_root.resolve()):
            raise WorkspaceError("The DeepHeart state directory must be outside the source repository")
        base = base or repository_head(repo_root)
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base):
            raise WorkspaceError("The source revision must be a full Git commit ID")
        object_format = _git("-C", str(repo_root), "rev-parse", "--show-object-format").decode().strip()
        workspaces.mkdir(parents=True, mode=0o700, exist_ok=True)
        root = Path(mkdtemp(prefix="relay-", dir=workspaces)).resolve()
        workspace = cls(root, base)
        _git("init", "--bare", "--template=", f"--object-format={object_format}", str(root / "repo.git"))
        _git(
            workspace.objects, "-c", "protocol.file.allow=always", "fetch",
            "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--depth=1",
            "--", str(repo_root), base,
        )
        _git(workspace.objects, "worktree", "add", "--detach", str(workspace.coder), base)
        return workspace

    def capture(self) -> str:
        """Capture the coder's current files with a controller-owned index."""
        self._check_candidate()
        with TemporaryDirectory(prefix="capture-", dir=self.root) as temp:
            index = Path(temp) / "index"
            _git(self.objects, "read-tree", self.base, index=index)
            _git(self.objects, f"--work-tree={self.coder}", "add", "--all", "--", ".", index=index)
            tree = _git(self.objects, "write-tree", index=index).decode().strip()
        _git(self.objects, "update-ref", f"refs/fastbot/candidates/{tree}", tree)
        return tree

    def _check_candidate(self) -> None:
        count = 0
        total = 0
        pending = [str(self.coder)]
        while pending:
            folder = pending.pop()
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.lower() == ".git":
                        if entry.name == ".git" and folder == str(self.coder) and entry.is_file(follow_symlinks=False):
                            continue
                        raise WorkspaceError("Nested Git metadata cannot be captured in a candidate")
                    count += 1
                    if count > _MAX_CANDIDATE_PATHS:
                        raise WorkspaceLimitError(f"Candidate contains more than {_MAX_CANDIDATE_PATHS} paths")
                    metadata = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(metadata.st_mode):
                        pending.append(entry.path)
                        continue
                    if not (stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode)):
                        raise WorkspaceError("Candidate contains an unsupported file type")
                    if metadata.st_size > _MAX_FILE_BYTES:
                        raise WorkspaceLimitError(f"A candidate file exceeds {_MAX_FILE_BYTES} bytes")
                    total += metadata.st_size
                    if total > _MAX_CANDIDATE_BYTES:
                        raise WorkspaceLimitError(f"Candidate files exceed {_MAX_CANDIDATE_BYTES} bytes in total")

    def patch(self, tree: str) -> bytes:
        return _git(
            self.objects, "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv",
            self.base, tree, "--", max_output_bytes=_MAX_PATCH_BYTES,
        )

    @contextmanager
    def checkout(self, tree: str) -> Iterator[Path]:
        """A fresh view of the candidate for each test or review."""
        with TemporaryDirectory(prefix="candidate-", dir=self.root) as temp:
            root = Path(temp)
            path = root / "workspace"
            path.mkdir()
            index = root / "index"
            _git(self.objects, "read-tree", tree, index=index)
            _git(
                self.objects, f"--work-tree={path}", "checkout-index",
                "--all", f"--prefix={path.as_posix()}/", index=index,
            )
            yield path
