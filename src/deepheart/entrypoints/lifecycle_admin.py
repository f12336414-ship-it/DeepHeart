from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path

from filelock import FileLock, Timeout

from deepheart.bots.lifecycle.optimization import corpus_cases
from deepheart.bots.recipes import approve_import, export_recipe, import_recipe, inspect_import
from deepheart.bots.registry import BotRegistry
from deepheart.memory.memory import MemoryStore
from deepheart.memory.memory_harvest import harvest_authorized_artifacts
from deepheart.runtime.errors import RelayError
from deepheart.runtime.models.model_router import MODEL_TIERS
from deepheart.runtime.state import private_state_directory, relay_thread
from deepheart.runtime.storage.store import EffectNotStarted, IndeterminateEffect, _json
from deepheart.runtime.workspace import WorkspaceError, repository_root
from deepheart.scheduling.scheduler import queued_task
from deepheart.workflows.engine import RelayEngine
from deepheart.workflows.reflection import observe_relay_result
from deepheart.workflows.runtime_gc import collect_runtime
from deepheart.workflows.runtime_stores import RuntimeStoreExtensions, RuntimeStoreProvider, SQLiteRuntimeStores


def configure(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="lifecycle_action", required=True)
    versions = commands.add_parser("versions", help="List bot versions and evaluation references")
    versions.add_argument("bot_id")

    propose = commands.add_parser("propose", help="Stage a revised bot recipe")
    propose.add_argument("bot_id")
    propose.add_argument("prompt", type=Path)
    propose.add_argument("--expected", required=True, type=int)
    propose.add_argument("--model-tier", choices=MODEL_TIERS, help="default routing tier for this version")

    for action in ("promote", "rollback"):
        select = commands.add_parser(action, help=f"{action.capitalize()} an evaluated bot version")
        select.add_argument("bot_id")
        select.add_argument("version", type=int)
        select.add_argument("--expected", required=True, type=int)
        select.add_argument("--evidence", required=True)

    revive = commands.add_parser("revive", help="Restore an archived bot to the directory")
    revive.add_argument("bot_id")

    archive = commands.add_parser("archive", help="Archive an active bot in the directory")
    archive.add_argument("bot_id")

    exporter = commands.add_parser("export", help="Emit a public bot recipe with local reviewed skill pins")
    exporter.add_argument("bot_id")
    exporter.add_argument("--skill", action="append", default=[])
    exporter.add_argument("--env-name", action="append", default=[])
    exporter.add_argument("--public-prompt", type=Path)
    exporter.add_argument("--prompt-sha256")
    exporter.add_argument("--skill-root", type=Path, default=Path("."))
    exporter.add_argument("--approved-skills", type=Path, help="Controller-owned JSON map of reviewed skill digests")

    importer = commands.add_parser("import", help="Register an inactive, unprivileged bot from a public recipe")
    importer.add_argument("recipe", type=Path)
    importer.add_argument("--bot-id")

    inspect = commands.add_parser("inspect-import", help="Inspect quarantined contents and requested rights")
    inspect.add_argument("bot_id")
    approve = commands.add_parser("approve-import", help="Approve a specific recipe digest without granting its requests")
    approve.add_argument("bot_id")
    approve.add_argument("--sha256", required=True)
    approve.add_argument("--by", required=True)
    approve.add_argument("--evidence", required=True)

    reflect = commands.add_parser("reflect", help="Record trusted task measurements and optionally extract scoped lessons")
    reflect.add_argument("task_id")
    reflect.add_argument("--artifact", action="append", default=[], help="Explicitly authorize a task artifact for budgeted extraction")

    optimize = commands.add_parser("optimize", help="Inspect a project candidate and evaluate an approved history corpus")
    optimize.add_argument("bot_id")
    optimize.add_argument("--repo", required=True, type=Path)
    optimize.add_argument("--cases", type=Path)
    optimize.add_argument("--cases-sha256")
    optimize.add_argument("--evaluation-micros", type=int, help="Authorize recurring replay of these cases with this currency allowance per evaluation")
    optimize.add_argument("--reviewed-by", help="Operator who reviewed the recurring project corpus")

    gc = commands.add_parser("gc", help="Collect expired copies of completed workspaces")
    gc.add_argument("--retention", type=float, default=30 * 86400, help="Workspace retention in seconds")
    gc.add_argument("--every", type=float, help="Repeat at this interval in seconds while running")
    gc.add_argument("--scheduled-once", action="store_true", help="Run one deduplicated interval for an external timer")
    gc.add_argument("--schedule-id", default="maintenance.gc", help="Identity for this scheduled cleanup in the local event stream")
    gc.add_argument("--alert-after", type=int, help="Consecutive empty scheduled runs before a reminder")


