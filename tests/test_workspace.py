import subprocess
from pathlib import Path

import pytest

from fastbot.capabilities.coding.workspace import Workspace, WorkspaceError, _git


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, text=True, capture_output=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "source repository"
    repo.mkdir()
    git(repo, "init", "--template=")
    (repo / "initial.txt").write_text("original\n", encoding="utf-8")
    git(repo, "add", "--all")
    git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "initial")
    return repo


def test_capture_retains_new_files_and_uses_committed_base(repo, tmp_path):
    (repo / "initial.txt").write_text("local changes\n", encoding="utf-8")
    workspace = Workspace.create(tmp_path / "workspaces", repo)
    assert (workspace.coder / "initial.txt").read_text(encoding="utf-8") == "original\n"
    (workspace.coder / "initial.txt").unlink()
    (workspace.coder / "added.txt").write_text("candidate\n", encoding="utf-8")
    tree = workspace.capture()
    patch = workspace.patch(tree)
    assert b"+candidate" in patch
    assert b"deleted file mode" in patch
    assert (repo / "initial.txt").read_text(encoding="utf-8") == "local changes\n"
    assert not (repo / "added.txt").exists()

    (workspace.coder / "added.txt").write_text("later coder edits\n", encoding="utf-8")
    with workspace.checkout(tree) as test_checkout:
        assert (test_checkout / "added.txt").read_text(encoding="utf-8") == "candidate\n"
        (test_checkout / "added.txt").write_text("test side effect\n", encoding="utf-8")
    with workspace.checkout(tree) as review_checkout:
        assert (review_checkout / "added.txt").read_text(encoding="utf-8") == "candidate\n"
        assert not (review_checkout / ".git").exists()


def test_source_checkout_hooks_and_filters_do_not_run(repo, tmp_path):
    attributes = repo / ".gitattributes"
    attributes.write_text("initial.txt filter=fixture\n", encoding="utf-8")
    git(repo, "add", ".gitattributes")
    git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "attributes")
    git(repo, "config", "filter.fixture.smudge", "false")
    git(repo, "config", "filter.fixture.required", "true")

    workspace = Workspace.create(tmp_path / "workspaces", repo)
    assert (workspace.coder / "initial.txt").read_text(encoding="utf-8") == "original\n"
    assert workspace.patch(workspace.capture()) == b""


def test_workspace_inside_source_is_rejected(repo):
    with pytest.raises(WorkspaceError, match="outside"):
        Workspace.create(repo / ".fastbot" / "workspaces", repo)
    assert not (repo / ".fastbot").exists()


def test_capture_refuses_nested_git_metadata(repo, tmp_path):
    workspace = Workspace.create(tmp_path / "workspaces", repo)
    nested = workspace.coder / "embedded"
    nested.mkdir()
    (nested / ".git").write_text(f"gitdir: {repo / '.git'}\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="Nested Git metadata"):
        workspace.capture()


def test_git_subprocess_does_not_receive_controller_secrets(monkeypatch):
    monkeypatch.setenv("FASTBOT_MODEL_API_KEY", "synthetic-model-canary")
    monkeypatch.setenv("FASTBOT_GIT_AUTHORIZATION", "synthetic-git-canary")
    subprocess_env = _git("-c", "alias.fastbot-test-env=!env", "fastbot-test-env")
    assert b"FASTBOT_MODEL_API_KEY" not in subprocess_env
    assert b"FASTBOT_GIT_AUTHORIZATION" not in subprocess_env
    assert b"synthetic-model-canary" not in subprocess_env
    assert b"synthetic-git-canary" not in subprocess_env


def test_capture_rejects_uppercase_git_and_redacts_extraheader_variants(repo, tmp_path, monkeypatch):
    import os
    import sys

    from fastbot.capabilities.coding.workspace import WorkspaceLimitError, _redact_git_message

    workspace = Workspace.create(tmp_path / "workspaces", repo)
    if sys.platform == "win32":
        real_scandir = os.scandir

        class _FakeUpperGitEntry:
            name = ".GIT"
            path = str(workspace.coder / ".GIT")

            @staticmethod
            def is_file(*, follow_symlinks=True):
                return True

        class _ScandirCtx:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                entries = list(self._inner.__enter__())
                entries.append(_FakeUpperGitEntry())
                return iter(entries)

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

        monkeypatch.setattr(
            os,
            "scandir",
            lambda p=None: _ScandirCtx(real_scandir(p)) if os.fspath(p) == os.fspath(workspace.coder) else real_scandir(p),
        )
    else:
        (workspace.coder / ".GIT").write_text("gitdir: /outside\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="Nested Git metadata"):
        workspace.capture()

    config = {"http.https://example.com/r.extraHeader": "Authorization: Bearer TopSecretTok99"}
    redacted = _redact_git_message(
        "fatal: authorization: bearer TopSecretTok99 / failed TopSecretTok99 / bearer TopSecretTok99", config,
    )
    assert "TopSecretTok99" not in redacted and "[private header]" in redacted

    with pytest.raises(WorkspaceError) as exc_info:
        _git(
            "-c", "alias.leak=!sh -c 'echo Authorization: Bearer SecretStreamTok >&2; exit 2'",
            "leak", config={"http.https://example.com/r.extraHeader": "Authorization: Bearer SecretStreamTok"},
            max_output_bytes=64,
        )
    assert "SecretStreamTok" not in str(exc_info.value) and not isinstance(exc_info.value, WorkspaceLimitError)
