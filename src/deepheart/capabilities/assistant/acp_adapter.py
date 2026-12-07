"""Read-only assistant and custom-bot adapter translating hops into ACP turns."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from deepheart.bots.registry import BotCard
from deepheart.bots.skills.skill_catalog import ReadOnlySkill
from deepheart.capabilities.acp_shared import answer_text, detect_acp_quota_message, extract_json_object, memory_mcp_servers, read_rules_text
from deepheart.capabilities.documents.documents import DocumentSearch
from deepheart.runtime.acp import (
    AcpAgentClient,
    AcpAgentRegistry,
    AcpError,
    AcpEventHandler,
    AcpExecutionError,
    AcpQuotaError,
    AcpSessionRequest,
    AcpTurnTimeout,
    SdkAcpClient,
    StaticPermissionPolicy,
    resolve_bot_execution,
)
from deepheart.runtime.storage.store import ArtifactStore

from .assistance import AgentDecision

if TYPE_CHECKING:
    from deepheart.memory.memory import MemoryPrincipal, MemoryStore


_MAX_HANDOFF_BYTES = 9 * 1024**2
_MAX_SUMMARY_CHARS = 8_000
_SELECTION_SECONDS = 60
_FIRST_SELECTION_SECONDS = 30


def _build_assistant_context(
    *,
    card: BotCard,
    rules_text: str | None,
    artifact_ids: Sequence[str],
    inputs_dir: Path | None,
    documents: DocumentSearch | None,
    skill: ReadOnlySkill | None,
    peers: Sequence[dict[str, str]],
    final_only: bool,
) -> str:
    sections: list[str] = [
        f"Role Identity: {card.name} (@{card.bot_id})",
        f"Duty: {card.duty}",
        f"System Instructions:\n{card.system_prompt}",
    ]
    if rules_text:
        sections.append(f"Controller Rules:\n{rules_text}")
    if skill is not None:
        sections.append(f"Approved Skill ({skill.name}):\n{skill.body}")
    if artifact_ids:
        listed = ", ".join(artifact_ids)
        location_note = f" (materialized read-only under inputs/ inside cwd)" if inputs_dir else ""
        sections.append(f"Authorized Artifact IDs{location_note}: {listed}")
    if documents is not None:
        corpus = documents.describe_corpus()
        sections.append(
            "Authorized Read-Only Document Corpus:\n" + json.dumps(corpus, ensure_ascii=False)
        )
    if not final_only and peers:
        sections.append(
            "Authorized Peer Bots Available for Handoff/Fork:\n" + json.dumps(list(peers), ensure_ascii=False)
        )
    if final_only:
        sections.append(
            "This is a nested read-only lane. Do NOT request handoff or fork. "
            'Return either your final answer or a JSON object: '
            '{"kind": "finish" | "failure", "summary": "<text>", "artifact_ids": [<cited authorized IDs>]}.'
        )
    else:
        sections.append(
            "You are operating in strict read-only assistant mode (only read/search/think/memory tools allowed).\n"
            "When ready, either reply with your answer directly OR return a strict JSON object:\n"
            '{"kind": "finish" | "handoff" | "fork" | "failure", "summary": "<text>", '
            '"artifact_ids": [<cited authorized IDs>], '
            '"recipient": "<peer bot_id if handoff>", "goal": "<goal if handoff>"}'
        )
    return "\n\n".join(sections)


def _parse_decision(
    raw_text: str,
    *,
    allowed_artifacts: set[str],
    allowed_peers: set[str],
    final_only: bool,
) -> AgentDecision:
    cleaned_raw = raw_text.strip()
    try:
        payload = extract_json_object(cleaned_raw)
    except (ValueError, TypeError):
        return AgentDecision(kind="finish", summary=cleaned_raw[:_MAX_SUMMARY_CHARS], artifact_ids=[])

    kind = payload.get("kind")
    if kind not in {"finish", "handoff", "fork", "failure"}:
        return AgentDecision(kind="finish", summary=cleaned_raw[:_MAX_SUMMARY_CHARS], artifact_ids=[])

    try:
        decision = AgentDecision.model_validate(payload)
    except ValidationError as exc:
        raise AcpExecutionError(f"ACP assistant returned invalid structured decision: {exc}") from exc

    cited_artifacts = [aid for aid in decision.artifact_ids if aid in allowed_artifacts]
    if decision.kind == "handoff":
        if final_only:
            raise AcpExecutionError("Nested lane ACP assistant cannot request handoff")
        if not decision.recipient or decision.recipient not in allowed_peers:
            raise AcpExecutionError("ACP assistant attempted handoff to an unauthorized recipient")
        if not decision.goal or not decision.goal.strip():
            raise AcpExecutionError("ACP assistant handoff requires a non-empty goal")
    elif decision.kind == "fork":
        if final_only:
            raise AcpExecutionError("Nested lane ACP assistant cannot request fork")
        if not decision.lanes:
            raise AcpExecutionError("ACP assistant fork requires at least one lane")
        for lane in decision.lanes:
            if lane.to_bot_id not in allowed_peers:
                raise AcpExecutionError("ACP assistant fork targeted an unauthorized peer bot")
            if not set(lane.artifact_ids) <= allowed_artifacts or not lane.goal.strip():
                raise AcpExecutionError("ACP assistant fork referenced unauthorized artifacts or empty goal")

    return decision.model_copy(
        update={
            "summary": decision.summary.strip()[:_MAX_SUMMARY_CHARS],
            "artifact_ids": cited_artifacts,
        }
    )


class AcpAssistantAdapter:
    """Runs one read-only assistant or custom-Bot hop behind an ``AcpAgentClient``."""

    def __init__(self, client: AcpAgentClient, *, state_dir: Path | None = None) -> None:
        self._client = client
        self._state_dir = state_dir
        self.last_turn_meta: dict[str, Any] = {}

    @property
    def agent_id(self) -> str:
        return self._client.profile.agent_id

    def preflight(self) -> None:
        self._client.preflight()

    @contextlib.contextmanager
    def open_structured_session(self, *, model: str | None = None, max_turns: int = 12):
        opener = getattr(self._client, "open_pinned_session", None)
        if not callable(opener):
            yield None
            return
        sess = opener(
            model=model,
            reasoning_effort="low",
            permission_handler=StaticPermissionPolicy("deny_all"),
            max_turns=max_turns,
        )
        if sess is None:
            yield None
            return
        with sess:
            yield sess

    def describe_photo(self, image: bytes, instruction: str, *, cancel_event=None, model=None) -> str:
        with tempfile.TemporaryDirectory(prefix="deepheart-photo-") as work:
            request = AcpSessionRequest(cwd=Path(work), prompt=instruction, image_jpeg=image, model=model)
            result = self._client.run_turn(request, permission_handler=StaticPermissionPolicy("deny_all"),
                                           cancel_event=cancel_event)
        if result.stop_reason != "end_turn":
            raise AcpExecutionError("Photo description did not finish")
        txt = answer_text(result)
        if quota_msg := detect_acp_quota_message(txt):
            raise AcpQuotaError(quota_msg)
        return txt

    def select_tool(
        self,
        system: str,
        prompt: str,
        *,
        model=None,
        cancel_event=None,
        timeout_seconds=None,
        pinned_session: Any = None,
        fallback_full_prompt: str | None = None,
    ) -> dict:
        budget = _SELECTION_SECONDS if timeout_seconds is None else min(timeout_seconds, _SELECTION_SECONDS)
        return self.structured_reply(
            system,
            prompt,
            model=model,
            cancel_event=cancel_event,
            timeout_seconds=budget,
            first_attempt_seconds=_FIRST_SELECTION_SECONDS,
            pinned_session=pinned_session,
            fallback_full_prompt=fallback_full_prompt,
        )

    def structured_reply(
        self,
        system: str,
        prompt: str,
        *,
        model=None,
        cancel_event=None,
        timeout_seconds=None,
        first_attempt_seconds=None,
        pinned_session: Any = None,
        fallback_full_prompt: str | None = None,
    ) -> dict:
        """Generate JSON without tools. Long-form responses may use the full configured turn budget."""
        self.preflight()
        budget = self._client.profile.timeout_seconds
        if timeout_seconds is not None:
            budget = min(timeout_seconds, budget)
        deadline = time.monotonic() + budget
        turn_system = system
        if "without invoking tools" not in turn_system.lower() and "do not call any" not in turn_system.lower():
            turn_system += " Return ONLY raw JSON without invoking tools."
        # A retry cannot repeat external work because tools are denied on both turns.
        for attempt in range(2):
            if cancel_event is not None and cancel_event.is_set():
                raise AcpExecutionError("模型回复已取消。")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AcpTurnTimeout("模型回复超时。")
            turn_budget = min(remaining, first_attempt_seconds) if not attempt and first_attempt_seconds else remaining
            session_reused = False
            use_pinned = pinned_session is not None and attempt == 0
            try:
                if use_pinned:
                    if getattr(pinned_session, "has_active_session", False):
                        result, session_reused = pinned_session.run_turn(
                            prompt,
                            system_context=None,
                            model=model,
                            timeout_seconds=turn_budget,
                            cancel_event=cancel_event,
                        )
                    else:
                        result, session_reused = pinned_session.run_turn(
                            fallback_full_prompt or prompt,
                            system_context=turn_system,
                            model=model,
                            timeout_seconds=turn_budget,
                            cancel_event=cancel_event,
                        )
                else:
                    if pinned_session is not None:
                        pinned_session.reset()
                    active_prompt = (fallback_full_prompt or prompt) if attempt > 0 and fallback_full_prompt else prompt
                    with tempfile.TemporaryDirectory(prefix="deepheart-structured-") as dirname:
                        request = AcpSessionRequest(
                            cwd=Path(dirname),
                            prompt=active_prompt,
                            system_context=turn_system,
                            model=model,
                            timeout_seconds=turn_budget,
                            reasoning_effort="low",
                        )
                        result = self._client.run_turn(
                            request,
                            permission_handler=StaticPermissionPolicy("deny_all"),
                            cancel_event=cancel_event,
                        )
            except (AcpError, TimeoutError) as exc:
                if isinstance(exc, AcpQuotaError):
                    if pinned_session is not None:
                        pinned_session.reset()
                    raise
                timed_out = isinstance(exc, (AcpTurnTimeout, TimeoutError)) or isinstance(exc.__cause__, TimeoutError)
                if not timed_out and not (use_pinned and not attempt):
                    raise
                if pinned_session is not None:
                    pinned_session.reset()
                if attempt:
                    raise AcpTurnTimeout("模型回复超时。") from exc
                if timed_out:
                    turn_system += (
                        " The previous turn timed out. Use only the supplied context. "
                        "Return the requested JSON directly without investigating or executing the request."
                    )
                continue
            if result.stop_reason != "end_turn":
                if pinned_session is not None:
                    pinned_session.reset()
                raise AcpExecutionError("模型回复未完成。")
            raw_txt = answer_text(result)
            if quota_msg := detect_acp_quota_message(raw_txt):
                if pinned_session is not None:
                    pinned_session.reset()
                raise AcpQuotaError(quota_msg)
            try:
                parsed = extract_json_object(raw_txt)
                self.last_turn_meta = {
                    "usage": result.usage,
                    "session_reused": session_reused,
                    "response_chars": len(raw_txt),
                    "model": str(model or self._client.profile.model or self._client.profile.agent_id),
                }
                return parsed
            except AcpQuotaError:
                if pinned_session is not None:
                    pinned_session.reset()
                raise
            except ValueError:
                if pinned_session is not None:
                    pinned_session.reset()
                if attempt:
                    raise
                turn_system += " Return exactly one valid JSON object using the requested fields."
        raise AcpExecutionError("模型回复未完成。")

    def assist(
        self,
        *,
        card: BotCard,
        task_id: str,
        prompt: str,
        artifact_ids: Sequence[str],
        artifacts: ArtifactStore,
        rules: Path | None = None,
        memory: tuple[MemoryStore, MemoryPrincipal] | None = None,
        documents: DocumentSearch | None = None,
        skill: ReadOnlySkill | None = None,
        peers: Sequence[dict[str, str]] = (),
        final_only: bool = False,
        model: str | None = None,
        reasoning_effort: str | None = None,
        cancel_event: Event | None = None,
        event_handler: AcpEventHandler | None = None,
    ) -> AgentDecision:
        self.preflight()
        rules_text = read_rules_text(rules)
        allowed_artifacts = set(artifact_ids)
        if documents is not None:
            allowed_artifacts.update(documents.artifact_ids)
        allowed_peers = {item["bot_id"] for item in peers if "bot_id" in item}

        temp_parent = self._state_dir if self._state_dir is not None and self._state_dir.is_dir() else None
        with tempfile.TemporaryDirectory(prefix="deepheart-acp-assist-", dir=temp_parent) as dirname:
            workdir = Path(dirname)
            workdir.chmod(0o700)
            inputs_dir: Path | None = None
            materialize_ids = tuple(dict.fromkeys(allowed_artifacts))
            if materialize_ids:
                inputs_dir = workdir / "inputs"
                artifacts.materialize(task_id, materialize_ids, inputs_dir, max_bytes=_MAX_HANDOFF_BYTES)
            if skill is not None:
                skill_dir = workdir / "skill"
                skill_dir.mkdir(mode=0o700, exist_ok=True)
                (skill_dir / "SKILL.md").write_text(skill.body, encoding="utf-8")

            system_context = _build_assistant_context(
                card=card,
                rules_text=rules_text,
                artifact_ids=tuple(artifact_ids),
                inputs_dir=inputs_dir,
                documents=documents,
                skill=skill,
                peers=peers,
                final_only=final_only,
            )
            extra_dirs = (inputs_dir,) if inputs_dir is not None else ()
            with memory_mcp_servers(
                memory, state_dir=self._state_dir, timeout=self._client.profile.timeout_seconds
            ) as mcp_servers:
                result = self._client.run_turn(
                    AcpSessionRequest(
                        cwd=workdir,
                        prompt=prompt,
                        additional_directories=extra_dirs,
                        mcp_servers=mcp_servers,
                        model=model,
                        reasoning_effort=reasoning_effort,
                        system_context=system_context,
                    ),
                    permission_handler=StaticPermissionPolicy("allow_read"),
                    event_handler=event_handler,
                    cancel_event=cancel_event,
                )

        if result.stop_reason != "end_turn":
            raise AcpExecutionError(f"ACP assistant stopped without end_turn: {result.stop_reason}")
        answer = answer_text(result)
        if not answer:
            raise AcpExecutionError("ACP assistant returned an empty response")
        if quota_msg := detect_acp_quota_message(answer):
            raise AcpQuotaError(quota_msg)
        return _parse_decision(
            answer,
            allowed_artifacts=allowed_artifacts,
            allowed_peers=allowed_peers,
            final_only=final_only,
        )


def resolve_assistant_acp_adapter(
    state_dir: Path,
    bot_id: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> AcpAssistantAdapter | None:
    """Resolve an ``AcpAssistantAdapter`` if ``bot_id`` currently routes to ACP."""
    base = os.environ if environ is None else environ
    resolved = resolve_bot_execution(bot_id, state_dir=state_dir, environ=base)
    if resolved.engine != "acp":
        return None
    registry = AcpAgentRegistry.from_environment(base, state_dir=state_dir)
    profile = registry.get(resolved.agent_id)
    return AcpAssistantAdapter(SdkAcpClient(profile, environ=base), state_dir=state_dir)
