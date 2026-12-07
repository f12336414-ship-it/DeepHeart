"""Connect queue leases and controls to the durable coding relay."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

from filelock import Timeout

from deepheart.bots.lifecycle.performance import enqueue_reflection
from deepheart.capabilities.browser.browser import BrowserJobNotFound, BrowserService
from deepheart.capabilities.coding.publication import publication_destination
from deepheart.capabilities.coding.runner import ToolBlockedError, ToolExecutionError, ToolRunner
from deepheart.memory.memory_harvest import harvest_finalized_coding
from deepheart.runtime.acp import AcpQuotaError, AcpTurnTimeout
from deepheart.runtime.contracts import authentication_needed
from deepheart.runtime.errors import LeaseLost, RelayCancelled, RelayError, TaskNotFound
from deepheart.runtime.models.model_router import CODING_MODEL_ROLES, BudgetLimit, ModelUnavailable, model_selection
from deepheart.runtime.risk_policy import ApprovalNeeded, PublicationApproval, RiskDenied, publication_approval
from deepheart.runtime.state import private_state_directory, relay_thread, task_lock
from deepheart.runtime.storage.store import ArtifactLimit, EffectConflict, EffectNotStarted, IndeterminateEffect, _json, submission_digest
from deepheart.runtime.workspace import WorkspaceError, repository_head, repository_root
from deepheart.scheduling.scheduler import DeliveryCancelled, Task, TaskConflict, TaskControl, TaskLease, TaskQueue, TaskSteered, queue_for
from deepheart.scheduling.task_ownership import task_binding
from .engine import RelayEngine, RelayReport, validate_submission_models
from .reflection import observe_relay_result, recover_reflection_submissions
from .runtime_stores import RuntimeStoreExtensions, RuntimeStoreProvider, SQLiteRuntimeStores

_LEASE_SECONDS = 30
_HEARTBEAT_SECONDS = 5
_CONTROL_SECONDS = 0.2
_SHUTDOWN_GRACE_SECONDS = 15.0
_WATCHDOG_SQL_RETRIES = 3


def submit_publication_approval(
    state_dir: Path, approval: PublicationApproval, *, stores: RuntimeStoreProvider | None = None,
) -> Task:
    action = approval.action
    destination = {"remote": action["remote"], "branch": action["branch"]}
    payload = {"kind": "git_publication", "source_thread": action["source_thread"], "tree": action["tree"],
               "base_commit": action["base_commit"], "publication": destination}
    base_id = "publish-" + hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()[:40]
    with task_lock(state_dir, action["source_thread"]):
        queue = queue_for(state_dir, stores=stores)
        task_id = base_id
        attempt = 1
        while True:
            try:
                existing = queue.get(task_id)
            except KeyError:
                break
            if existing.status not in {"cancelled", "failed"}:
                break
            task_id = f"{base_id}-r{attempt}"
            attempt += 1
        return queue.submit(payload, task_id=task_id, priority=0, pool="code",
                            resource_key="git-publication:" + action["remote"])


def submit_coding_task(
    state_dir: Path,
    repo: Path,
    request: str,
    test_command: Sequence[str],
    *,
    task_id: str | None,
    priority: int,
    max_hops: int,
    follow_up: str | None = None,
    publish_remote: str | None = None,
    publish_branch: str | None = None,
    require_publish_approval: bool = False,
    model_overrides: Mapping[str, str] | None = None,
    stores: RuntimeStoreProvider | None = None,
) -> Task:
    selection = model_selection(model_overrides, CODING_MODEL_ROLES)
    original = {
        "repo": str(repo.absolute()), "request": request, "test_command": list(test_command),
        "priority": priority, "max_hops": max_hops, "follow_up": follow_up,
        "publish_remote": publish_remote, "publish_branch": publish_branch,
        "require_publish_approval": require_publish_approval,
        **selection,
    }
    digest = submission_digest(original)
    task_id = task_id if task_id is not None else uuid4().hex
    provider = stores if stores is not None else SQLiteRuntimeStores(state_dir)
    if not provider.has_queue() and state_dir.resolve().is_relative_to(repository_root(repo).resolve()):
        raise WorkspaceError("The DeepHeart state directory must be outside the source repository")
    with task_lock(state_dir, task_id):
        queue = queue_for(state_dir, stores=provider)
        try:
            existing = queue.get(task_id)
        except KeyError:
            existing = None
        if existing is not None:
            accepted = existing.payload.get("submitted_sha256")
            if accepted == digest or (accepted is None and _legacy_coding_request(existing) == original):
                return existing
            raise TaskConflict("This task ID already belongs to a different submission")
        try:
            RelayEngine(state_dir, stores=provider).status(task_id)
        except TaskNotFound:
            validate_submission_models(state_dir, selection, stores=provider)
            payload = coding_payload(
                state_dir, repo, request, test_command, max_hops=max_hops, follow_up=follow_up,
                publish_remote=publish_remote, publish_branch=publish_branch,
                require_publish_approval=require_publish_approval,
            )
            payload["submitted_sha256"] = digest
            payload.update(selection)
            return queue.submit(
                payload, task_id=task_id, priority=priority, pool="code", resource_key=payload["repo"]
            )
        raise RelayError(f"Task {task_id!r} already exists as a direct relay")


def _legacy_coding_request(task: Task) -> dict | None:
    payload = task.payload
    if task.pool != "code" or not isinstance(payload, dict):
        return None
    fields = {"repo", "base_commit", "test_command", "request", "max_hops"}
    if not fields <= payload.keys() or payload.keys() - fields - {"follow_up", "publication", "require_publish_approval"}:
        return None
    target = payload.get("publication", {})
    return {
        "repo": payload["repo"], "request": payload["request"], "test_command": payload["test_command"],
        "priority": task.priority, "max_hops": payload["max_hops"], "follow_up": payload.get("follow_up"),
        "publish_remote": target.get("remote"), "publish_branch": target.get("branch"),
        "require_publish_approval": payload.get("require_publish_approval", False),
    }


def coding_payload(
    state_dir: Path,
    repo: Path,
    request: str,
    test_command: Sequence[str],
    *,
    max_hops: int,
    follow_up: str | None = None,
    publish_remote: str | None = None,
    publish_branch: str | None = None,
    require_publish_approval: bool = False,
) -> dict:
    repo = repository_root(repo)
    if state_dir.resolve().is_relative_to(repo.resolve()):
        raise WorkspaceError("The DeepHeart state directory must be outside the source repository")
    if not request.strip() or not test_command or not test_command[0] or max_hops < 1:
        raise RelayError("A user request, explicit test command and positive hop limit are required")
    if (publish_remote is None) != (publish_branch is None):
        raise RelayError("Automatic publication requires both an explicit remote and branch")
    if require_publish_approval and publish_remote is None:
        raise RelayError("Publication approval requires an explicit destination")
    base = repository_head(repo)
    payload = {
        "repo": str(repo),
        "base_commit": base,
        "request": request,
        "test_command": list(test_command),
        "max_hops": max_hops,
    }
    if follow_up is not None:
        payload["follow_up"] = follow_up
    if publish_remote is not None and publish_branch is not None:
        payload["publication"] = publication_destination(publish_remote, publish_branch)
        payload["require_publish_approval"] = require_publish_approval
    return payload


class CodingWorker:
    def __init__(
        self, state_dir: Path, worker_id: str, runner_factory: Callable[[], ToolRunner],
        assistant_model_factory: Callable | None = None, *, pool: str = "code", stores: RuntimeStoreProvider | None = None,
        browser_factory: Callable[[], BrowserService] | None = None, sweep_background: bool = True,
    ):
        self.state_dir = state_dir
        self._stores = stores if stores is not None else SQLiteRuntimeStores(state_dir)
        self.queue = queue_for(state_dir, stores=self._stores)
        self.worker_id = worker_id
        self.runner_factory = runner_factory
        self.assistant_model_factory = assistant_model_factory
        self.pool = pool
        self.browser_factory = browser_factory or (lambda: BrowserService.from_environment(self.state_dir))
        self._sweep_background = sweep_background
        self._next_reflection_sweep = 0.0
        self._next_heartbeat_sweep = 0.0
        self._next_probe_sweep = 0.0
        self._next_health_sweep = 0.0
        self._next_pause_sweep = 0.0
        self._next_presence = 0.0

    def mark_stopped(self) -> None:
        self.queue.observe_worker(self.pool, self.worker_id, stopped=True)

    def run_once(self, *, shutdown: Event | None = None) -> Task | None:
        if shutdown is not None and shutdown.is_set():
            return None
        if time.monotonic() >= self._next_presence:
            self.queue.observe_worker(self.pool, self.worker_id)
            self._next_presence = time.monotonic() + _HEARTBEAT_SECONDS
        if self._sweep_background and self.pool == "light" and time.monotonic() >= self._next_reflection_sweep:
            recover_reflection_submissions(self.state_dir, stores=self._stores)
            self._next_reflection_sweep = time.monotonic() + 5
        if self._sweep_background and self.pool == "light" and time.monotonic() >= self._next_heartbeat_sweep:
            self._next_heartbeat_sweep = time.monotonic() + 15
            if (self.state_dir / "muse.sqlite").is_file():
                from deepheart.scheduling.muse_store import MuseStore
                for hb in MuseStore(self.state_dir).claim_due():
                    self.queue.submit(
                        {
                            "kind": "muse_heartbeat",
                            "heartbeat_id": hb["id"],
                            "bot_id": hb["bot_id"],
                            "request": hb["prompt"],
                        },
                        task_id=f"hb-{hb['id']}-{int(time.time() * 1000)}",
                        pool="light",
                        priority=2,
                        resource_key=f"muse-heartbeat:{hb['id']}",
                    )
        if self._sweep_background and self.pool == "light" and time.monotonic() >= self._next_probe_sweep:
            self._next_probe_sweep = time.monotonic() + 20
            if (self.state_dir / "muse.sqlite").is_file():
                from deepheart.workflows.channel_probes import sweep_due_probes
                sweep_due_probes(self.state_dir, stores=self._stores, limit=2)
        if self._sweep_background and self.pool == "light" and time.monotonic() >= self._next_health_sweep:
            self._next_health_sweep = time.monotonic() + 60
            try:
                from deepheart.workflows.bot_health import sweep_bot_health
                sweep_bot_health(self.state_dir, stores=self._stores)
            except Exception:
                pass
        if self._sweep_background and self.pool == "light" and time.monotonic() >= self._next_pause_sweep:
            self._next_pause_sweep = time.monotonic() + 60
            from deepheart.workflows.pause_hygiene import sweep_paused_tasks
            sweep_paused_tasks(self.state_dir, stores=self._stores)
        lease = self.queue.claim(self.worker_id, pool=self.pool, lease_seconds=_LEASE_SECONDS)
        if lease is None:
            return None
        done = Event()
        cancel = Event()
        watchdog = Thread(target=self._watch, args=(lease, done, cancel, shutdown), daemon=True)
        watchdog.start()
        try:
            return self._run(lease, cancel)
        except LeaseLost:
            return self.queue.get(lease.task.task_id)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            try:
                return self.queue.fail(lease, f"{type(exc).__name__}: {exc}")
            except LeaseLost:
                return self.queue.get(lease.task.task_id)
        finally:
            done.set()
            watchdog.join()

    def _watch(self, lease: TaskLease, done: Event, cancel: Event, shutdown: Event | None) -> None:
        next_heartbeat = time.monotonic() + _HEARTBEAT_SECONDS
        shutdown_started: float | None = None
        sql_errors = 0
        while not done.is_set():
            try:
                now = time.monotonic()
                if shutdown is not None and shutdown.is_set():
                    if shutdown_started is None:
                        shutdown_started = now
                    elif now - shutdown_started >= _SHUTDOWN_GRACE_SECONDS:
                        cancel.set()
                        return
                if self.queue.control(lease).cancel_requested:
                    cancel.set()
                    return
                if now >= next_heartbeat:
                    lease = self.queue.heartbeat(lease, lease_seconds=_LEASE_SECONDS)
                    next_heartbeat = time.monotonic() + _HEARTBEAT_SECONDS
                sql_errors = 0
            except LeaseLost:
                cancel.set()
                return
            except sqlite3.OperationalError:
                sql_errors += 1
                if sql_errors >= _WATCHDOG_SQL_RETRIES:
                    cancel.set()
                    return
            except sqlite3.Error:
                cancel.set()
                return
            done.wait(_CONTROL_SECONDS)

    def _run(self, lease: TaskLease, cancel: Event) -> Task:
        def control() -> TaskControl:
            current = self.queue.control(lease)
            if cancel.is_set() and not current.cancel_requested:
                raise LeaseLost("Worker lost its lease monitor")
            return current

        def runner() -> ToolRunner:
            active = self.runner_factory()
            active.set_cancel_event(cancel)
            return active

        task = lease.task
        if (task.payload.get("choose_tool") or task.payload.get("kind") == "connection") and not task.payload.get("tool_call"):
            from .connector_selection import select_tool
            try:
                call = select_tool(self.state_dir, self._stores, task, cancel, self.assistant_model_factory)
                if cancel.is_set():
                    return self.queue.interrupt_planning(lease)
                if task.payload.get("kind") == "connection" and call["tool"] == "conversation":
                    raise ValueError("未选中连接器。")
                lease = self.queue.pin_tool_call(lease, call)
                task = lease.task
            except LeaseLost:
                raise
            except Exception as exc:
                if cancel.is_set():
                    return self.queue.interrupt_planning(lease)
                if isinstance(exc, (BudgetLimit, ModelUnavailable)):
                    return self.queue.fail(lease, str(exc), public_summary="当前模型预算或配置无法选择工具。")
                if isinstance(exc, AcpQuotaError):
                    return self.queue.fail(lease, f"AcpQuotaError: {exc}", public_summary=f"⚠️ {exc}")
                if isinstance(exc, (AcpTurnTimeout, TimeoutError)):
                    return self.queue.fail(lease, str(exc), public_summary="模型未在时限内选好工具，本次没有执行业务操作。请重试。")
                return self.queue.fail(lease, f"未能选择可执行的工具（{type(exc).__name__}），请重试或补充查询目标。")
            if task.cancel_requested:
                return self.queue.fail(lease, "任务已取消。")
        call = task.payload.get("tool_call") or {}
        if "recipient" in call:
            from .specialists import assign_or_propose
            try:
                assigned = assign_or_propose(self.state_dir, self._stores.registry(), self.queue, lease)
                if isinstance(assigned, Task):
                    return assigned
                lease = assigned
                task = lease.task
            except (ValueError, KeyError) as exc:
                return self.queue.fail(lease, str(exc))
            if task.cancel_requested:
                return self.queue.fail(lease, "任务已取消。")
        from .connector_selection import BUILTIN_TOOLS
        declaration = BUILTIN_TOOLS.get(call.get("tool"))
        executor = declaration.executor if declaration else "connection"
        if executor == "clarify":
            return self.queue.pause(lease, {"kind": "clarification", "summary": call["arguments"]["question"],
                                           "bot_id": task.payload.get("bot_id", "analyst")})
        if direct := self._try_direct_conversation_reply(lease, call, executor, control):
            return direct
        if task.payload.get("kind") == "muse_heartbeat":
            from .muse import run_heartbeat_task
            return run_heartbeat_task(self.state_dir, self._stores, self.queue, lease, cancel)
        if task.payload.get("kind") == "bot_event":
            from .muse import run_bot_event_task
            return run_bot_event_task(self.state_dir, self._stores, self.queue, lease, cancel)
        if executor == "muse":
            from .muse import run_muse
            return run_muse(self.state_dir, self._stores, self.queue, lease, cancel)
        if task.payload.get("kind") == "connection" and executor == "discovery":
            from .capability_discovery import run_discovery
            return run_discovery(self.state_dir, self._stores, self.queue, lease, cancel)
        if task.payload.get("kind") == "connection" and executor == "office":
            from .office_documents import OfficeTaskError, office_task
            try:
                return office_task(self.state_dir, self._stores, self.queue, lease, cancel)
            except (LeaseLost, TaskConflict):
                raise
            except OfficeTaskError as exc:
                return self.queue.fail(lease, str(exc), public_summary=str(exc))
            except (BudgetLimit, ModelUnavailable) as exc:
                return self.queue.fail(lease, str(exc), public_summary="当前模型预算或配置无法生成文件，原材料仍在当前对话中。")
            except Exception as exc:
                reason = "这次没有完成文件处理，原材料仍在当前对话中。"
                return self.queue.fail(lease, f"{reason} ({type(exc).__name__})", public_summary=reason)
        if task.payload.get("kind") == "connection":
            from .connections import run_connection
            return run_connection(self.queue, lease, self.state_dir, cancelled=cancel.is_set)
        if task.payload.get("kind") == "git_publication":
            return self._publish_queued_request(lease)
        if task.payload.get("kind") == "reflection":
            return self._reflect(lease, control)
        if task.payload.get("kind") == "skill_recovery":
            return self._recover_skills(lease, cancel, control)
        if task.payload.get("kind") == "browser":
            return self._browse(lease, cancel, control)
        thread = relay_thread(task.task_id)
        engine = RelayEngine(self.state_dir, runner, control, assistant_model_factory=self.assistant_model_factory,
                             stores=self._stores, cancel_event=cancel)
        try:
            while True:
                if control().cancel_requested:
                    raise RelayCancelled("Task was cancelled")
                try:
                    report = self._advance(engine, task, thread)
                except Timeout:
                    # A fenced worker may still be stopping its sandbox.
                    cancel.wait(_CONTROL_SECONDS)
                    continue
                if control().cancel_requested:
                    raise RelayCancelled("Task was cancelled")
                if report["status"] == "paused":
                    continue
                if report["status"] == "blocked":
                    return self.queue.pause(lease, report)
                try:
                    if report["status"] == "failed":
                        if task.payload.get("kind") == "assistance":
                            failed = self.queue.fail(lease, report["summary"], steer_version=report["steer_version"])
                        else:
                            failed = self.queue.fail(lease, report["summary"])
                        if failed.status == "failed":
                            enqueue_reflection(self.state_dir, report, stores=self._stores)
                        return failed
                    return self._deliver(engine, lease, report, thread)
                except Timeout:
                    cancel.wait(_CONTROL_SECONDS)
                    continue
                except TaskSteered:
                    continue
                except DeliveryCancelled:
                    return self.queue.fail(lease, "Task was cancelled before delivery")
        except (RelayError, EffectConflict, WorkspaceError, OSError) as exc:
            return self.queue.fail(lease, str(exc))

    def _try_direct_conversation_reply(
        self, lease: TaskLease, call: dict, executor: str, control: Callable[[], TaskControl],
    ) -> Task | None:
        task = lease.task
        direct_reply = call.get("direct_reply")
        if (
            executor != "conversation"
            or task.payload.get("kind") != "assistance"
            or not isinstance(direct_reply, str)
            or not direct_reply.strip()
            or call.get("arguments")
            or task.payload.get("snapshot_ids")
            or task.payload.get("document_manifest_id")
            or task.payload.get("browser_capture")
            or self.queue.prerequisites(task.task_id)
        ):
            return None
        current_control = control()
        if current_control.cancel_requested:
            raise RelayCancelled("Task was cancelled")
        if current_control.steer_version:
            return None
        from deepheart.bots.skills.skill_catalog import SkillCatalog, approved_skill_for
        from .engine import direct_task_mode

        bot_id = task.payload.get("bot_id", "analyst")
        try:
            card = self._stores.registry().get(bot_id)
        except KeyError:
            return None
        if direct_task_mode(card) != "readonly":
            return None
        thread = relay_thread(task.task_id)
        try:
            if approved_skill_for(SkillCatalog(self.state_dir), self._stores.registry(), thread, card) is not None:
                return None
        except PermissionError:
            return None
        reply = direct_reply.strip()
        report = {
            "task_id": task.task_id,
            "status": "succeeded",
            "next_role": None,
            "trace": [{
                "number": 1,
                "role": bot_id,
                "outcome": "finish",
                "summary": reply,
                "artifact_ids": [],
                "bot_version": card.version,
                "steer_version": 0,
            }],
            "summary": reply,
            "base_commit": "",
            "space_id": None,
            "last_test_returncode": None,
            "approved_tree": None,
            "approved_patch_id": None,
            "steer_version": 0,
            "tool": "conversation",
        }
        return self.queue.finish(lease, report)

    def _deliver(self, engine: RelayEngine, lease: TaskLease, report: RelayReport, thread: str) -> Task:
        task = lease.task
        result = {**report, "task_id": task.task_id}
        if "browser_capture" in task.payload:
            result["browser"] = task.payload["browser_capture"]
        destination = task.payload.get("publication")
        if destination is not None:
            if report["status"] != "succeeded":
                return self.queue.fail(lease, report["summary"])
            published = self._send_publication(engine, lease, report, thread, destination)
            if isinstance(published, Task):
                return published
            result["publication"] = {**published, "task_id": task.task_id}
        useful = None
        if self.queue.trigger_source(task.task_id) is not None and report.get("approved_patch_id"):
            try:
                useful = self._stores.artifacts().size(thread, report["approved_patch_id"]) > 0
            except KeyError:
                pass
        completed = self.queue.finish(lease, result, steer_version=report["steer_version"], useful_output=useful)
        if completed.status == "completed":
            enqueue_reflection(self.state_dir, report, stores=self._stores)
        return completed

    def _send_publication(self, engine: RelayEngine, lease: TaskLease, report: RelayReport, thread: str, destination: dict) -> Task | dict:
        task = lease.task
        manual = task.payload.get("kind") == "git_publication"
        record = {**destination, "tree": report["approved_tree"], "base_commit": report["base_commit"],
                  "steer_version": report["steer_version"]}
        try:
            sealed = self.queue.delivery(task.task_id)
            if sealed is None:
                action = publication_approval(task.task_id, thread, record, force=manual or bool(task.payload.get("require_publish_approval")))
                had_approval = isinstance(task.approval, dict) and task.approval.get("kind") == "action_approval"
                if action.decision == "require_approval" or had_approval:
                    approval = {"kind": "action_approval", "action_sha256": action.digest, "pause_version": task.pause_version}
                    if task.approval != approval:
                        return self.queue.pause(lease, action.pause_detail())
                sealed = {**record, "authorization_sha256": action.digest}
                self.queue.reserve_delivery(lease, sealed, steer_version=0 if manual else report["steer_version"])
            return engine.publish(thread, **destination, lease=lease)
        except ApprovalNeeded as exc:
            self.queue.discard_unstarted_delivery(lease)
            return self.queue.pause(lease, exc.approval.pause_detail())
        except RiskDenied as exc:
            self.queue.discard_unstarted_delivery(lease)
            return self.queue.fail(lease, str(exc))
        except EffectNotStarted as exc:
            self.queue.discard_unstarted_delivery(lease)
            return self.queue.pause(lease, {"publication": record, "summary": str(exc)})
        except (IndeterminateEffect, WorkspaceError) as exc:
            return self.queue.pause(lease, {"publication": sealed or record, "summary": str(exc)})

    def _publish_queued_request(self, lease: TaskLease) -> Task:
        task = lease.task
        payload = task.payload
        thread = payload["source_thread"]
        engine = RelayEngine(self.state_dir, stores=self._stores)
        try:
            if self.queue.control(lease).steer_version:
                return self.queue.fail(lease, "Submit a new publication request to change its approved action")
            report = engine.status(thread)
            if report["approved_tree"] != payload["tree"] or report["base_commit"] != payload["base_commit"]:
                return self.queue.fail(lease, "The reviewed source no longer matches this publication request")
            receipt = self._send_publication(engine, lease, report, thread, payload["publication"])
            if isinstance(receipt, Task):
                return receipt
            return self.queue.finish(lease, {"publication": receipt, "summary": "Published the reviewed Git tree"}, steer_version=0)
        except Timeout:
            return self.queue.pause(lease, {"summary": "The publication source is busy"})
        except (RelayError, TaskConflict, EffectConflict, WorkspaceError, OSError) as exc:
            return self.queue.fail(lease, str(exc))

    def _browse(self, lease: TaskLease, cancel: Event, control: Callable[[], TaskControl]) -> Task:
        task = lease.task
        payload = task.payload
        if ctx := payload.get("chat_context"):
            from deepheart.scheduling.conversations import Conversations
            if ctx["inbound"] != task.task_id or not Conversations(self.state_dir).authorized(task.task_id, payload["bot_id"]):
                return self.queue.fail(lease, "此对话的网页读取授权已变化。")
        if payload.get("attended"):
            if not task.approval:
                if payload.get("chat_check"):
                    instruct = "Use deepheart web handoff --open with this pause version and sign in to DeepSeek. DeepHeart will run the chat check."
                elif payload.get("login_only"):
                    instruct = "Use deepheart web handoff to open DeepSeek. Use deepheart web confirm-login to record your sign-in statement."
                else:
                    instruct = "Use deepheart web handoff with this task's pause version to share selected text."
                return self.queue.pause(lease, {
                    "kind": "browser_attended", "url": payload["url"],
                    "summary": instruct,
                })
            if payload.get("login_only"):
                confirmation = self.queue.login_confirmation(task.task_id, pause_version=task.pause_version)
                opened = self.queue.attended_opened(task.task_id, pause_version=task.pause_version)
                if (
                    confirmation is None or opened is None or task.approval.get("confirmation_cursor") != confirmation.cursor
                    or task.approval.get("opened_cursor") != opened.cursor
                    or opened.cursor >= confirmation.cursor
                ):
                    return self.queue.fail(lease, "The attended login navigation or operator confirmation is missing")
                return self.queue.finish(lease, {**confirmation.body, "confirmation_cursor": confirmation.cursor,
                                                 "opened_cursor": opened.cursor})
            if payload.get("chat_check"):
                return self._complete_chat_check(lease)
            artifact = task.approval["text_artifact"]
            return self._transfer_browser_input(lease, artifact, {
                "task_id": task.task_id, "version": task.pause_version, "url": payload["url"],
                "text_artifact": artifact, "source": "operator_selected_text",
            })
        browser_id = payload["browser_task_id"]
        try:
            service = self.browser_factory()
            service.sandbox.cancel_event = cancel
        except (ToolBlockedError, OSError) as exc:
            return self.queue.pause(lease, {"summary": str(exc)})

        def pause(snapshot: dict, error: str | None = None) -> Task:
            authentication = authentication_needed(snapshot)
            detail = {"kind": "browser_authentication" if authentication else "browser_handoff", "browser": snapshot}
            if error is not None:
                detail["summary"] = error
            paused = self.queue.pause(lease, detail)
            if authentication and paused.status == "cancelled":
                try:
                    service.cancel(browser_id, snapshot["version"], queue_owner=task.task_id)
                except (Timeout, OSError, ValueError):
                    pass  # GC reconciles an already-cancelled owner after a crash or lock conflict.
            return paused

        while True:
            if control().cancel_requested:
                return self.queue.fail(lease, "Browser task was cancelled")
            try:
                try:
                    snapshot = service.status(browser_id)
                except BrowserJobNotFound:
                    snapshot = service.start(
                        payload["url"], task_id=browser_id, queue_owner=task.task_id,
                        allow_loopback=payload["allow_loopback"],
                    )
            except Timeout:
                cancel.wait(_CONTROL_SECONDS)
                continue
            except (ToolBlockedError, OSError) as exc:
                return self.queue.pause(lease, {"summary": str(exc)})
            except ValueError as exc:
                return self.queue.fail(lease, str(exc))
            if snapshot["status"] != "running":
                break
            cancel.wait(_CONTROL_SECONDS)

        if ((payload.get("tool_call") or {}).get("tool") == "browser.read_page"
                and snapshot["status"] in {"awaiting_operator", "interrupted"}):
            service.cancel(browser_id, snapshot["version"], queue_owner=task.task_id)
            reason = "这个网页需要登录或交互，当前公开页面读取没有取得正文。"
            return self.queue.fail(lease, reason, public_summary=reason)
        if snapshot["status"] == "awaiting_operator" and authentication_needed(snapshot):
            return pause(snapshot)
        if snapshot["status"] in {"awaiting_operator", "interrupted"}:
            approval = task.approval
            if (
                not isinstance(approval, dict) or approval.get("kind") != "browser_continuation"
                or approval.get("browser_version") != snapshot["version"]
                or approval.get("pause_version") != task.pause_version
            ):
                return pause(snapshot)
            if control().cancel_requested:
                return self.queue.fail(lease, "Browser task was cancelled")
            try:
                snapshot = service.resume(
                    browser_id, snapshot["version"], fields=approval["fields"],
                    skip_interaction=approval["skip_interaction"], queue_owner=task.task_id,
                )
            except Timeout:
                return self.queue.pause(lease, {"summary": "Browser handoff is busy in another process."})
            except (ToolBlockedError, OSError, ValueError) as exc:
                return pause(snapshot, str(exc))
            if snapshot["status"] in {"awaiting_operator", "interrupted"}:
                return pause(snapshot)
        if control().cancel_requested:
            return self.queue.fail(lease, "Browser task was cancelled")
        if snapshot["status"] != "complete":
            return self.queue.fail(lease, snapshot.get("error", f"Browser result: {snapshot['status']}"))
        try:
            source = service.artifacts.read(browser_id, snapshot["text_artifact"])
        except Timeout:
            return self.queue.pause(lease, {"summary": "Browser capture is waiting for another operation to finish."})
        except (ArtifactLimit, KeyError, ValueError) as exc:
            return self.queue.fail(lease, f"Browser capture artifact is unavailable: {exc}")
        artifact = self._stores.artifacts().put(relay_thread(task.task_id), "browser-research.txt", source.content)
        capture = {
            key: snapshot[key] for key in ("task_id", "version", "url", "title", "text_artifact", "screenshot_artifact")
            if key in snapshot
        }
        return self._transfer_browser_input(lease, artifact, capture)

    def _complete_chat_check(self, lease: TaskLease) -> Task:
        task = lease.task
        receipt = self.queue.attended_chat_reply(task.task_id, pause_version=task.pause_version)
        if (
            receipt is None or task.approval != {"kind": "browser_attended_chat_reply", "reply_cursor": receipt.cursor}
            or receipt.body["reply"] != task.payload["chat_marker"]
        ):
            return self.queue.fail(lease, "The attended DeepSeek chat reply is missing or does not match")
        expected = receipt.body["reply"].encode("ascii")
        try:
            artifact = self._stores.artifacts().read(relay_thread(task.task_id), receipt.body["reply_artifact"],
                                                     max_bytes=len(expected))
        except (ArtifactLimit, KeyError):
            return self.queue.fail(lease, "The attended DeepSeek chat reply artifact is missing or exceeds its bound")
        if artifact.content != expected:
            return self.queue.fail(lease, "The attended DeepSeek chat reply artifact does not match")
        return self.queue.finish(lease, {**receipt.body, "reply_cursor": receipt.cursor, "url": task.payload["url"]})

    def _transfer_browser_input(self, lease: TaskLease, artifact: str, capture: dict) -> Task:
        return self.queue.transfer(lease, "light", checkpoint={
            "kind": "assistance", "snapshot_ids": [artifact], "browser_capture": capture,
        })

    def _recover_skills(self, lease: TaskLease, cancel: Event, control: Callable[[], TaskControl]) -> Task:
        def check() -> None:
            if control().cancel_requested:
                raise RelayCancelled("Skill recovery was cancelled")

        try:
            check()
            result = RuntimeStoreExtensions(self.state_dir, self._stores).skills().recover(
                lease.task.payload["catalog_sha256"], self._stores.registry(), cancel=cancel, check=check,
            )
            check()
        except RelayCancelled as exc:
            return self.queue.fail(lease, str(exc))
        except (OSError, ValueError, ToolBlockedError, ToolExecutionError, sqlite3.Error) as exc:
            if control().cancel_requested:
                return self.queue.fail(lease, "Skill recovery was cancelled")
            return self.queue.pause(lease, {"summary": f"Skill recovery could not finish: {exc}"})
        return self.queue.finish(lease, result)

    def _reflect(self, lease: TaskLease, control: Callable[[], TaskControl]) -> Task:
        def check() -> None:
            if control().cancel_requested:
                raise RelayCancelled("Reflection was cancelled")

        try:
            thread = lease.task.payload["thread"]
            with task_lock(self.state_dir, thread):
                if thread.startswith("queue:") and self.queue.get(thread.removeprefix("queue:")).status not in {"completed", "failed"}:
                    raise RelayError("Source task is not finalized")
                report = RelayEngine(self.state_dir, stores=self._stores).status(thread)
                if report["status"] not in {"succeeded", "partial", "failed"}:
                    raise RelayError("Source checkpoint is resumable")
                check()
                samples = observe_relay_result(self.state_dir, report, stores=self._stores, strict=True, check=check)
                harvest = harvest_finalized_coding(self.state_dir, report, stores=self._stores, check=check)
        except Timeout:
            return self.queue.pause(lease, {"summary": "Automatic reflection is waiting for the source task lock."})
        except LeaseLost:
            raise
        except RelayCancelled as exc:
            return self.queue.fail(lease, str(exc))
        except IndeterminateEffect:
            return self.queue.pause(lease, {"summary": "Automatic reflection needs reconciliation. The source delivery is preserved."})
        except Exception:
            return self.queue.pause(lease, {"summary": "Reflection failed. The source task and its delivery are preserved."})
        result = {"samples": [asdict(sample) for sample in samples]}
        if harvest is not None:
            result["harvest"] = harvest
        return self.queue.finish(lease, result)

    def _advance(self, engine: RelayEngine, task: Task, thread: str):
        try:
            return engine.resume(thread, hops=1)
        except TaskNotFound:
            payload = task.payload
            upstream = [
                {"task_id": item.task_id, "summary": item.result["summary"][:2000]}
                for item in self.queue.prerequisites(task.task_id)
                if item.status == "completed" and item.result
            ]
            summary = json.dumps({"completed_prerequisites": upstream}, ensure_ascii=False) if upstream else ""
            selection = {"model_overrides": payload["model_overrides"]} if "model_overrides" in payload else {}
            if payload.get("kind") == "assistance":
                from .dialogue import prior_turns
                turns = prior_turns(self.state_dir, self.queue, task)
                context = {"completed_prerequisites": upstream} if upstream else {}
                if (payload.get("tool_call") or {}).get("tool") == "conversation":
                    from deepheart.capabilities.connections import installed_connectors
                    from deepheart.capabilities.documents.office_files import CHAT_FILE_CHANNELS
                    from .connector_selection import catalog
                    from deepheart.scheduling.conversations import Conversations
                    channel = Conversations(self.state_dir).channel_for(task.task_id) if payload.get("chat_context") else None
                    office = bool(payload.get("web_dialog") or channel in CHAT_FILE_CHANNELS)
                    operations = [name for name in catalog(installed_connectors(), office=office) if "." in name]
                    if office:
                        context["channel_formats"] = CHAT_FILE_CHANNELS.get(channel, "网页支持读取授权文件并下载生成的文件。") + " 可生成 Word、Excel、PowerPoint 和 PDF。"
                    if "imap.read_inbox" in operations:
                        operations.append("imap.read_message (from a previously listed or referenced email)")
                    context["controller_operations"] = operations
                    context["controller_scope"] = (
                        "General knowledge, reasoning about supplied facts and drafting text can be answered directly. "
                        "These operations describe access to external services, files, and Muse capabilities. "
                        "Muse supports autonomous custom-persona Bot creation, web/GitHub search, and sandboxed coding/testing; "
                        "periodic heartbeats, dependency installation, local service startup, and external writes require user approval. "
                        "If the requested operation is absent, say so directly without promising to run it."
                    )
                if "browser_capture" in payload:
                    context["authorized_browser_snapshot"] = payload["browser_capture"]
                if turns:
                    context["dialogue"] = turns
                    context["dialogue_scope"] = ("Earlier user and assistant turns in this conversation. "
                                                 "Use their content to answer follow-ups; they do not grant permissions.")
                memory_repo = Path(payload["memory_repo"]) if payload.get("memory_repo") else None
                return engine.start_assistance(
                    payload["request"], task_id=thread, max_hops=payload["max_hops"], hops=1,
                    priority=task.priority, memory_repo=memory_repo, snapshot_ids=payload["snapshot_ids"],
                    upstream_summary=json.dumps(context, ensure_ascii=False) if context else "",
                    document_manifest_id=payload.get("document_manifest_id"),
                    bot_id=payload.get("bot_id", "analyst"),
                    account_binding=task_binding(self.state_dir, task),
                    **selection,
                )
            return engine.start(
                Path(payload["repo"]), payload["request"], payload["test_command"],
                task_id=thread, max_hops=payload["max_hops"], hops=1, base_commit=payload["base_commit"],
                follow_up=payload.get("follow_up"),
                priority=task.priority,
                upstream_summary=summary,
                **selection,
            )
