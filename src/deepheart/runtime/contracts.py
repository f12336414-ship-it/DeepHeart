"""Browser authentication snapshots and Git destination validation contracts."""

from __future__ import annotations

from urllib.parse import urlsplit

from .workspace import WorkspaceError, _git

DEEPSEEK_RESEARCH_URL = "https://chat.deepseek.com/"
AUTHENTICATION_REQUIRED = "authentication_required"
_LEGACY_AUTHENTICATION = "authentication or verification"
_AUTHENTICATION_NOTICE = (
    "The site requires you to handle authentication or verification. "
    "This session has closed. The task can be cancelled while waiting for you."
)


def authentication_needed(snapshot: dict) -> bool:
    return (snapshot.get("operator_action") == AUTHENTICATION_REQUIRED
            or snapshot.get("reason") == _LEGACY_AUTHENTICATION)


def authentication_snapshot(snapshot: dict) -> dict:
    return {
        **{name: snapshot[name] for name in ("task_id", "status", "version", "timestamp") if name in snapshot},
        "operator_action": AUTHENTICATION_REQUIRED,
        "summary": ("The authentication handoff was cancelled." if snapshot.get("status") == "canceled"
                    else _AUTHENTICATION_NOTICE),
    }


def canonical_https_remote_key(url: str) -> tuple[str, str, int, str]:
    """Return a canonical HTTPS remote identity tuple (scheme, host, port, path)."""
    if not isinstance(url, str) or not url or any(ord(char) <= 32 or char in {"\\", "%"} for char in url):
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    try:
        parts = urlsplit(url)
        port = 443 if parts.port is None else parts.port
    except ValueError as exc:
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters") from exc
    if (
        parts.scheme.lower() != "https" or not parts.hostname
        or parts.username is not None or parts.password is not None
        or not 1 <= port <= 65535 or parts.query or parts.fragment
    ):
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    try:
        host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters") from exc
    if not host or host.startswith(".") or ".." in host:
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    raw_path = parts.path.rstrip("/")
    if not raw_path.startswith("/"):
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    segments = raw_path[1:].split("/")
    if not segments or any(segment in {"", ".", ".."} for segment in segments):
        raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
    if segments[-1].lower().endswith(".git"):
        trimmed = segments[-1][:-4]
        if not trimmed:
            raise WorkspaceError("Use an explicit HTTPS Git repository URL without credentials or query parameters")
        segments[-1] = trimmed
    canonical_path = "/" + "/".join(segments)
    return "https", host, port, canonical_path


def validate_branch_name(branch: str) -> str:
    """Validate a bare Git branch name (without refs/heads/ prefix)."""
    if (
        not isinstance(branch, str) or not branch or branch != branch.strip()
        or any(ord(char) <= 32 for char in branch) or branch.startswith("refs/")
    ):
        raise WorkspaceError("Use an explicit Git branch name without whitespace or refs/ prefix")
    _git("check-ref-format", f"refs/heads/{branch}")
    return branch
