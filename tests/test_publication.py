import json

import pytest

from deepheart.capabilities.coding import publication
from deepheart.entrypoints.cli import main
from deepheart.runtime.errors import RelayError
from deepheart.runtime.storage.store import EffectNotStarted, IndeterminateEffect
from deepheart.runtime.workspace import WorkspaceError
from deepheart.scheduling.scheduler import TaskConflict, queue_for
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.worker import CodingWorker, submit_coding_task

from test_relay import _TEST, FixtureRunner
from test_workspace import git, repo


@pytest.fixture
def remote(repo, tmp_path):
    remote = tmp_path / "bare destination"
    remote.mkdir()
    git(remote, "init", "--bare", "--template=")
    git(repo, "push", str(remote), "HEAD:refs/heads/main")
    return remote


def test_publish_uses_approved_tree_without_modifying_source(tmp_path, repo, remote, capsys):
    state = tmp_path / "state"
    (repo / "initial.txt").write_text("unsaved local edit\n", encoding="utf-8")
    approved = RelayEngine(state, FixtureRunner).start(repo, "Set the answer", _TEST, task_id="pub")
    assert approved["status"] == "succeeded"

    args = ["--state-dir", str(state), "publish", "pub", "--remote", str(remote), "--branch", "main"]
    assert main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "published"
    assert git(remote, "rev-parse", "refs/heads/main") == receipt["commit"]
    assert git(remote, "rev-parse", "refs/heads/main^{tree}") == approved["approved_tree"]
    assert git(remote, "rev-parse", "refs/heads/main^") == approved["base_commit"]
    assert git(repo, "rev-parse", "HEAD") == approved["base_commit"]
    assert (repo / "initial.txt").read_text(encoding="utf-8") == "unsaved local edit\n"
    assert not (repo / "answer.txt").exists()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == receipt


def test_unapproved_and_changed_target_are_rejected(tmp_path, repo, remote):
    state = tmp_path / "state"
    engine = RelayEngine(state, FixtureRunner)
    started = engine.start(repo, "Set the answer", _TEST, task_id="pub", hops=1)
    assert started["status"] == "paused"
    with pytest.raises(RelayError, match="no approved"):
        engine.publish("pub", str(remote), "main")

    (repo / "advanced.txt").write_text("branch advanced\n", encoding="utf-8")
    git(repo, "add", "advanced.txt")
    git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "advance")
    git(repo, "push", str(remote), "HEAD:refs/heads/main")
    assert engine.resume("pub")["status"] == "succeeded"

    with pytest.raises(EffectNotStarted, match="Publication target changed"):
        engine.publish("pub", str(remote), "main")
    assert git(remote, "rev-parse", "refs/heads/main") == git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("remote_result", ["updated", "advanced", "not updated"])
def test_uncertain_push_reconciles_using_the_branch_without_resending(
    tmp_path, repo, remote, monkeypatch, remote_result,
):
    state = tmp_path / "state"
    approved = RelayEngine(state, FixtureRunner).start(repo, "Set the answer", _TEST, task_id="pub")
    original_git = publication._git
    push_calls = 0

    def lost_receipt(*args, **kwargs):
        nonlocal push_calls
        if "push" in args:
            push_calls += 1
            if remote_result != "not updated":
                original_git(*args, **kwargs)
            raise WorkspaceError("lost the push response")
        return original_git(*args, **kwargs)

    monkeypatch.setattr(publication, "_git", lost_receipt)
    with pytest.raises(IndeterminateEffect, match="lost the push response"):
        RelayEngine(state).publish("pub", str(remote), "main")

    if remote_result == "advanced":
        git(repo, "fetch", str(remote), "refs/heads/main")
        git(repo, "checkout", "--detach", "FETCH_HEAD")
        (repo / "later.txt").write_bytes(b"later\n")
        git(repo, "add", "later.txt")
        git(repo, "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture", "commit", "-m", "later")
        git(repo, "push", str(remote), "HEAD:refs/heads/main")
        receipt = RelayEngine(state).publish("pub", str(remote), "main")
        assert git(remote, "rev-parse", "refs/heads/main^") == receipt["commit"]
        assert git(remote, "rev-parse", f"{receipt['commit']}^{{tree}}") == approved["approved_tree"]
    elif remote_result == "updated":
        receipt = RelayEngine(state).publish("pub", str(remote), "main")
        assert git(remote, "rev-parse", "refs/heads/main") == receipt["commit"]
        assert git(remote, "rev-parse", "refs/heads/main^{tree}") == approved["approved_tree"]
    else:
        with pytest.raises(IndeterminateEffect, match="unresolved outcome"):
            RelayEngine(state).publish("pub", str(remote), "main")
        assert git(remote, "rev-parse", "refs/heads/main") == approved["base_commit"]
    assert push_calls == 1


