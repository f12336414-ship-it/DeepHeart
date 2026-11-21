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
        self._start_usage: dict[str, Any] = {}
        self._usage: TokenUsage | None = None
        self._complete = not self._streaming

    def feed(self, chunk: bytes) -> None:
        self._buffer.extend(chunk)
        if self._streaming:
            lines = self._buffer.split(b"\n")
            self._buffer = lines.pop()
            for line in lines:
                if line.startswith(b"data:"):
                    self._read(line[5:].strip())

    def finish(self) -> TokenUsage | None:
        if not self._streaming:
            self._read(self._buffer)
        elif self._buffer.startswith(b"data:"):
            self._read(self._buffer[5:].strip())
        return self._usage if self._complete else None

    def _read(self, data: bytes | bytearray) -> None:
        try:
            packet = json.loads(data)
            if not isinstance(packet, dict):
                return
            if self._protocol == "codex":
                if self._streaming and packet.get("type") not in {"response.completed", "response.incomplete"}:
                    return
                use = packet.get("response", packet)["usage"]
                cache = (use.get("input_tokens_details") or {}).get("cached_tokens", 0)
                self._usage = TokenUsage(use["input_tokens"], use["output_tokens"], cache)
                self._complete = True
            elif self._protocol == "claude":
                event = packet.get("type")
                if event == "message_start":
                    self._start_usage = packet["message"]["usage"]
                elif event == "message_stop":
                    self._complete = True
                else:
                    usage = {**self._start_usage, **packet["usage"]}
                    read, written = usage.get("cache_read_input_tokens", 0), usage.get("cache_creation_input_tokens", 0)
                    self._usage = TokenUsage(usage["input_tokens"] + read + written, usage["output_tokens"], read, written)
            elif self._protocol == "agy":
                if any(isinstance(candidate, dict) and candidate.get("finishReason") for candidate in packet.get("candidates", [])):
                    self._complete = True
                usage = packet["usageMetadata"]
                input_tokens = usage["promptTokenCount"] + usage.get("toolUsePromptTokenCount", 0)
                output = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
                # Do not discard tokens that the provider included only in its aggregate count.
                output = max(output, usage.get("totalTokenCount", input_tokens + output) - input_tokens)
                self._usage = TokenUsage(input_tokens, output, usage.get("cachedContentTokenCount", 0))
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            return
