"""Secret and credential redaction helpers."""

from __future__ import annotations

import re

_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [^-\r\n]{1,60}(?:PRIVATE KEY|CERTIFICATE)-----[\s\S]*?(?:-----END [^-\r\n]{1,60}-----|\Z)"),
    re.compile(r"\b(?:sk-(?:proj-|ant-)?|gh[opusr]_|github_pat_|glpat-|hf_|xox[baprs]-|AIza)[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9_~+/.=-]{6,}"),
    re.compile(
        r"(?i)\b(?:[a-z][a-z0-9_]*_)?(?:api[_-]?key|api[_-]?secret|secret[_-]?access[_-]?key|secret[_-]?key|private[_-]?key|"
        r"access[_-]?token|client[_-]?secret|db[_-]?pass(?:word)?|token|password|secret|credential)\b"
        r"[\"']?\s*[:=]\s*(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+)"
    ),
    re.compile(r"\b(?:https?|postgres(?:ql)?|mongodb(?:\+srv)?|rediss?|mysql|amqps?|s3|ftps?|ssh|mssql)://[^\s<>\"']+", re.IGNORECASE),
    re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@[^\s<>\"']+", re.IGNORECASE),
    re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b"),
)


def redact(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text