def run(args: argparse.Namespace, state_dir: Path, *, stores: RuntimeStoreProvider | None = None) -> int:
    action = args.lifecycle_action
    try:
        state_dir = state_dir.resolve()
        private_state_directory(state_dir)
        provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
        if action == "gc":
            if args.every is not None and (not math.isfinite(args.every) or args.every <= 0):
                raise ValueError("Collection interval must be positive and finite")
            if args.scheduled_once and args.every is None:
                raise ValueError("Scheduled one-shot collection requires --every")
            if args.every is None:
                print(json.dumps(asdict(collect_runtime(state_dir, retention_seconds=args.retention, stores=provider)), ensure_ascii=False), flush=True)
                return 0
            _scheduled_gc(state_dir, provider, args)
            return 0

        if action == "reflect":
            if args.task_id.startswith("queue:"):
                raise ValueError("Use the public task ID without the queue prefix")
            queued = queued_task(state_dir, args.task_id, stores=provider)
            if queued is not None and queued.status not in {"completed", "failed"}:
                raise ValueError("Reflection requires a finalized task")
            thread = relay_thread(args.task_id) if queued is not None else args.task_id
            engine = RelayEngine(state_dir, stores=provider)
            report = engine.status(thread)
            if report["status"] not in {"succeeded", "partial", "failed"}:
                raise ValueError("Reflection requires a closed relay checkpoint")
            record = {"samples": [asdict(sample) for sample in observe_relay_result(state_dir, report, stores=provider, strict=True)]}
            if args.artifact:
                router = RuntimeStoreExtensions(state_dir, provider).model_router()
                if router is None:
                    raise ValueError("Optional extraction requires DEEPHEART_MODEL_ROUTER_CONFIG for billing")
                record["candidates"] = harvest_authorized_artifacts(state_dir, report, args.artifact, router=router, stores=provider)
            print(json.dumps(record, ensure_ascii=False))
            return 0

        registry = provider.registry()
        if action == "optimize":
            record = _optimize(state_dir, registry, args, provider)
        elif action == "versions":
            current = registry.get(args.bot_id)
            record = {"current": current.version, "history": [
                {"version": version.card.version, "based_on": version.based_on, "evaluation": version.evidence,
                 "model_tier": version.card.routing_tier}
                for version in registry.list_versions(args.bot_id)
            ]}
        elif action == "propose":
            current = registry.get(args.bot_id)
            staged = registry.propose_version(
                replace(current, system_prompt=args.prompt.read_text(encoding="utf-8"),
                        model_tier=args.model_tier if args.model_tier is not None else current.model_tier),
                expected_version=args.expected,
            )
            record = {"candidate_version": staged.card.version, "based_on": staged.based_on}
        elif action in {"promote", "rollback"}:
            select = registry.promote_version if action == "promote" else registry.rollback_version
            card = select(args.bot_id, args.version, expected_version=args.expected, evidence=args.evidence)
            record = {"bot": card.bot_id, "version": card.version}
        elif action == "archive":
            card = registry.set_archived(args.bot_id, True)
            record = {"bot": card.bot_id, "status": card.status}
        elif action == "revive":
            try:
                imported = inspect_import(registry, args.bot_id)
            except KeyError:
                imported = None
            if imported is not None and imported["reviewer"] is None:
                raise PermissionError("Review the imported recipe before activating the bot")
            card = registry.set_archived(args.bot_id, False)
            record = {"bot": card.bot_id, "status": card.status}
        elif action == "inspect-import":
            record = inspect_import(registry, args.bot_id)
        elif action == "approve-import":
            card = approve_import(registry, args.bot_id, digest=args.sha256, reviewer=args.by, approval_reference=args.evidence)
            record = {"bot": card.bot_id, "status": card.status, "version": card.version}
        elif action == "export":
            approved = json.loads(args.approved_skills.read_text(encoding="utf-8")) if args.approved_skills else {}
            if not isinstance(approved, dict) or any(not isinstance(value, str) for value in approved.values()):
                raise ValueError("Approved skills must be a map of names to reviewed digests")
            record = export_recipe(
                registry.get(args.bot_id), skill_root=args.skill_root, approved_skills=approved,
                skills=args.skill, env_names=args.env_name, public_prompt=args.public_prompt, approved_prompt=args.prompt_sha256,
            )
        else:
            recipe = json.loads(args.recipe.read_text(encoding="utf-8"))
            if not isinstance(recipe, dict):
                raise ValueError("A recipe object is required")
            card = import_recipe(registry, recipe, bot_id=args.bot_id)
            record = {"bot": card.bot_id, "status": card.status, "permissions": [], "tools": [],
                      "sha256": inspect_import(registry, card.bot_id)["digest"]}
        print(json.dumps(record, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, RelayError, WorkspaceError, EffectNotStarted, IndeterminateEffect) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _optimize(state_dir: Path, registry: BotRegistry, args: argparse.Namespace, stores: RuntimeStoreProvider) -> dict:
    if (args.cases is None) != (args.cases_sha256 is None):
        raise ValueError("Provide both the local historical corpus and its approved SHA-256 digest")
    space = MemoryStore.space_for_repo(repository_root(args.repo))
    optimizer = RuntimeStoreExtensions(state_dir, stores).optimization()
    if (args.evaluation_micros is None) != (args.reviewed_by is None) or (args.evaluation_micros is not None and args.cases is None):
        raise ValueError("Recurring replay authorization needs the corpus, evaluation allowance and reviewer")
    if args.cases is None:
        return optimizer.trial(args.bot_id, space) or optimizer.stage(registry, args.bot_id, space)
    with args.cases.open("rb") as file:
        raw = file.read(65_537)
    cases = corpus_cases(raw, args.cases_sha256)
    if args.evaluation_micros is not None:
        optimizer.authorize_corpus(args.bot_id, space, raw, digest=args.cases_sha256,
                                   allowance=args.evaluation_micros, reviewer=args.reviewed_by)
        return {"authorized_corpus": args.cases_sha256, "bot": args.bot_id, "evaluation_micros": args.evaluation_micros,
                "trial": optimizer.trial(args.bot_id, space)}
    optimizer.stage(registry, args.bot_id, space)
    return optimizer.replay_with_budget(registry, args.bot_id, space, cases, digest=args.cases_sha256)


def _scheduled_gc(state_dir: Path, provider: RuntimeStoreProvider, args: argparse.Namespace) -> None:
    if not args.schedule_id.strip() or len(args.schedule_id) > 160 or any(ord(char) < 32 for char in args.schedule_id):
        raise ValueError("Scheduled cleanup requires a stable source ID")
    if args.alert_after is not None and not 1 <= args.alert_after <= 1000:
        raise ValueError("Scheduled alert threshold must be between 1 and 1000")
    if not math.isfinite(args.retention) or args.retention < 0:
        raise ValueError("Retention must be a finite nonnegative duration")
    queue, effects = provider.queue(), provider.effects()
    lock_name = hashlib.sha256(args.schedule_id.encode("utf-8")).hexdigest()
    while True:
        slot = f"interval-{args.every}-{int(time.time() / args.every)}"
        operation_id = _json(["scheduled-gc", args.schedule_id, slot])
        try:
            with FileLock(state_dir / f"gc-{lock_name}.lock", timeout=0):
                try:
                    result = effects.execute(
                        operation_id, {"retention": args.retention},
                        lambda _: asdict(collect_runtime(state_dir, retention_seconds=args.retention, stores=provider)),
                    )
                except IndeterminateEffect:
                    result = {"status": "unknown", "source_id": args.schedule_id, "run": slot}
                    outcome = "unknown"
                else:
                    outcome = "produced" if any(result.values()) else "no_output"
                queue.record_scheduled_result(args.schedule_id, slot, outcome, alert_after=args.alert_after)
                print(json.dumps(result, ensure_ascii=False), flush=True)
        except Timeout:
            pass
        if args.scheduled_once:
            return
        time.sleep(args.every)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage DeepHeart versions, recipe exchange and workspace retention")
    parser.add_argument("--state-dir", type=Path, required=True)
    configure(parser)
    args = parser.parse_args(argv)
    return run(args, args.state_dir)


if __name__ == "__main__":
    raise SystemExit(main())
