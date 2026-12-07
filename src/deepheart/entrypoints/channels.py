"""Host-neutral task, approval, and event ports backed by the existing queue."""

from __future__ import annotations

import secrets
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from threading import Event
from typing import Protocol
from uuid import NAMESPACE_URL, uuid4, uuid5

from filelock import Timeout

from deepheart.capabilities.browser.browser import AuthorizedOrigin, BrowserService
from deepheart.capabilities.documents.documents import capture_documents
from deepheart.runtime.contracts import DEEPSEEK_RESEARCH_URL, authentication_needed
from deepheart.runtime.errors import RelayError, TaskNotFound
from deepheart.runtime.models.model_router import ASSISTANCE_MODEL_ROLES, model_selection
from deepheart.runtime.state import relay_thread, task_lock
from deepheart.runtime.storage.store import submission_digest
from deepheart.runtime.workspace import repository_root
from deepheart.scheduling.scheduler import Task, TaskConflict, TaskControl, TaskEvent, queue_for
from deepheart.workflows.engine import RelayEngine, capture_readonly_inputs, validate_submission_models
from deepheart.workflows.runtime_stores import RuntimeStoreProvider, SQLiteRuntimeStores
from deepheart.workflows.worker import submit_coding_task


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    task_id: str
    pause_version: int
    action_sha256: str
    action: dict

    @classmethod
    def from_task(cls, task: Task) -> ApprovalRequest | None:
        detail = task.pause_detail
        if task.status == "paused" and isinstance(detail, dict) and detail.get("kind") == "approval_required":
            return cls(task.task_id, task.pause_version, detail["action_sha256"], detail["action"])
        return None


class TaskChannel(Protocol):
    def submit_connection(
        self, request: str, *, bot_id: str = "analyst", task_id: str | None = None, priority: int = 1,
    ) -> Task: ...

    def submit_readonly(
        self, request: str, inputs: Sequence[Path] = (), *, task_id: str | None = None,
        max_hops: int = 6, priority: int = 1, memory_repo: Path | None = None,
        documents: Path | None = None,
        model_overrides: Mapping[str, str] | None = None,
        bot_id: str | None = None, choose_tool: bool = False, chat_context: dict | None = None,
        web_dialog: dict | None = None,
        resource_key: str | None = None,
    ) -> Task: ...

    def submit_coding(self, repo: Path, request: str, test_command: Sequence[str], **options) -> Task: ...

    def submit_browser(
        self, url: str, request: str, *, task_id: str | None = None,
        allow_loopback: bool = False, max_hops: int = 6, priority: int = 1,
        model_overrides: Mapping[str, str] | None = None,
        attended: bool = False, login_only: bool = False, chat_check: bool = False,
    ) -> Task: ...

    def status(self, task_id: str) -> Task: ...

    def steer(
        self, task_id: str, instruction: str, *, operation_id: str | None = None, expected_version: int | None = None,
    ) -> TaskControl: ...

    def cancel(
        self, task_id: str, *, operation_id: str | None = None, expected_version: int | None = None,
    ) -> Task: ...

    def resume(self, task_id: str, *, pause_version: int | None = None) -> Task: ...


class ApprovalChannel(Protocol):
    def pending_approval(self, task_id: str) -> ApprovalRequest | None: ...

    def approve(self, task_id: str, *, pause_version: int, action_sha256: str, use_once: bool = False) -> Task: ...

    def continue_browser(
        self, task_id: str, *, pause_version: int, browser_version: int,
        fields: dict[str, str] | None = None, skip_interaction: bool = False,
    ) -> Task: ...


class EventStream(Protocol):
    def events(self, after: int = 0, *, task_id: str | None = None, limit: int = 100) -> tuple[TaskEvent, ...]: ...

    def watch(self, after: int = 0, *, task_id: str | None = None, stop: Event | None = None) -> Iterator[TaskEvent]: ...


