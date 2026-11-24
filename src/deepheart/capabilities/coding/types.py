"""Shared result types for coding, review, and test runners."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class CodeResult:
    summary: str
    session_id: str | None


@dataclass(frozen=True)
class TestResult:
    returncode: int
    summary: str


@dataclass(frozen=True)
class ReviewResult:
    decision: Literal["approve", "reject"]
    summary: str
    session_id: str | None = None
