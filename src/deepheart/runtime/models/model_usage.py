from __future__ import annotations

import json
from typing import Any

from .model_router import TokenUsage


class ModelUsageObserver:
    """Read provider usage metadata without retaining transcript content or altering responses."""

    def __init__(self, protocol: str, content_type: str) -> None:
        self._protocol = protocol
        self._streaming = content_type == "text/event-stream"
        self._buffer = bytearray()
        self._event_lines: list[bytes] = []
        self._start_usage: dict[str, Any] = {}
        self._usage: TokenUsage | None = None
        self._complete = not self._streaming

    def _consume_line(self, line: bytes) -> None:
        stripped = line.rstrip(b"\r")
        if not stripped:
            if self._event_lines:
                payload = b"\n".join(self._event_lines).strip()
                self._event_lines.clear()
                if payload and payload != b"[DONE]":
                    self._read(payload)
            return
        if stripped.startswith(b"data:"):
            self._event_lines.append(stripped[5:].lstrip())

    def feed(self, chunk: bytes) -> None:
        self._buffer.extend(chunk)
        if self._streaming:
            lines = self._buffer.split(b"\n")
            self._buffer = lines.pop()
            for line in lines:
                self._consume_line(line)

    def finish(self) -> TokenUsage | None:
        if not self._streaming:
            self._read(self._buffer)
        else:
            if self._buffer:
                self._consume_line(bytes(self._buffer))
                self._buffer.clear()
            if self._event_lines:
                self._consume_line(b"")
        return self._usage if self._complete else None

    def _read(self, data: bytes | bytearray) -> None:
        try:
            packet = json.loads(data)
            if not isinstance(packet, dict):
                return
            if self._protocol == "codex":
                if self._streaming and packet.get("type") not in {
                    "response.completed", "response.incomplete", "response.failed",
                }:
                    return
                response = packet.get("response")
                source = response if isinstance(response, dict) else packet
                use = source.get("usage")
                if not isinstance(use, dict):
                    return
                cache = (use.get("input_tokens_details") or {}).get("cached_tokens", 0)
                self._usage = TokenUsage(use["input_tokens"], use["output_tokens"], cache)
                self._complete = True
            elif self._protocol == "claude":
                event = packet.get("type")
                if event == "message_start":
                    start = packet["message"]["usage"]
                    if isinstance(start, dict):
                        self._start_usage = {k: v for k, v in start.items() if v is not None}
                elif event == "message_stop":
                    self._complete = True
                elif isinstance(packet.get("usage"), dict):
                    delta = {k: v for k, v in packet["usage"].items() if v is not None}
                    usage = {**self._start_usage, **delta}
                    read = usage.get("cache_read_input_tokens") or 0
                    written = usage.get("cache_creation_input_tokens") or 0
                    self._usage = TokenUsage(usage["input_tokens"] + read + written, usage["output_tokens"], read, written)
            elif self._protocol == "agy":
                candidates = packet.get("candidates")
                if isinstance(candidates, list) and any(
                    isinstance(candidate, dict) and candidate.get("finishReason") for candidate in candidates
                ):
                    self._complete = True
                usage = packet["usageMetadata"]
                input_tokens = usage["promptTokenCount"] + (usage.get("toolUsePromptTokenCount") or 0)
                output = (usage.get("candidatesTokenCount") or 0) + (usage.get("thoughtsTokenCount") or 0)
                # Do not discard tokens that the provider included only in its aggregate count.
                total = usage.get("totalTokenCount")
                if isinstance(total, int):
                    output = max(output, total - input_tokens)
                self._usage = TokenUsage(input_tokens, output, usage.get("cachedContentTokenCount") or 0)
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            return
