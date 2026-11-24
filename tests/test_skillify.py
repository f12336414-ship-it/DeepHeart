import hashlib
import json
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from deepheart.entrypoints.cli import main
from deepheart.scheduling.scheduler import queue_for
from deepheart.workflows.engine import RelayEngine

from test_assistance import _Scripted, call
from test_relay import FixtureRunner, _TEST
from test_skill_catalog import _local_smoke, _location, _manifest
from test_workspace import repo


def _no_model(*args, **kwargs):
    pytest.fail("Skill drafting must not start a model or a coding runner")


def test_explicit_draft_needs_operator_approval_before_the_next_task_loads_it(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    root = tmp_path / "drafts"
    manifest = _manifest(tmp_path)
    original_manifest = manifest.read_bytes()
    monkeypatch.setenv("DEEPHEART_SKILL_CATALOG", str(manifest))
    monkeypatch.setattr("deepheart.bots.skills.skill_catalog._smoke", _local_smoke)
    cli = ["--state-dir", str(state)]
    source = tmp_path / "private-evidence-filename.txt"
    source.write_bytes(b"private-evidence-content")
    evidence = hashlib.sha256(source.name.encode() + b"\0" + source.read_bytes()).hexdigest()
    method = tmp_path / "procedure.md"
    method.write_text("Group shipped changes by area and check for breaking changes.", encoding="utf-8")

    class FallbackModel(_Scripted):
        def _generate(self, messages, *args, **kwargs):
            if self.i:
                lookup = json.loads(next(message.content for message in messages if isinstance(message, ToolMessage)))
                assert lookup[0]["bot_id"] == "analyst" and lookup[0]["fallback"] is True
            return super()._generate(messages, *args, **kwargs)

    def complete_with_fallback(task_id):
        model = FallbackModel(responses=[
            call("lookup_registry", "find", keyword="release-brief"),
            call("read_artifact", "read", artifact_id=evidence),
            call("finish_task", "done", summary="private-model-answer", artifact_ids=[evidence]),
        ])
        assert main([
            *cli, "assist", "--task-id", task_id, "--request", "private-user-request", "--input", str(source),
        ], assistant_model_factory=lambda: model, runner_factory=_no_model) == 0
        completed = json.loads(capsys.readouterr().out)
        assert completed["status"] == "succeeded"
        assert [hop["role"] for hop in completed["trace"]] == ["analyst"]

    task_id = "unmatched-private-task"
    complete_with_fallback(task_id)
    assert not root.exists()
    assert all(task.payload.get("kind") != "skill_recovery" for task in queue_for(state).list_tasks())

    assert main([
        *cli, "/skillify", task_id, "--name", "release-brief", "--description",
        "Summarize shipped release changes", "--method", str(method), "--output", str(root),
    ], assistant_model_factory=_no_model, runner_factory=_no_model) == 0
    record = json.loads(capsys.readouterr().out)
    draft = Path(record["output"])
    assert record == {
        "status": "draft", "name": "release-brief", "description": "Summarize shipped release changes",
        "output": str(root / "release-brief" / "SKILL.md"), "sha256": hashlib.sha256(draft.read_bytes()).hexdigest(),
    }
    draft_text = draft.read_text(encoding="utf-8")
    assert method.read_text(encoding="utf-8") in draft_text
    assert "authorized evidence" in draft_text
    for private in ("private-evidence", evidence, "private-model-answer", "private-user-request", task_id):
        assert private not in draft_text
        assert private not in json.dumps(record)
    assert manifest.read_bytes() == original_manifest
    complete_with_fallback("after-draft")

    draft.write_text(draft_text + "\nHighlight operator-verified migrations.\n", encoding="utf-8")
    approved_sha256 = hashlib.sha256(draft.read_bytes()).hexdigest()
    assert approved_sha256 != record["sha256"]
    _manifest(tmp_path, local=[_location(root, "operator-drafts", {"release-brief": {
        "sha256": approved_sha256, "description": record["description"],
        "permissions": [], "reviewer": "local-operator", "approval_ref": "fixture-review",
    }})])
    specialist = f"aux-skill-{approved_sha256[:20]}"

    class ReviewedModel(_Scripted):
        def bind_tools(self, tools, **kwargs):
            assert {"write_file", "edit_file", "execute"}.isdisjoint({tool.name for tool in tools})
            return self

        def _generate(self, messages, *args, **kwargs):
            pinned = [message.content for message in messages if isinstance(message, HumanMessage)
                      and message.additional_kwargs.get("lc_source") == "pinned_skill"]
            assert any("Highlight operator-verified migrations." in message for message in pinned)
            return super()._generate(messages, *args, **kwargs)

    planner = _Scripted(responses=[
        call("lookup_registry", "find", keyword="release-brief"),
        call("handoff_bot", "handoff", to_bot_id=specialist, goal="Apply reviewed method",
             summary="Use the approved release method", artifact_ids=[]),
    ])
    writer = ReviewedModel(responses=[
        call("finish_task", "done", summary="Reviewed method applied", artifact_ids=[]),
    ])
    models = iter((planner, writer))
    assert main([
        *cli, "assist", "--task-id", "after-review", "--request", "Summarize the release",
    ], assistant_model_factory=lambda: next(models), runner_factory=_no_model) == 0
    assert json.loads(capsys.readouterr().out)["trace"][-1]["role"] == specialist


def test_skillify_resolves_the_public_id_of_a_successful_queued_assistance_task(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DEEPHEART_SKILL_CATALOG", raising=False)
    cli = ["--state-dir", str(tmp_path / "state")]
    assert main([*cli, "submit-assist", "--task-id", "queued-assist", "--request", "private queued request"]) == 0
    capsys.readouterr()
    output = tmp_path / "drafts"
    options = ["--name", "queue-brief", "--description", "Summarize queued evidence", "--output", str(output)]
    assert main([*cli, "skillify", "queued-assist", *options]) == 1
    assert "successfully completed read-only task" in capsys.readouterr().err
    assert not output.exists()

    model = _Scripted(responses=[call("finish_task", "done", summary="private queued answer", artifact_ids=[])])
    assert main([*cli, "worker", "--pool", "light", "--once"], assistant_model_factory=lambda: model) == 0
    delivery = json.loads(capsys.readouterr().out)
    assert delivery["status"] == "completed" and delivery["result"]["status"] == "succeeded"
    assert main([*cli, "skillify", "queue:queued-assist", *options]) == 1
    assert "public task ID" in capsys.readouterr().err
    assert main([*cli, "skillify", "queued-assist", *options], assistant_model_factory=_no_model) == 0
    assert Path(json.loads(capsys.readouterr().out)["output"]).is_file()


def test_skillify_rejects_a_completed_coding_relay(repo, tmp_path, capsys):
    state = tmp_path / "state"
    runner = FixtureRunner()
    report = RelayEngine(state, lambda: runner).start(repo, "Set the answer", _TEST, task_id="coding")
    assert report["status"] == "succeeded"
    output = tmp_path / "drafts"
    assert main([
        "--state-dir", str(state), "skillify", "coding", "--name", "coding-method",
        "--description", "Identify a repeatable method", "--output", str(output),
    ], runner_factory=_no_model) == 1
    assert "successfully completed read-only task" in capsys.readouterr().err
    assert not output.exists()


def test_skillify_import_preserves_reviewable_bytes_and_never_replaces_a_draft(tmp_path, capsys):
    state = tmp_path / "state"
    source = tmp_path / "SKILL.md"
    document = b"---\r\nname: evidence-brief\r\ndescription: Summarize evidence for review\r\n---\r\n\r\nCite file and page.\r\n"
    source.write_bytes(document)
    root = tmp_path / "drafts"
    args = ["--state-dir", str(state), "skillify", "--from-file", str(source), "--output", str(root)]
    assert main(args, assistant_model_factory=_no_model) == 0
    receipt = json.loads(capsys.readouterr().out)
    output = Path(receipt["output"])
    assert output.read_bytes() == document
    assert receipt["sha256"] == hashlib.sha256(document).hexdigest()
    assert list(output.parent.iterdir()) == [output]
    assert not state.exists()
    assert main(args, assistant_model_factory=_no_model) == 0
    assert json.loads(capsys.readouterr().out) == receipt
    source.write_bytes(document + b"Changed method")
    assert main(args, assistant_model_factory=_no_model) == 1
    assert output.read_bytes() == document
    assert list(root.iterdir()) == [output.parent]


def test_failed_draft_install_can_retry(tmp_path, monkeypatch):
    source = tmp_path / "SKILL.md"
    source.write_text("---\nname: retry-skill\ndescription: A reviewed method\n---\n\nRead the evidence.\n", encoding="utf-8")
    root = tmp_path / "drafts"
    args = ["--state-dir", str(tmp_path / "state"), "skillify", "--from-file", str(source), "--output", str(root)]

    def fail_before_install(path, target):
        assert (path / "SKILL.md").read_bytes() == source.read_bytes()
        raise OSError("injected before draft installation")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_before_install)
        assert main(args) == 1
    assert not list(root.iterdir())
    assert main(args) == 0
    assert (root / "retry-skill" / "SKILL.md").read_bytes() == source.read_bytes()


@pytest.mark.parametrize(("name", "body"), [
    ("../outside", "Read the evidence."),
    ("consecutive--hyphens", "Read the evidence."),
    ("ends-in-hyphen-", "Read the evidence."),
    ("active-script", "```python\nprint('active content')\n```"),
])
def test_skillify_rejects_invalid_or_active_import_before_writing(tmp_path, name, body):
    source = tmp_path / "SKILL.md"
    source.write_text(f"---\nname: {name}\ndescription: Record the method\n---\n\n{body}\n", encoding="utf-8")
    root = tmp_path / "drafts"
    assert main([
        "--state-dir", str(tmp_path / "state"), "skillify", "--from-file", str(source), "--output", str(root),
    ]) == 1
    assert not root.exists()