@pytest.mark.parametrize("policy", ["pre-receive", "receive.denyNonFastForwards"])
def test_custom_local_receive_policy_is_rejected_without_running_or_bypassing_it(tmp_path, repo, remote, policy):
    if policy == "pre-receive":
        hook = remote / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\ntouch hook-ran\nexit 1\n")
        hook.chmod(0o755)
    else:
        git(remote, "config", policy, "true")

    engine = RelayEngine(tmp_path / "state", FixtureRunner)
    approved = engine.start(repo, "Set the answer", _TEST, task_id="pub")
    with pytest.raises(EffectNotStarted, match="unsupported"):
        engine.publish("pub", str(remote), "main")
    assert git(remote, "rev-parse", "refs/heads/main") == approved["base_commit"]
    assert not (remote / "hook-ran").exists()


def test_https_credential_applies_only_to_authorized_repository(monkeypatch):
    monkeypatch.setenv("DEEPHEART_GIT_AUTHORIZATION", "Bearer synthetic-canary")
    exact = publication._Target.parse("https://git.example.invalid/owner/repo.git", "main")
    assert not any("synthetic-canary" in value for value in exact.config().values())
    monkeypatch.setenv("DEEPHEART_GIT_AUTH_REMOTE", "https://GIT.example.invalid:443/owner/repo.git/")
    assert "Authorization: Bearer synthetic-canary" in exact.config().values()
    for unrelated in (
        "https://other.example.invalid/owner/repo.git",
        "https://git.example.invalid:8443/owner/repo.git",
        "https://git.example.invalid/owner/other.git",
    ):
        config = publication._Target.parse(unrelated, "main").config()
        assert not any("synthetic-canary" in value for value in config.values())


def test_bare_clone_origin_metadata_does_not_block_publication(tmp_path, repo):
    cloned = tmp_path / "cloned.git"
    git(repo, "clone", "--bare", "--template=", str(repo), str(cloned))
    branch = git(repo, "branch", "--show-current")
    engine = RelayEngine(tmp_path / "state", FixtureRunner)
    approved = engine.start(repo, "Set the answer", _TEST, task_id="publish-clone")
    engine.publish("publish-clone", str(cloned), branch)
    assert git(cloned, "rev-parse", f"refs/heads/{branch}^{{tree}}") == approved["approved_tree"]


def test_automatic_publication_recovers_lost_response_without_rerunning_tools(tmp_path, repo, remote, monkeypatch):
    state = tmp_path / "state"
    queued = submit_coding_task(
        state, repo, "Set the answer", _TEST, task_id="auto", priority=1, max_hops=4,
        publish_remote=str(remote), publish_branch="main",
    )
    assert git(remote, "rev-parse", "refs/heads/main") == queued.payload["base_commit"]
    real_git = publication._git
    push_calls = 0

    def lost_receipt(*args, **kwargs):
        nonlocal push_calls
        result = real_git(*args, **kwargs)
        if "push" in args:
            push_calls += 1
            raise WorkspaceError("process ended after the push")
        return result

    monkeypatch.setattr(publication, "_git", lost_receipt)
    runner = FixtureRunner()
    blocked = CodingWorker(state, "first", lambda: runner).run_once()
    assert blocked.status == "paused"
    assert push_calls == 1
    queue = queue_for(state)
    assert queue.delivery("auto") == blocked.pause_detail["publication"]
    with pytest.raises(TaskConflict, match="already been reserved"):
        queue.steer("auto", {"instruction": "new direction"})
    with pytest.raises(TaskConflict, match="already been reserved"):
        queue.cancel("auto")
    queue.resume("auto", pause_version=blocked.pause_version)

    finalized = CodingWorker(state, "new", lambda: pytest.fail("relay must be recovered without tools")).run_once()
    assert finalized.status == "completed"
    assert finalized.result["publication"]["status"] == "published"
    assert git(remote, "rev-parse", "refs/heads/main") == finalized.result["publication"]["commit"]
    assert git(remote, "rev-parse", "refs/heads/main^{tree}") == finalized.result["approved_tree"]
    assert push_calls == 1


