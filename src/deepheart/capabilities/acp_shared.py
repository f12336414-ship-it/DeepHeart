"""Shared L3 helpers reused across coding and assistant ACP adapters."""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from deepheart.memory.memory_mcp import write_grant_file
from deepheart.runtime.acp import AcpBlockedError, AcpMcpServer, AcpQuotaError, AcpTurnResult

if TYPE_CHECKING:
    from deepheart.memory.memory import MemoryPrincipal, MemoryStore


# Some ACP agents emit anonymous transport notices before their answer.
_RETRY_PREAMBLE = re.compile(r"\A(?:⚠\ufe0f?[ \t]+API error \(attempt \d+\):[^\r\n]*(?:\r?\n|$)(?:[ \t]*\r?\n)*)+")


def answer_text(result: AcpTurnResult) -> str:
    final = getattr(result, "final_message", None)
    text = result.text if final is None else final
    return _RETRY_PREAMBLE.sub("", text.lstrip(), count=1).strip()


def read_rules_text(rules: Path | None) -> str | None:
    """Safely read a regular verified rules file without following symlinks."""
    if rules is None:
        return None
    if rules.is_symlink() or not rules.is_file():
        raise AcpBlockedError("Verified ACP rules must be a regular file")
    try:
        return rules.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise AcpBlockedError(f"Could not read verified ACP rules file: {exc}") from exc


_QUOTA_SIGNAL_RE = re.compile(
    r"(?i)\b(?:individual\s+quota\s+reached|quota\s+(?:exceeded|reached|exhausted|limit)|insufficient_quota|usage\s+limit(?:\s+reached)?|credit\s+balance\s+is\s+too\s+low|out\s+of\s+credits?|rate\s+limit\s+exceeded|too\s+many\s+requests|resource_exhausted)\b|额度已用尽|配额已用尽|配额不足|余额不足"
)
_QUOTA_RESET_RE = re.compile(r"(?i)resets?\s+in\s+([0-9a-zA-Z\s:]+?)(?:[.,!]|$)")


def detect_acp_quota_message(raw_text: str) -> str | None:
    """Detect upstream ACP quota/rate-limit notices and translate to a clear user-facing error."""
    candidate = str(raw_text or "").strip()
    if not candidate or len(candidate) > 1200:
        return None
    if candidate.startswith("{"):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict) and not (
                parsed.get("error") or parsed.get("code") in {"quota_exceeded", "insufficient_quota", "rate_limit_exceeded"}
            ):
                return None
        except json.JSONDecodeError:
            pass
    if not _QUOTA_SIGNAL_RE.search(candidate):
        return None
    m_reset = _QUOTA_RESET_RE.search(candidate)
    if m_reset:
        reset_str = re.sub(r"\s+", " ", m_reset.group(1)).strip()
        if reset_str:
            return f"模型额度已用尽（预计 {reset_str} 后重置），请等待重置或在控制台切换其他模型/账号。"
    return "模型额度已用尽或触发上游限流，请稍后重试或在控制台切换其他模型/账号。"


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a raw, fenced, or prose-embedded JSON object returned by an ACP agent."""
    candidate = raw_text.strip()
    if not candidate:
        raise ValueError("ACP output did not contain a valid JSON object (empty output)")
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if len(lines) >= 3 and lines[0].startswith("```") and lines[-1].strip() == "```":
            candidate = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    best_span = -1
    best_obj: dict[str, Any] | None = None
    pos = 0
    length = len(raw_text)
    while pos < length:
        idx = raw_text.find("{", pos)
        if idx == -1:
            break
        try:
            parsed, end = decoder.raw_decode(raw_text, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        if isinstance(parsed, dict):
            span = end - idx
            if span > best_span:
                best_span = span
                best_obj = parsed
            pos = max(end, idx + 1)
        else:
            pos = idx + 1
    if best_obj is not None:
        return best_obj
    quota_msg = detect_acp_quota_message(raw_text)
    if quota_msg is not None:
        raise AcpQuotaError(quota_msg)
    preview = re.sub(r"\s+", " ", candidate)[:180]
    raise ValueError(f"ACP output did not contain a valid JSON object (preview: {preview})")


@contextmanager
def memory_mcp_servers(
    memory: tuple[MemoryStore, MemoryPrincipal] | None,
    *,
    state_dir: Path | None,
    timeout: float,
) -> Iterator[tuple[AcpMcpServer, ...]]:
    """Provision a temporary scoped ``deepheart_memory`` MCP stdio grant for one turn."""
    if memory is None:
        yield ()
        return
    store, principal = memory
    grant_dir_parent = state_dir if state_dir is not None and state_dir.is_dir() else None
    with tempfile.TemporaryDirectory(prefix="deepheart-acp-mem-", dir=grant_dir_parent) as dirname:
        grant_root = Path(dirname)
        grant_root.chmod(0o700)
        grant_path = grant_root / "memory.grant"
        write_grant_file(store, principal, grant_path, lifetime_seconds=timeout + 10.0)
        token = grant_path.read_text(encoding="ascii").strip()
        try:
            server = AcpMcpServer(
                name="deepheart_memory",
                command=sys_executable(),
                args=("-I", "-m", "deepheart.memory.memory_mcp", "--db", str(store.path), "--grant-file", str(grant_path)),
            )
            yield (server,)
        finally:
            try:
                store.revoke_grant(token)
            finally:
                grant_path.unlink(missing_ok=True)


def sys_executable() -> str:
    import sys

    return sys.executable
