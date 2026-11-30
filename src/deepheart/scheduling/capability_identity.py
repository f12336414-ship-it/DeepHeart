"""Stable identifiers for a capability and its versioned account grants."""

from deepheart.runtime.storage.store import submission_digest


def capability_id(candidate):
    kind = candidate["kind"]
    provider = candidate["source"] if kind == "local_document" else candidate["provider"]
    name = "" if kind == "account_mcp" else candidate["name"]
    return submission_digest([kind, provider, name, candidate.get("access", "guidance")])


def credential_context(permission, binding):
    return submission_digest([permission["id"], permission["version"], binding, permission["generation"], permission["epoch"]])
