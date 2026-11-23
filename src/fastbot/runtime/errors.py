"""Shared runtime error types across FastBot packages."""

from __future__ import annotations


class RelayError(RuntimeError):
    pass


class RelayCancelled(RelayError):
    pass


class TaskNotFound(RelayError):
    pass


class LeaseLost(RuntimeError):
    """The worker's lease expired or was replaced."""