def test_publication_hold_requires_exact_action_digest_and_version(tmp_path, repo, remote, capsys):
    state = tmp_path / "state"
    queued = submit_coding_task(
        state, repo, "Set the answer", _TEST, task_id="hold", priority=1, max_hops=4,
        publish_remote=str(remote), publish_branch="main", require_publish_approval=True,
    )
    paused = CodingWorker(state, "before", FixtureRunner).run_once()
    assert paused.status == "paused"
    assert paused.pause_detail["kind"] == "approval_required"
    assert git(remote, "rev-parse", "refs/heads/main") == queued.payload["base_commit"]
    assert queue_for(state).delivery("hold") is None
    common = ["--state-dir", str(state)]
    version = str(paused.pause_version)
    digest = paused.pause_detail["action_sha256"]
    assert main([*common, "resume", "hold", "--pause-version", version]) == 1
    assert main([*common, "approve", "hold", "--pause-version", version, "--action-sha256", "0" * 64]) == 1
    assert main([*common, "approve", "hold", "--pause-version", "0", "--action-sha256", digest]) == 1
    assert main([*common, "approve", "hold", "--pause-version", version, "--action-sha256", digest]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "queued"

    completed = CodingWorker(state, "after", lambda: pytest.fail("The approval must resume without tools")).run_once()
    assert completed.status == "completed"
    assert git(remote, "rev-parse", "refs/heads/main") == completed.result["publication"]["commit"]


def _policy(path, remote, *, default="allow", decision="require_approval"):
    path.write_text(json.dumps({"git_publication": {"default": default, "rules": [
        {"remote": str(remote), "branch": "main", "decision": decision},
    ]}}), encoding="utf-8")


@pytest.mark.parametrize("changed", ["policy", "destination"])
def test_risk_policy_reprompts_when_former_approval_no_longer_describes_action(tmp_path, repo, remote, monkeypatch, changed):
    from deepheart.entrypoints.channels import LocalChannels

    rules = tmp_path / "risk.json"
    _policy(rules, remote)
    monkeypatch.setenv("DEEPHEART_RISK_POLICY", str(rules))
    state = tmp_path / "state"
    original = submit_coding_task(state, repo, "Set the answer", _TEST, task_id="policy-case", priority=1, max_hops=4,
                                  publish_remote=str(remote), publish_branch="main")
    assert CodingWorker(state, "first", FixtureRunner).run_once().status == "paused"
    channel = LocalChannels(state)
    before = channel.pending_approval(original.task_id)
    channel.approve(original.task_id, pause_version=before.pause_version, action_sha256=before.action_sha256)
    if changed == "policy":
        _policy(rules, remote, default="deny")
    else:
        remote.rename(tmp_path / "former destination.git")
        remote.mkdir()
        git(remote, "init", "--bare", "--template=")
        git(repo, "push", str(remote), "HEAD:refs/heads/main")
    worker = CodingWorker(state, "resumed", lambda: pytest.fail("Approval must not rerun code"))
    paused = worker.run_once()
    assert paused.status == "paused" and git(remote, "rev-parse", "refs/heads/main") == original.payload["base_commit"]
    after = channel.pending_approval(original.task_id)
    assert after.pause_version > before.pause_version and after.action_sha256 != before.action_sha256
    key = "policy_sha256" if changed == "policy" else "destination_sha256"
    assert before.action[key] != after.action[key]
    with pytest.raises(TaskConflict):
        channel.approve(original.task_id, pause_version=before.pause_version, action_sha256=before.action_sha256)
    channel.approve(original.task_id, pause_version=after.pause_version, action_sha256=after.action_sha256)
    completed = worker.run_once()
    assert completed.status == "completed"
    assert git(remote, "rev-parse", "refs/heads/main") == completed.result["publication"]["commit"]


def test_manual_publish_uses_same_approval_channel_and_refuses_unimplemented_actions(tmp_path, repo, remote, monkeypatch, capsys):
    from deepheart.entrypoints.channels import LocalChannels
    from deepheart.runtime.risk_policy import RiskDenied, RiskPolicy

    rules = tmp_path / "risk.json"
    _policy(rules, remote)
    monkeypatch.setenv("DEEPHEART_RISK_POLICY", str(rules))
    with pytest.raises(RiskDenied, match="No authorized execution adapter"):
        RiskPolicy.load().decide("send_email", str(remote), "main")
    state = tmp_path / "state"
    report = RelayEngine(state, FixtureRunner).start(repo, "Set the answer", _TEST, task_id="manual")
    args = ["--state-dir", str(state), "publish", "manual", "--remote", str(remote), "--branch", "main"]
    assert main(args) == 0
    submitted = json.loads(capsys.readouterr().out)
    assert submitted["source_task"] == "manual" and submitted["status"] == "queued"
    task_id = submitted["task_id"]
    worker = CodingWorker(state, "publish-only", lambda: pytest.fail("Publication needs no code tools"))
    assert worker.run_once().status == "paused"
    channel = LocalChannels(state)
    request = channel.pending_approval(task_id)
    assert git(remote, "rev-parse", "refs/heads/main") == report["base_commit"]
    channel.approve(task_id, pause_version=request.pause_version, action_sha256=request.action_sha256)
    assert worker.run_once().status == "completed"
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "published"


def test_risk_policy_change_after_target_read_still_blocks_dispatch(tmp_path, repo, remote, monkeypatch):
    rules = tmp_path / "risk.json"
    _policy(rules, remote, decision="allow")
    monkeypatch.setenv("DEEPHEART_RISK_POLICY", str(rules))
    state = tmp_path / "state"
    task = submit_coding_task(state, repo, "Set the answer", _TEST, task_id="race", priority=1, max_hops=4,
                              publish_remote=str(remote), publish_branch="main")
    original = publication._git
    pushes = []

    def change_policy_after_read(*args, **kwargs):
        if "push" in args:
            pushes.append(args)
        result = original(*args, **kwargs)
        if "ls-remote" in args:
            _policy(rules, remote)
        return result

    monkeypatch.setattr(publication, "_git", change_policy_after_read)
    paused = CodingWorker(state, "worker", FixtureRunner).run_once()
    assert paused.status == "paused" and paused.pause_detail["kind"] == "approval_required"
    assert queue_for(state).delivery(task.task_id) is None
    assert pushes == [] and git(remote, "rev-parse", "refs/heads/main") == task.payload["base_commit"]


def test_canonical_remote_branch_validation_and_deterministic_push_retry(tmp_path, repo, remote, monkeypatch):
    from deepheart.capabilities.coding.publication import publish_tree
    from deepheart.runtime.contracts import canonical_https_remote_key, validate_branch_name
    from deepheart.runtime.risk_policy import RiskDenied, RiskPolicy, publication_approval
    from deepheart.runtime.storage.store import EffectNotStarted, EffectStore
    from deepheart.runtime.workspace import Workspace, WorkspaceError
    from deepheart.scheduling.scheduler import queue_for
    from deepheart.workflows.worker import submit_publication_approval

    base_url = "HTTPS://Example.COM.:443/Org/Repo/"
    assert canonical_https_remote_key(base_url) == canonical_https_remote_key("https://example.com/Org/Repo.git")
    for bad in ("https://example.com/a%2Fb", "https://example.com/a\\b", "https://example.com/a/../b"):
        with pytest.raises(WorkspaceError):
            canonical_https_remote_key(bad)
    for bad_branch in ("refs/heads/main", " main", "bad branch"):
        with pytest.raises(WorkspaceError):
            validate_branch_name(bad_branch)

    policy_file = tmp_path / "risk.json"
    policy_file.write_text(json.dumps({
        "git_publication": {
            "default": "deny",
            "rules": [{"remote": "https://Example.COM./Org/Repo.git", "branch": "main", "decision": "allow"}],
        },
    }), encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_RISK_POLICY", str(policy_file))
    assert RiskPolicy.load().decide("git_publication", "https://example.com:443/Org/Repo", "main") == "allow"

    policy_file.write_text(json.dumps({
        "git_publication": {"default": "deny", "rules": [{"remote": "https://example.com/a/../b", "branch": "main", "decision": "allow"}]},
    }), encoding="utf-8")
    with pytest.raises(RiskDenied):
        RiskPolicy.load()
    monkeypatch.delenv("DEEPHEART_RISK_POLICY", raising=False)

    workspace = Workspace.create(tmp_path / "ws", repo)
    (workspace.coder / "change.txt").write_text("hi\n", encoding="utf-8")
    tree = workspace.capture()
    effects = EffectStore(tmp_path / "effects.sqlite")
    real_git = publication._git

    def rejected_push(*args, **kwargs):
        if "push" in args:
            raise WorkspaceError("! [remote rejected] main -> main (protected branch hook)")
        return real_git(*args, **kwargs)

    monkeypatch.setattr(publication, "_git", rejected_push)
    with pytest.raises(EffectNotStarted, match="rejected by the remote"):
        publish_tree(workspace, tree, "t1", str(remote), "main", effects)
    assert effects.operations_count("", status="pending") == 0

    state = tmp_path / "queue_state"
    approval = publication_approval(
        "t1", "direct-1",
        {"remote": str(remote), "branch": "main", "tree": tree, "base_commit": workspace.base, "steer_version": 0},
        force=True,
    )
    first = submit_publication_approval(state, approval)
    queue = queue_for(state)
    lease = queue.claim("w")
    queue.fail(lease, "rejected")
    second = submit_publication_approval(state, approval)
    assert second.task_id == f"{first.task_id}-r1" and second.status == "queued"
