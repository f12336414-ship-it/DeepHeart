"""Explicit authoring of a documentation draft for the existing skill catalog."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from deepheart.bots.recipes import _CONTENT_LIMIT, read_recipe_content
from deepheart.bots.skills.skill_catalog import documentation_skill_metadata
from deepheart.runtime.errors import RelayError
from deepheart.runtime.state import relay_thread
from deepheart.runtime.storage.checkpoints import RuntimeStoreProvider
from deepheart.scheduling.scheduler import queued_task
from deepheart.workflows.engine import AssistanceWorkflow, RelayEngine


def configure(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("task_id", nargs="?", help="successfully completed read-only task")
    source.add_argument("--from-file", type=Path, metavar="SKILL.md", help="operator-authored documentation skill")
    parser.add_argument("--name", help="skill name for a task-based draft")
    parser.add_argument("--description", help="when to use the skill, required for a task-based draft")
    parser.add_argument("--method", type=Path, metavar="MARKDOWN", help="operator-authored Markdown procedure to include")
    parser.add_argument("--output", required=True, type=Path, metavar="ROOT", help="directory for NAME/SKILL.md")


def _workflow(thread: str, state_dir: Path, stores: RuntimeStoreProvider) -> AssistanceWorkflow:
    if thread.startswith("queue:"):
        raise RelayError("Use the public task ID without the queue prefix")
    queued = queued_task(state_dir, thread, stores=stores)
    if queued is not None:
        if (queued.status != "completed" or not isinstance(queued.result, dict)
                or queued.result.get("status") != "succeeded"):
            raise RelayError("Skill drafting requires a successfully completed read-only task")
        thread = relay_thread(thread)
    return RelayEngine(state_dir, stores=stores).completed_assistance_workflow(thread)


def _draft_from_task(args: argparse.Namespace, workflow: AssistanceWorkflow) -> bytes:
    front = yaml.safe_dump(
        {"name": args.name, "description": args.description.strip()}, sort_keys=False, allow_unicode=True,
    )
    steps = []
    if args.method is not None:
        method = read_recipe_content(args.method).decode("utf-8").strip("\r\n")
        if not method.strip():
            raise ValueError("The operator-authored method is empty")
        steps.append(method)
    if workflow.handed_off:
        steps.append("Hand off independent work with a focused goal and the evidence relevant to that decision.")
    if workflow.parallel:
        steps.append("Use separate read-only lanes for independent questions. Report any evidence gaps across the lanes.")
    if workflow.cited_evidence:
        steps.append(
            "Read authorized evidence with `read_artifact`, or use `search_documents` when a document corpus is supplied. "
            "Tie each finding to its source and pass the supporting evidence IDs to `finish_task`."
        )
    if not steps:
        steps.append("Answer the requested question with the available information. Identify claims that need additional evidence.")
    return ("---\n" + front + "---\n\n" + "\n\n".join(steps) + "\n").encode("utf-8")


def _install_draft(root: Path, name: str, content: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    folder = root / name
    output = folder / "SKILL.md"
    if not folder.exists() and not folder.is_symlink():
        with TemporaryDirectory(prefix=".deepheart-skill-", dir=root) as staging:
            candidate = Path(staging) / name
            candidate.mkdir()
            (candidate / output.name).write_bytes(content)
            # Install an entire skill at once. Existing nonempty directories cannot be replaced by rename.
            try:
                candidate.rename(folder)
            except OSError:
                if not folder.exists():
                    raise
            else:
                return output

    if (
        folder.is_dir() and not folder.is_symlink() and not folder.is_junction()
        and not output.is_symlink() and output.is_file() and all(path == output for path in folder.iterdir())
        and read_recipe_content(output) == content
    ):
        return output
    raise FileExistsError(f"A different skill draft already exists at {folder}")


def draft(args: argparse.Namespace, state_dir: Path, *, stores: RuntimeStoreProvider) -> dict[str, str]:
    if args.from_file is not None:
        if any(value is not None for value in (args.name, args.description, args.method)):
            raise ValueError("--from-file supplies the entire skill and cannot be combined with --name, --description, or --method")
        content = read_recipe_content(args.from_file)
    else:
        if not args.name or not args.description or not args.description.strip():
            raise ValueError("A task-based draft needs --name and --description")
        content = _draft_from_task(args, _workflow(args.task_id, state_dir, stores))
    if len(content) > _CONTENT_LIMIT:
        raise ValueError("A documentation skill must be at most 64 KiB")
    name, description = documentation_skill_metadata(content.decode("utf-8"))
    if name.endswith("-") or "--" in name:
        raise ValueError("Skill names cannot end with a hyphen or contain consecutive hyphens")
    output = _install_draft(args.output.resolve(), name, content)
    return {
        "status": "draft", "name": name, "description": description,
        "sha256": hashlib.sha256(content).hexdigest(), "output": str(output),
    }
