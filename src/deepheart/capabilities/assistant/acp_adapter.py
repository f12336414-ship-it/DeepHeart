"""Read-only assistant and custom-bot adapter translating hops into ACP turns."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from pydantic import ValidationError

from deepheart.bots.registry import BotCard
from deepheart.bots.skills.skill_catalog import ReadOnlySkill
from deepheart.capabilities.acp_shared import extract_json_object, memory_mcp_servers, read_rules_text
from deepheart.capabilities.documents.documents import DocumentSearch
from deepheart.runtime.acp import (
    AcpAgentClient,
    AcpAgentRegistry,
    AcpEventHandler,
    AcpExecutionError,
    AcpSessionRequest,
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

    @property
    def agent_id(self) -> str:
        return self._client.profile.agent_id

    def preflight(self) -> None:
        self._client.preflight()

    def select_tool(self, system: str, prompt: str, *, model=None, cancel_event=None, timeout_seconds=None) -> dict:
        self.preflight()
        with tempfile.TemporaryDirectory(prefix="deepheart-tool-choice-") as dirname:
            result = self._client.run_turn(
                AcpSessionRequest(cwd=Path(dirname), prompt=prompt, system_context=system, model=model,
                                  timeout_seconds=min(timeout_seconds,self._client.profile.timeout_seconds)
                                  if timeout_seconds is not None else None),
                permission_handler=StaticPermissionPolicy("deny_all"), cancel_event=cancel_event,
            )
        if result.stop_reason != "end_turn":
            raise AcpExecutionError("工具选择未完成。")
        return extract_json_object(result.text)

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
                        system_context=system_context,
                    ),
                    permission_handler=StaticPermissionPolicy("allow_read"),
                    event_handler=event_handler,
                    cancel_event=cancel_event,
                )

        if result.stop_reason != "end_turn":
            raise AcpExecutionError(f"ACP assistant stopped without end_turn: {result.stop_reason}")
        if not result.text.strip():
            raise AcpExecutionError("ACP assistant returned an empty response")
        return _parse_decision(
            result.text,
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