class LocalChannels:
    """Provide all three ports without opening another task runtime."""

    def __init__(self, state_dir: Path, *, stores: RuntimeStoreProvider | None = None):
        self.state_dir = state_dir.resolve()
        self.stores = stores if stores is not None else SQLiteRuntimeStores(self.state_dir)

    @cached_property
    def queue(self):
        return queue_for(self.state_dir, stores=self.stores)

    def submit_connection(
        self, request: str, *, bot_id: str = "analyst", task_id: str | None = None, priority: int = 1,
    ) -> Task:
        if not request.strip():
            raise RelayError("A connection request needs a service")
        RelayEngine(self.state_dir, stores=self.stores).require_readonly_bot(bot_id)
        return self.queue.submit({"kind": "connection", "bot_id": bot_id, "request": request},
                                 task_id=task_id, priority=priority, pool="light")

    def submit_readonly(
        self, request: str, inputs: Sequence[Path] = (), *, task_id: str | None = None,
        max_hops: int = 6, priority: int = 1, memory_repo: Path | None = None,
        documents: Path | None = None,
        model_overrides: Mapping[str, str] | None = None,
        bot_id: str | None = None, choose_tool: bool = False, chat_context: dict | None = None,
        web_dialog: dict | None = None,
        resource_key: str | None = None,
    ) -> Task:
        if not request.strip() or max_hops < 1:
            raise RelayError("A read-only task needs a request and positive hop limit")
        recipient = {"bot_id": bot_id} if bot_id is not None else {}
        if choose_tool:
            recipient["choose_tool"] = True
        if chat_context is not None:
            recipient["chat_context"] = chat_context
        if web_dialog is not None:
            recipient["web_dialog"] = web_dialog
        digest = submission_digest({
            "kind": "assistance", "request": request, "max_hops": max_hops, "priority": priority,
            "memory_repo": str(memory_repo.absolute()) if memory_repo is not None else None,
            "inputs": [str(path.absolute()) for path in inputs],
            "documents": str(documents.absolute()) if documents is not None else None,
            **recipient,
            **({"model_overrides": dict(model_overrides)} if model_overrides else {}),
        })
        task_id = task_id if task_id is not None else uuid4().hex
        with task_lock(self.state_dir, task_id):
            try:
                existing = self.queue.get(task_id)
            except KeyError:
                existing = None
            if existing is not None:
                legacy = {
                    "kind": "assistance", "request": request, "max_hops": max_hops,
                    "memory_repo": str(memory_repo.absolute()) if memory_repo is not None else None,
                    "snapshot_ids": [],
                }
                if existing.payload.get("submitted_sha256") == digest or (
                    not recipient and not model_overrides and not inputs and documents is None and existing.pool == "light"
                    and existing.priority == priority and existing.payload == legacy
                ):
                    if inputs or documents is not None:
                        self.stores.artifacts().resolve_intake(relay_thread(task_id), task_id, keep=True)
                    return existing
                raise TaskConflict("This task ID already belongs to a different submission")
            if memory_repo is not None:
                memory_repo = repository_root(memory_repo)
                if self.state_dir.is_relative_to(memory_repo):
                    raise RelayError("The DeepHeart state directory must be outside the memory repository")
            engine = RelayEngine(self.state_dir, stores=self.stores)
            try:
                engine.status(task_id)
            except TaskNotFound:
                if bot_id is None:
                    bot_id = engine.default_chat_bot()
                    if choose_tool:
                        recipient["entry_bot"] = bot_id
                    if choose_tool or bot_id != "analyst":
                        recipient["bot_id"] = bot_id
                selection = model_selection(model_overrides, {bot_id})
                engine.require_readonly_bot(bot_id)
                validate_submission_models(self.state_dir, selection, stores=self.stores)
                store = self.stores.artifacts()
                thread = relay_thread(task_id)
                payload = {
                    "kind": "assistance", "request": request, "max_hops": max_hops,
                    "memory_repo": str(memory_repo) if memory_repo is not None else None, "snapshot_ids": [],
                    "submitted_sha256": digest,
                    **recipient,
                    **selection,
                }
                if not inputs and documents is None:
                    return self.queue.submit(payload, task_id=task_id, pool="light", priority=priority, resource_key=resource_key)
                with store.stage_intake({thread: task_id}) as writer:
                    payload["snapshot_ids"] = capture_readonly_inputs(writer, thread, inputs)
                    if documents is not None:
                        payload["document_manifest_id"] = capture_documents(writer, thread, documents, state_dir=self.state_dir)
                receipt = self.queue.submit(payload, task_id=task_id, pool="light", priority=priority, resource_key=resource_key)
                store.resolve_intake(thread, task_id, keep=True)
                return receipt
            raise RelayError(f"Task {task_id!r} already exists as a direct relay")

    def submit_coding(self, repo: Path, request: str, test_command: Sequence[str], **options) -> Task:
        options.setdefault("task_id", None)
        options.setdefault("priority", 1)
        options.setdefault("max_hops", 6)
        return submit_coding_task(self.state_dir, repo, request, test_command, stores=self.stores, **options)

    def submit_browser(
        self, url: str, request: str, *, task_id: str | None = None,
        allow_loopback: bool = False, max_hops: int = 6, priority: int = 1,
        model_overrides: Mapping[str, str] | None = None,
        attended: bool = False, login_only: bool = False, chat_check: bool = False,
    ) -> Task:
        if not request.strip() or max_hops < 1:
            raise RelayError("Browser research needs a request and positive hop limit")
        if login_only and not attended:
            raise RelayError("A login-only task requires attended DeepSeek")
        if chat_check and (not attended or login_only):
            raise RelayError("A chat check requires attended DeepSeek and cannot be combined with login-only")
        if attended and (url != DEEPSEEK_RESEARCH_URL or allow_loopback):
            raise RelayError("Attended research starts at the official DeepSeek address")
        task_id = task_id if task_id is not None else uuid4().hex
        selection = model_selection(model_overrides, ASSISTANCE_MODEL_ROLES)
        mode = {"attended": True} if attended else {}
        if login_only:
            mode["login_only"] = True
        if chat_check:
            mode["chat_check"] = True
        digest = submission_digest({
            "kind": "browser", "url": url, "request": request, "allow_loopback": allow_loopback,
            "max_hops": max_hops, "priority": priority,
            **mode, **selection,
        })
        with task_lock(self.state_dir, task_id):
            try:
                existing = self.queue.get(task_id)
            except KeyError:
                existing = None
            if existing is not None:
                if existing.payload.get("submitted_sha256") == digest:
                    return existing
                raise TaskConflict("This task ID already belongs to a different submission")
            try:
                RelayEngine(self.state_dir, stores=self.stores).status(task_id)
            except TaskNotFound:
                validate_submission_models(self.state_dir, selection, stores=self.stores)
                payload = {
                    "kind": "browser", "request": request, "max_hops": max_hops,
                    "url": AuthorizedOrigin.normalize(url, allow_loopback=allow_loopback),
                    "allow_loopback": allow_loopback, "submitted_sha256": digest,
                    "browser_task_id": str(uuid5(NAMESPACE_URL, f"fastbot-queued-browser/{task_id}")),
                    **mode, **selection,
                }
                if chat_check:
                    payload["chat_marker"] = "DEEPHEART-" + secrets.token_hex(8)
                return self.queue.submit(payload, task_id=task_id, pool="browser", priority=priority)
            raise RelayError(f"Task {task_id!r} already exists as a direct relay")

    def status(self, task_id: str) -> Task:
        return self.queue.get(task_id)

    def steer(
        self, task_id: str, instruction: str, *, operation_id: str | None = None, expected_version: int | None = None,
    ) -> TaskControl:
        if not instruction.strip():
            raise RelayError("A steering instruction is required")
        return self.queue.steer(
            task_id, {"instruction": instruction}, operation_id=operation_id, expected_version=expected_version,
        )

    def cancel(
        self, task_id: str, *, operation_id: str | None = None, expected_version: int | None = None,
    ) -> Task:
        task = self.queue.cancel(task_id, operation_id=operation_id, expected_version=expected_version)
        detail = task.pause_detail
        if task.status == "cancelled" and isinstance(detail, dict) and detail.get("kind") in {
            "browser_authentication", "browser_handoff",
        }:
            try:
                service = BrowserService.from_environment(self.state_dir)
                snapshot = service.status(task.payload["browser_task_id"])
                if snapshot.get("status") in {"awaiting_operator", "interrupted"} or authentication_needed(snapshot):
                    service.cancel(snapshot["task_id"], snapshot["version"], queue_owner=task_id)
            except (Timeout, OSError, ValueError):
                pass  # The queue cancellation is durable; GC reconciles the owned browser record.
        return task

    def resume(self, task_id: str, *, pause_version: int | None = None) -> Task:
        task = self.queue.get(task_id)
        if (isinstance(task.pause_detail, dict) and task.pause_detail.get("kind") == "xiaohongshu_login"
                or isinstance(task.approval, dict) and task.approval.get("kind") == "xiaohongshu_attended"):
            if pause_version is None:
                raise TaskConflict("请确认当前小红书登录请求的版本。")
            return self.queue.resume(task_id, {"kind": "xiaohongshu_attended", "pause_version": pause_version},
                                     pause_version=pause_version)
        version = task.pause_version if pause_version is None else pause_version
        return self.queue.resume(task_id, {"action": "retry"}, pause_version=version)

    def pending_approval(self, task_id: str) -> ApprovalRequest | None:
        return ApprovalRequest.from_task(self.queue.get(task_id))

    def approve(self, task_id: str, *, pause_version: int, action_sha256: str, use_once: bool = False) -> Task:
        approval = {"kind": "action_approval", "action_sha256": action_sha256, "pause_version": pause_version}
        if use_once:
            approval["use_once"] = True
        return self.queue.resume(task_id, approval, pause_version=pause_version)

    def continue_browser(
        self, task_id: str, *, pause_version: int, browser_version: int,
        fields: dict[str, str] | None = None, skip_interaction: bool = False,
    ) -> Task:
        if bool(fields) == skip_interaction:
            raise RelayError("Choose an explicit form continuation or skip the interaction")
        return self.queue.resume(task_id, {
            "kind": "browser_continuation", "pause_version": pause_version, "browser_version": browser_version,
            "fields": fields or {}, "skip_interaction": skip_interaction,
        }, pause_version=pause_version)

    def events(self, after: int = 0, *, task_id: str | None = None, limit: int = 100) -> tuple[TaskEvent, ...]:
        return self.queue.events(after, task_id=task_id, limit=limit)

    def watch(self, after: int = 0, *, task_id: str | None = None, stop: Event | None = None) -> Iterator[TaskEvent]:
        while stop is None or not stop.is_set():
            events = self.events(after, task_id=task_id)
            for event in events:
                if stop is not None and stop.is_set():
                    return
                after = event.cursor
                yield event
            if not events:
                if stop is None:
                    time.sleep(0.2)
                else:
                    stop.wait(0.2)
