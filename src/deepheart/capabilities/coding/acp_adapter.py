"""Coding and review adapter translating DeepHeart operations into ACP turns."""

from __future__ import annotations

from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from deepheart.capabilities.acp_shared import answer_text, extract_json_object, memory_mcp_servers, read_rules_text
from deepheart.runtime.acp import (
    AcpAgentClient,
    AcpBlockedError,
    AcpEventHandler,
    AcpExecutionError,
    AcpSessionRequest,
    StaticPermissionPolicy,
    validate_acp_session_id,
)

from .types import CodeResult, ReviewResult

if TYPE_CHECKING:
    from deepheart.memory.memory import MemoryPrincipal, MemoryStore


_MAX_SUMMARY_CHARS = 32_000
_MAX_REVIEW_CHARS = 8_000
_REVIEW_PREFIX = (
    "Review the candidate in the working tree against the task and any read-only inputs. "
    "Use read-only file tools to inspect the provided candidate.patch, test-result.json and relevant "
    "source files. The controller has already computed the Git diff and executed the tests on that "
    "tree. Shell, terminal, git commands, test execution and file edits are not available to this "
    "reviewer. Once the read-only evidence has been inspected, give your final decision directly. "
    "Approve only if requirements are satisfied. If essential evidence cannot be read, reject and "
    "identify the missing evidence in the summary. "
    "Reject with concrete findings and actionable corrections when changes are needed. "
    'Return a JSON object with only the keys "decision" ("approve" or "reject") and "summary" (text).\n\n'
)


def _extract_review_json(raw_text: str) -> dict[str, object]:
    report = extract_json_object(raw_text)
    if (
        set(report) != {"decision", "summary"}
        or report["decision"] not in ("approve", "reject")
        or not isinstance(report["summary"], str)
        or not report["summary"].strip()
    ):
        raise ValueError("invalid review report payload")
    return report


class AcpCodingAdapter:
    """Runs DeepHeart ``code`` and ``review`` hops against an ``AcpAgentClient``."""

    def __init__(self, client: AcpAgentClient, *, state_dir: Path | None = None) -> None:
        self._client = client
        self._state_dir = state_dir

    @property
    def agent_id(self) -> str:
        return self._client.profile.agent_id

    def preflight(self) -> None:
        self._client.preflight()

    def code(
        self,
        prompt: str,
        worktree: Path,
        inputs: Path | None = None,
        session_id: str | None = None,
        *,
        rules: Path | None = None,
        memory: tuple[MemoryStore, MemoryPrincipal] | None = None,
        model: str | None = None,
        cancel_event: Event | None = None,
        event_handler: AcpEventHandler | None = None,
    ) -> CodeResult:
        self.preflight()
        if session_id is not None:
            try:
                validate_acp_session_id(session_id)
            except ValueError as exc:
                raise AcpBlockedError(str(exc)) from exc

        rules_text = read_rules_text(rules)
        extra_dirs = (inputs,) if inputs is not None else ()
        with memory_mcp_servers(
            memory, state_dir=self._state_dir, timeout=self._client.profile.timeout_seconds
        ) as mcp_servers:
            result = self._client.run_turn(
                AcpSessionRequest(
                    cwd=worktree,
                    prompt=prompt,
                    session_id=session_id,
                    additional_directories=extra_dirs,
                    mcp_servers=mcp_servers,
                    model=model,
                    system_context=rules_text,
                ),
                permission_handler=StaticPermissionPolicy(self._client.profile.permission_policy),
                event_handler=event_handler,
                cancel_event=cancel_event,
            )

        if result.stop_reason != "end_turn":
            raise AcpExecutionError(f"ACP coding agent stopped cleanly without end_turn: {result.stop_reason}")
        if session_id is not None and result.session_id != session_id:
            raise AcpExecutionError("ACP coding agent resumed a different session than requested")
        summary = answer_text(result)
        if not summary:
            raise AcpExecutionError("ACP coding agent returned an empty summary")
        if len(summary) > _MAX_SUMMARY_CHARS:
            raise AcpExecutionError("ACP coding agent result exceeded its configured size")
        return CodeResult(summary=summary, session_id=result.session_id)

    def review(
        self,
        prompt: str,
        worktree: Path,
        inputs: Path | None = None,
        *,
        rules: Path | None = None,
        memory: tuple[MemoryStore, MemoryPrincipal] | None = None,
        model: str | None = None,
        cancel_event: Event | None = None,
        event_handler: AcpEventHandler | None = None,
    ) -> ReviewResult:
        self.preflight()
        rules_text = read_rules_text(rules)
        extra_dirs = (inputs,) if inputs is not None else ()
        with memory_mcp_servers(
            memory, state_dir=self._state_dir, timeout=self._client.profile.timeout_seconds
        ) as mcp_servers:
            result = self._client.run_turn(
                AcpSessionRequest(
                    cwd=worktree,
                    prompt=_REVIEW_PREFIX + prompt,
                    additional_directories=extra_dirs,
                    mcp_servers=mcp_servers,
                    model=model,
                    system_context=rules_text,
                ),
                permission_handler=StaticPermissionPolicy("allow_read"),
                event_handler=event_handler,
                cancel_event=cancel_event,
            )

        if result.stop_reason != "end_turn":
            raise AcpExecutionError(f"ACP review agent stopped without end_turn: {result.stop_reason}")
        try:
            report = _extract_review_json(answer_text(result))
        except (ValueError, TypeError) as exc:
            raise AcpExecutionError("the review agent did not return a valid decision and summary") from exc
        return ReviewResult(
            decision=report["decision"],  # type: ignore[arg-type]
            summary=str(report["summary"]).strip()[:_MAX_REVIEW_CHARS],
            session_id=result.session_id,
        )
