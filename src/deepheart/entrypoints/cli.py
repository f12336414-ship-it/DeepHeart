"""Local command-line entry point for the coding relay."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sqlite3
import sys
import traceback
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from threading import Event, Lock, Thread, current_thread, main_thread
from uuid import uuid4

from filelock import Timeout

from deepheart.capabilities.browser import attended, browser
from deepheart.capabilities.documents import document_view
from deepheart.memory import memory_admin
from deepheart.capabilities.coding.runner import ToolBlockedError, ToolExecutionError, ToolRunner
from deepheart.runtime.errors import LeaseLost, RelayError
from deepheart.runtime.models.client import configured_model
from deepheart.runtime.models.model_router import ASSISTANCE_MODEL_ROLES, CODING_MODEL_ROLES, BudgetLimit, ModelUnavailable, model_selection
from deepheart.runtime.risk_policy import ApprovalNeeded
from deepheart.runtime.sandbox import LinuxSandbox
from deepheart.runtime.state import relay_thread
from deepheart.runtime.storage.store import EffectNotStarted, IndeterminateEffect, submission_digest
from deepheart.runtime.workspace import WorkspaceError
from deepheart.scheduling.scheduler import TaskConflict, queue_for, queued_task
from deepheart.workflows.engine import RelayEngine, validate_submission_models
from deepheart.workflows.planning import BatchPlan, apply_control_request, enqueue_batch, resolve_request
from deepheart.workflows.runtime_stores import RuntimeStoreProvider, SQLiteRuntimeStores
from deepheart.workflows.worker import CodingWorker, submit_publication_approval
from . import lifecycle_admin, operator_actions, skillify
from .channels import LocalChannels
from .triggers import ExternalEvent, IntervalEvent, record_idle_trigger, submit_triggered_coding


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deepheart")
    parser.add_argument(
        "--state-dir", type=Path, default=Path.home() / ".deepheart",
        help="private directory for task state, artifacts and workspaces",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("preflight", help="check the shared Linux isolation requirements")
    start = commands.add_parser("start", help="start a fresh coding relay from the repository HEAD")
    _coding_arguments(start)
    start.add_argument("--hops", type=int, help="pause after this many hops")
    assist = commands.add_parser("assist", help="start an independent read-only analysis relay")
    assist.add_argument("--request", required=True, help="question or read-only task")
    assist.add_argument("--input", type=Path, action="append", default=[], help="authorized file, repeat to add more")
    assist.add_argument("--documents", type=Path, help="authorized local document or directory to snapshot and search")
    assist.add_argument("--memory-repo", type=Path, help="authorize the read-only relay to consult this project's memory")
    assist.add_argument("--task-id", help="stable caller-supplied task ID")
    assist.add_argument("--max-hops", type=int, default=6)
    assist.add_argument("--hops", type=int, help="pause after this many hops")
    _model_argument(assist)
    submit_assist = commands.add_parser("submit-assist", help="queue a read-only task")
    submit_assist.add_argument("--request", required=True)
    submit_assist.add_argument("--input", type=Path, action="append", default=[])
    submit_assist.add_argument("--documents", type=Path, help="authorized local document or directory to snapshot and search")
    submit_assist.add_argument("--memory-repo", type=Path)
    submit_assist.add_argument("--task-id")
    submit_assist.add_argument("--max-hops", type=int, default=6)
    submit_assist.add_argument("--priority", type=int, choices=range(4), default=1)
    _model_argument(submit_assist)
    request = commands.add_parser("request", help="route a natural-language task within the supplied capabilities")
    request.add_argument("--request", required=True)
    request.add_argument("--task-id")
    request.add_argument("--input", type=Path, action="append", default=[])
    request.add_argument("--repo", type=Path, help="allow coding in this repository when paired with --test")
    request.add_argument("--max-hops", type=int, default=6)
    request.add_argument("--enqueue", action="store_true", help="split the request into a queued task DAG")
    request.add_argument("--batch-id", help="stable ID for a queued plan")
    request.add_argument("--priority", type=int, choices=range(4), default=1)
    request.add_argument("--control-task", action="append", default=[], help="allow the natural-language request to control this task")
    request.add_argument("--operation-id", help="stable replay key for a natural-language control request")
    source = request.add_mutually_exclusive_group()
    source.add_argument("--url", help="authorize research of this one source before analysis")
    source.add_argument("--attended-deepseek", action="store_true", help="authorize an attended DeepSeek browser handoff")
    attended_mode = request.add_mutually_exclusive_group()
    attended_mode.add_argument("--login-only", action="store_true", help="only collect your sign-in statement with --attended-deepseek")
    attended_mode.add_argument("--chat-check", action="store_true", help="send one fixed DeepSeek test prompt and capture its reply after sign-in")
    request.add_argument("--allow-loopback", action="store_true", help="permit an explicit local HTTP fixture")
    _model_argument(request)
    request.add_argument("--test", nargs=argparse.REMAINDER, help="coding task test executable and argv (put last)")

    batch = commands.add_parser("submit-batch", help="queue an explicit JSON task plan")
    batch.add_argument("--plan", type=Path, required=True)
    batch.add_argument("--batch-id")
    batch.add_argument("--input", type=Path, action="append", default=[])
    batch.add_argument("--repo", type=Path)
    batch.add_argument("--max-hops", type=int, default=6)
    batch.add_argument("--priority", type=int, choices=range(4), default=1)
    _model_argument(batch)
    batch.add_argument("--test", nargs=argparse.REMAINDER, help="coding task test executable and argv (put last)")
    batch_status = commands.add_parser("batch-status", help="show the result of a task DAG")
    batch_status.add_argument("batch_id")
    submit = commands.add_parser("submit", help="queue a coding task and return its ID")
    _coding_arguments(submit)
    submit.add_argument("--priority", type=int, choices=range(4), default=1, help="queue priority P0–P3")
    submit.add_argument("--publish-remote", help="authorize automatic publication to this exact remote")
    submit.add_argument("--publish-branch", help="authorize automatic publication to this exact branch")
    submit.add_argument("--require-publish-approval", action="store_true", help="pause for approval of the reviewed update")
    trigger = commands.add_parser("trigger", help="enqueue an event or externally scheduled coding task")
    _coding_arguments(trigger, task_identity=False, required=False)
    trigger.add_argument("--source-id", required=True)
    event = trigger.add_mutually_exclusive_group(required=True)
    event.add_argument("--dedup-key", help="stable externally supplied event key")
    event.add_argument("--every", type=int, help="deduplication interval in seconds for an external timer")
    trigger.add_argument("--overlap", choices=("skip", "replace", "queue_one"), default="skip")
    trigger.add_argument("--priority", type=int, choices=range(4), default=3)
    trigger.add_argument("--idle", action="store_true", help="record that the source polled and found no work")
    trigger.add_argument("--alert-after", type=int, help="emit one local reminder per idle streak (default 3)")

    worker = commands.add_parser("worker", help="run the coding worker in the foreground")
    worker.add_argument("--once", action="store_true", help="process at most one task and exit")
    worker.add_argument("--pool", choices=("code", "light", "browser"), default="code", help="select a worker pool")
    worker.add_argument("--concurrency", type=int, default=None, help="concurrent worker threads (default: 3 for light pool, 1 otherwise)")
    worker.add_argument("--worker-id", default=f"{socket.gethostname()}:{os.getpid()}")
    steer = commands.add_parser("steer", help="provide a revised direction for a queued or running task")
    steer.add_argument("task_id")
    steer.add_argument("--instruction", required=True)
    cancel = commands.add_parser("cancel", help="cancel a queued or running task")
    cancel.add_argument("task_id")

    resume = commands.add_parser("resume", help="resume a persisted relay")
    resume.add_argument("task_id")
    resume.add_argument("--hops", type=int, help="pause a direct relay after this many additional hops")
    resume.add_argument("--pause-version", type=int, help="resume a specific queue pause")
    approve = commands.add_parser("approve", help="approve an exact action and pause version")
    approve.add_argument("task_id")
    approve.add_argument("--pause-version", required=True, type=int)
    approve.add_argument("--action-sha256", required=True)
    browser_continue = commands.add_parser("browser-continue", help="resume an authorized queued browser handoff")
    browser_continue.add_argument("task_id")
    browser_continue.add_argument("--pause-version", required=True, type=int)
    browser_continue.add_argument("--browser-version", required=True, type=int)
    continuation = browser_continue.add_mutually_exclusive_group(required=True)
    continuation.add_argument("--skip-interaction", action="store_true")
    continuation.add_argument("--field", action="append", default=[], metavar="NAME=VALUE")
    status = commands.add_parser("status", help="show a task and its completed hops as JSON")
    status.add_argument("task_id")
    events = commands.add_parser("events", help="read or follow durable queue events after a saved cursor")
    events.add_argument("--after", type=int, default=0)
    events.add_argument("--task-id")
    events.add_argument("--limit", type=int, default=100)
    events.add_argument("--follow", action="store_true", help="emit JSON Lines until interrupted")
    export = commands.add_parser("export", help="write a successful task's approved patch")
    export.add_argument("task_id")
    export.add_argument("--output", required=True, type=Path, help="new file to create")
    publish = commands.add_parser("publish", help="publish an approved Git tree to an explicit destination")
    publish.add_argument("task_id")
    publish.add_argument("--remote", required=True, help="absolute bare Git repository path or HTTPS URL")
    publish.add_argument("--branch", required=True, help="existing destination branch at the source commit")
    memory_admin.configure(commands.add_parser("memory", help="manage scoped memory and verified rules"))
    lifecycle_admin.configure(commands.add_parser("bot", help="manage bot versions, recipes and workspace retention"))
    skillify.configure(commands.add_parser(
        "skillify", aliases=["/skillify"], help="draft a documentation skill for operator review",
    ))
    operator_actions.configure(commands.add_parser("operator", help="operate a signed-in account interactively"))
    browser.configure(commands.add_parser("web", help="run scoped browser research and operator handoffs"))
    document_view.configure(commands.add_parser("document", help="open authorized document snapshots"))
    from . import notify
    notify.configure(commands.add_parser("notify", help="manage notification subscriptions and delivery"))
    ui = commands.add_parser("ui", help="start the local Grok-Bot-style web control console")
    ui.add_argument("--host", default="127.0.0.1", help="listen host (default: 127.0.0.1)")
    ui.add_argument("--port", type=int, default=8765, help="listen port (default: 8765)")
    ui.add_argument("--cors-dev", action="store_true", help="allow Vite dev origin (localhost:5173)")
    ui.add_argument("--open", action="store_true", help="open the control console in the default browser")
    return parser


def _coding_arguments(command: argparse.ArgumentParser, *, task_identity: bool = True, required: bool = True) -> None:
    command.add_argument("--repo", required=required, type=Path, help="source Git working tree")
    command.add_argument("--request", required=required, help="coding task")
    if task_identity:
        command.add_argument("--task-id", help="stable caller-supplied task ID")
    command.add_argument("--max-hops", type=int, default=6, help="maximum coder and reviewer hops")
    command.add_argument("--follow-up", help="read-only follow-up to run after approval")
    _model_argument(command)
    command.add_argument("--test", required=required, nargs=argparse.REMAINDER, help="test executable and argv (put last)")


def _model_argument(command: argparse.ArgumentParser) -> None:
    command.add_argument("--model", action="append", default=[], metavar="ROLE=ID",
                         help="use a configured model ID for this role (repeat per role)")


def _model_options(values: Sequence[str]) -> dict[str, dict[str, str]]:
    overrides = {}
    for value in values:
        role, equals, model_id = value.partition("=")
        if not equals or role in overrides:
            raise RelayError("Use --model ROLE=ID once per role")
        overrides[role] = model_id
    return model_selection(overrides, CODING_MODEL_ROLES | ASSISTANCE_MODEL_ROLES)


def _print(report: dict) -> None:
    print(json.dumps(report, indent=2), flush=True)


def _print_batch(batch_id, tasks) -> None:
    statuses = {task.status for task in tasks}
    if statuses & {"queued", "running", "paused"}:
        status = "pending"
    elif statuses == {"completed"} and all(task.result.get("status") != "partial" for task in tasks):
        status = "completed"
    else:
        status = "partial" if "completed" in statuses else "failed"
    _print({"batch_id": batch_id, "status": status, "tasks": [asdict(task) for task in tasks]})


def _default_worker_concurrency(pool: str, explicit: int | None = None) -> int:
    if explicit is not None:
        return max(1, min(4, explicit))
    if pool == "light":
        raw = os.getenv("DEEPHEART_LIGHT_CONCURRENCY", "3").strip()
        try:
            return max(1, min(4, int(raw)))
        except ValueError:
            return 3
    return 1


def _run_worker(
    worker: CodingWorker,
    once: bool,
    *,
    concurrency: int = 1,
    worker_factory: Callable[[int], CodingWorker] | None = None,
) -> int:
    shutdown = Event()
    exit_status = 0
    previous = {}
    print_lock = Lock()

    def request_shutdown(number, _frame):
        nonlocal exit_status
        if number == signal.SIGINT:
            exit_status = 130
        shutdown.set()

    def _run_loop(instance: CodingWorker) -> int:
        while not shutdown.is_set():
            try:
                task = instance.run_once(shutdown=shutdown)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                if once:
                    return 1
                shutdown.wait(1.0)
                continue
            if task is not None:
                with print_lock:
                    _print(asdict(task))
            if once and not shutdown.is_set():
                if task is None:
                    with print_lock:
                        _print({"status": "idle"})
                return int(task is not None and task.status in {"paused", "failed"})
            if task is None:
                shutdown.wait(0.4)
        return 0

    if current_thread() is main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, request_shutdown)
    extra_workers: list[CodingWorker] = []
    try:
        if once or concurrency <= 1 or worker_factory is None:
            loop_code = _run_loop(worker)
            return exit_status if exit_status else loop_code
        workers = [worker]
        for idx in range(1, concurrency):
            extra = worker_factory(idx)
            extra_workers.append(extra)
            workers.append(extra)
        threads = [
            Thread(target=_run_loop, args=(inst,), name=f"deepheart-worker-{inst.pool}-{i}", daemon=True)
            for i, inst in enumerate(workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return exit_status
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        for inst in [worker, *extra_workers]:
            inst.mark_stopped()


def main(
    argv: Sequence[str] | None = None,
    *,
    runner_factory: Callable[[Path], ToolRunner] = ToolRunner.from_environment,
    assistant_model_factory: Callable = configured_model,
    stores: RuntimeStoreProvider | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "preflight":
            bwrap = Path(os.getenv("DEEPHEART_BWRAP_BIN", "/usr/bin/bwrap"))
            LinuxSandbox(bwrap=bwrap).preflight()
            _print({"status": "ok", "bubblewrap": str(bwrap), "cgroup": "v2"})
            return 0

        state_dir = args.state_dir.resolve()
        if args.command == "operator":
            return operator_actions.run(args, state_dir)
        if args.command == "notify":
            from . import notify
            return notify.run(args, state_dir)
        make_runner = lambda: runner_factory(state_dir / "runner")
        provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
        if args.command in {"skillify", "/skillify"}:
            _print(skillify.draft(args, state_dir, stores=provider))
            return 0
        if args.command == "ui":
            from threading import Timer
            import webbrowser
            import uvicorn
            from .web.app import create_app

            app = create_app(state_dir, stores=provider, cors_dev=args.cors_dev)
            if args.open:
                open_host = "127.0.0.1" if args.host in {"0.0.0.0", "::", ""} else args.host
                Timer(0.5, lambda: webbrowser.open(f"http://{open_host}:{args.port}")).start()
            # Give open event streams a bounded drain time when the service restarts.
            uvicorn.run(app, host=args.host, port=args.port, timeout_graceful_shutdown=10)
            return 0
        engine = RelayEngine(state_dir, make_runner, assistant_model_factory=assistant_model_factory, stores=provider)
        channels = LocalChannels(state_dir, stores=provider)
        models = _model_options(getattr(args, "model", ()))
        if args.command == "memory":
            return memory_admin.run(args, state_dir, stores=provider)
        if args.command == "bot":
            return lifecycle_admin.run(args, state_dir, stores=provider)
        if args.command == "batch-status":
            _print_batch(args.batch_id, queue_for(state_dir, stores=provider).batch(args.batch_id))
            return 0
        if args.command == "browser-continue":
            continued = channels.continue_browser(
                args.task_id, pause_version=args.pause_version, browser_version=args.browser_version,
                fields=browser._fields(args.field), skip_interaction=args.skip_interaction,
            )
            _print(asdict(continued))
            return 0
        if args.command == "request" and args.login_only and not args.attended_deepseek:
            raise RelayError("--login-only requires --attended-deepseek")
        if args.command == "request" and args.chat_check and not args.attended_deepseek:
            raise RelayError("--chat-check requires --attended-deepseek")
        if args.command == "request" and (args.url is not None or args.attended_deepseek):
            if args.enqueue or args.repo is not None or args.test or args.input or args.batch_id or args.control_task or args.operation_id:
                raise RelayError("Browser research can only use the one explicitly authorized URL")
            submitted = channels.submit_browser(
                browser.DEEPSEEK_RESEARCH_URL if args.attended_deepseek else args.url,
                args.request, task_id=args.task_id, attended=args.attended_deepseek, login_only=args.login_only,
                chat_check=args.chat_check,
                allow_loopback=args.allow_loopback, max_hops=args.max_hops, priority=args.priority,
                **models,
            )
            _print(asdict(submitted))
            return 0
        if args.command == "request" and args.allow_loopback:
            raise RelayError("Loopback access requires an explicit browser URL")
        if args.command == "request" and args.control_task:
            if args.enqueue or args.repo is not None or args.test or args.input or args.task_id or args.batch_id or models:
                raise RelayError("A natural-language control request can only use explicitly visible task IDs")
            _print(apply_control_request(
                channels, args.request, args.control_task,
                operation_id=args.operation_id, model_factory=assistant_model_factory,
            ))
            return 0
        if args.command == "request":
            if bool(args.repo) != bool(args.test):
                raise RelayError("Coding authority requires both --repo and an explicit --test command")
            if args.batch_id and not args.enqueue:
                raise RelayError("A batch ID requires --enqueue")
            stable_id = f"request-{submission_digest(args.operation_id)[:32]}" if args.operation_id else None
            if models:
                validate_submission_models(state_dir, models, stores=provider)
            authority = {
                "repository": str(args.repo.absolute()) if args.repo else None,
                "test": args.test or [], "inputs": [str(path.absolute()) for path in args.input],
                "batch": args.enqueue, "batch_id": args.batch_id, "task_id": args.task_id,
                "priority": args.priority, "max_hops": args.max_hops,
                **({"new_task_only": True} if models else {}),
            }
            role_options = frozenset({"coder", "analyst"} if args.repo else {"analyst"})
            decision = resolve_request(
                channels, args.request, allowed_roles=role_options, authority=authority,
                operation_id=args.operation_id or args.batch_id or args.task_id,
                model_factory=assistant_model_factory,
            )
            if isinstance(decision, dict):
                _print(decision)
                return 0
            if args.enqueue:
                batch_id, jobs = enqueue_batch(
                    state_dir, decision.plan, batch_id=args.batch_id or stable_id, repo=args.repo,
                    test_command=args.test or (), inputs=args.input, max_hops=args.max_hops,
                    priority=args.priority, stores=provider, **models,
                )
                _print_batch(batch_id, jobs)
            else:
                options = {"task_id": args.task_id or stable_id, "priority": args.priority, "max_hops": args.max_hops, **models}
                if decision.role == "coder":
                    task = channels.submit_coding(args.repo, args.request, args.test, **options)
                else:
                    task = channels.submit_readonly(args.request, args.input, memory_repo=args.repo, choose_tool=True, **options)
                _print(asdict(task))
            return 0
        if args.command == "events":
            if args.follow:
                for event in channels.watch(args.after, task_id=args.task_id):
                    print(json.dumps(asdict(event)), flush=True)
            else:
                page = channels.events(args.after, task_id=args.task_id, limit=args.limit)
                _print({"events": [asdict(event) for event in page], "next_cursor": page[-1].cursor if page else args.after})
            return 0
        if args.command == "submit-assist":
            submitted = channels.submit_readonly(
                args.request, args.input, task_id=args.task_id, max_hops=args.max_hops,
                priority=args.priority, memory_repo=args.memory_repo, documents=args.documents,
                **models,
            )
            _print(asdict(submitted))
            return 0
        if args.command == "submit-batch":
            if bool(args.repo) != bool(args.test):
                raise RelayError("Coding authority requires both --repo and an explicit --test command")
            batch_id = args.batch_id or uuid4().hex
            with args.plan.open("rb") as manifest:
                data = manifest.read(256 * 1024 + 1)
            if len(data) > 256 * 1024:
                raise RelayError("Task plan exceeds 256 KiB")
            plan = BatchPlan.model_validate_json(data)
            batch_id, jobs = enqueue_batch(
                state_dir, plan, batch_id=batch_id, repo=args.repo, test_command=args.test or (),
                inputs=args.input, max_hops=args.max_hops, priority=args.priority, stores=provider, **models,
            )
            _print_batch(batch_id, jobs)
            return 0
        if args.command == "web":
            if args.web_command == "confirm-login":
                event = channels.queue.confirm_attended_login(args.task_id, pause_version=args.pause_version)
                _print(asdict(event))
                return 0
            if args.web_command == "handoff-extension":
                _print({"output": str(attended.export_extension(args.output))})
                return 0
            if args.web_command == "handoff":
                if args.browser_executable is not None and not args.open:
                    raise RelayError("--browser-executable requires --open")
                status = attended.serve_handoff(
                    state_dir, provider, args.task_id, args.pause_version, args.timeout,
                    lambda value: print(json.dumps(value), flush=True),
                    browser_executable=browser.browser_path(args.browser_executable) if args.open else None,
                )
                _print({"task_id": args.task_id, "status": status})
                return int(status not in {"handed_back", "login_confirmed", "chat_confirmed"})
            return browser.run(args, state_dir)
        if args.command == "document":
            return document_view.run(args, state_dir, stores=provider)
        if args.command == "submit":
            task = channels.submit_coding(
                args.repo, args.request, args.test,
                task_id=args.task_id, priority=args.priority, max_hops=args.max_hops,
                follow_up=args.follow_up, publish_remote=args.publish_remote, publish_branch=args.publish_branch,
                require_publish_approval=args.require_publish_approval,
                **models,
            )
            _print(asdict(task))
            return 0
        if args.command == "trigger":
            source = ExternalEvent(args.dedup_key) if args.dedup_key is not None else IntervalEvent(args.every)
            if args.idle:
                if args.repo is not None or args.request is not None or args.test is not None or args.follow_up is not None or models:
                    raise RelayError("An idle poll cannot also submit coding work")
                receipt = record_idle_trigger(state_dir, args.source_id, source, alert_after=args.alert_after, stores=provider)
            else:
                if args.repo is None or not args.request or not args.test:
                    raise RelayError("A triggered coding task needs --repo, --request and --test")
                receipt = submit_triggered_coding(
                    state_dir, args.source_id, source, args.overlap, repo=args.repo, request=args.request,
                    test_command=args.test, priority=args.priority, max_hops=args.max_hops, follow_up=args.follow_up,
                    alert_after=args.alert_after, stores=provider, **models,
                )
            _print(asdict(receipt))
            return 0
        if args.command == "worker":
            concurrency = _default_worker_concurrency(args.pool, args.concurrency)
            worker = CodingWorker(state_dir, args.worker_id, make_runner, assistant_model_factory, pool=args.pool, stores=provider)
            return _run_worker(
                worker,
                args.once,
                concurrency=concurrency,
                worker_factory=lambda idx: CodingWorker(
                    state_dir,
                    f"{args.worker_id}-t{idx}",
                    make_runner,
                    assistant_model_factory,
                    pool=args.pool,
                    stores=provider,
                    sweep_background=False,
                ),
            )
        if args.command in {"steer", "cancel"}:
            if args.command == "cancel":
                _print(asdict(channels.cancel(args.task_id)))
            else:
                control = channels.steer(args.task_id, args.instruction)
                _print({"task_id": args.task_id, **asdict(control)})
            return 0
        if args.command == "approve":
            task = channels.approve(args.task_id, pause_version=args.pause_version, action_sha256=args.action_sha256)
            _print(asdict(task))
            return 0
        if args.task_id and args.task_id.startswith("queue:"):
            raise RelayError("The queue: task ID prefix is reserved")
        queued = queued_task(state_dir, args.task_id, stores=provider) if args.task_id and args.command != "start" else None
        if args.command == "start":
            report = engine.start(
                args.repo, args.request, args.test, task_id=args.task_id,
                max_hops=args.max_hops, hops=args.hops,
                follow_up=args.follow_up,
                **models,
            )
        elif args.command == "assist":
            report = engine.start_assistance(
                args.request, args.input, task_id=args.task_id, max_hops=args.max_hops, hops=args.hops,
                memory_repo=args.memory_repo, documents=args.documents,
                **models,
            )
        elif args.command == "resume":
            if queued is not None:
                if args.hops is not None:
                    raise RelayError("The hop pause option is available for direct relays")
                task = channels.resume(args.task_id, pause_version=args.pause_version)
                _print(asdict(task))
                return 0
            if args.pause_version is not None:
                raise RelayError("The pause version option is available for queued relays")
            report = engine.resume(args.task_id, hops=args.hops)
        elif args.command == "status":
            if queued is not None:
                queue = queue_for(state_dir, stores=provider)
                result = asdict(queued)
                delivery = queue.delivery(args.task_id)
                if delivery is not None:
                    result["reserved_publication"] = delivery
                if isinstance(queued.payload, dict) and queued.payload.get("attended"):
                    confirmation = queue.login_confirmation(args.task_id)
                    opened = queue.attended_opened(args.task_id)
                    if confirmation is not None:
                        result["browser_login_confirmation"] = asdict(confirmation)
                    if opened is not None:
                        result["browser_opened"] = asdict(opened)
                _print(result)
                return 0
            report = engine.status(args.task_id)
        else:
            if queued is not None and queued.status != "completed":
                raise RelayError(f"Task {args.task_id!r} has no approved patch")
            thread = args.task_id if queued is None else relay_thread(args.task_id)
            if args.command == "publish":
                try:
                    published = engine.publish(thread, args.remote, args.branch)
                except ApprovalNeeded as exc:
                    approval_task = submit_publication_approval(state_dir, exc.approval, stores=provider)
                    _print({"task_id": approval_task.task_id, "source_task": args.task_id, "status": approval_task.status})
                else:
                    _print({**published, "task_id": args.task_id})
                return 0
            patch = engine.approved_patch(thread)
            with args.output.open("xb") as output:
                output.write(patch)
            _print({"task_id": args.task_id, "output": str(args.output.resolve())})
            return 0
    except KeyboardInterrupt:
        return 130
    except Timeout:
        print("deepheart: This task is already running in another process.", file=sys.stderr)
        return 1
    except (
        RelayError, ToolBlockedError, ToolExecutionError, WorkspaceError, EffectNotStarted, IndeterminateEffect,
        BudgetLimit, ModelUnavailable, LeaseLost, TaskConflict, sqlite3.Error, KeyError, ValueError, OSError,
    ) as exc:
        print(f"deepheart: {exc}", file=sys.stderr)
        return 1

    _print(report)
    return int(args.command != "status" and report["status"] in {"blocked", "failed", "partial"})
