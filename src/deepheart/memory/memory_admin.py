from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from deepheart.runtime.errors import RelayError
from deepheart.runtime.state import private_state_directory
from .memory import MemoryPrincipal, MemoryStore
from .memory_mcp import _read_grant, create_memory_server, write_grant_file
from deepheart.runtime.storage.checkpoints import RuntimeStoreProvider
from deepheart.runtime.workspace import WorkspaceError, repository_root


def configure(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="memory_action", required=True)
    rule = commands.add_parser("rule", help="Publish an operator-authored rule")
    rule.add_argument("key")
    rule.add_argument("file", type=Path)
    rule.add_argument("--by", required=True)
    rule.add_argument("--source", required=True)
    rule.add_argument("--repo", type=Path)
    rule.add_argument("--bot")
    rule.add_argument("--supersedes", type=int)

    pending = commands.add_parser("candidates", help="Read pending proposals for review")
    pending.add_argument("repo", type=Path)
    pending.add_argument("--limit", type=int, default=20)
    pending.add_argument("--offset", type=int, default=0)

    confirm = commands.add_parser("confirm", help="Publish a candidate after verifying its evidence")
    confirm.add_argument("candidate_id")
    confirm.add_argument("--by", required=True)
    confirm.add_argument("--evidence", required=True)
    confirm.add_argument("--supersedes", type=int)

    reject = commands.add_parser("reject", help="Reject an unconfirmed memory candidate")
    reject.add_argument("candidate_id")
    reject.add_argument("--by", required=True)
    reject.add_argument("--reason", default="")

    grant = commands.add_parser("grant", help="Create a private, scoped MCP stdio grant file")
    grant.add_argument("repo", type=Path)
    grant.add_argument("file", type=Path)
    grant.add_argument("--task", required=True)
    grant.add_argument("--bot", required=True)
    grant.add_argument("--write", action="store_true")
    grant.add_argument("--ttl", type=float, default=900)

    revoke = commands.add_parser("revoke", help="Disable a previously issued MCP stdio grant")
    revoke.add_argument("file", type=Path)
    serve = commands.add_parser("serve", help="Start a grant-bound MCP stdio server")
    serve.add_argument("file", type=Path)


def run(args: argparse.Namespace, state_dir: Path, *, stores: RuntimeStoreProvider | None = None) -> int:
    try:
        root = state_dir.resolve()
        private_state_directory(root)
        store = stores.memory() if stores is not None else MemoryStore(root / "memory.sqlite")
        if args.memory_action == "rule":
            if args.bot and not args.repo:
                raise ValueError("Bot rules require a repository scope")
            space = store.space_for_repo(repository_root(args.repo)) if args.repo else ""
            record = store.put_rule(
                args.key, args.file.read_text(encoding="utf-8"), verifier=args.by, source_ref=args.source,
                scope="bot" if args.bot else "space" if space else "global", space_id=space, bot_id=args.bot or "",
                supersedes=args.supersedes,
            )
        elif args.memory_action == "candidates":
            record = store.pending_candidates(
                space_id=store.space_for_repo(repository_root(args.repo)),
                limit=args.limit,
                offset=args.offset,
            )
        elif args.memory_action == "confirm":
            record = store.confirm_candidate(args.candidate_id, verifier=args.by, evidence=args.evidence,
                                             supersedes=args.supersedes)
        elif args.memory_action == "reject":
            record = store.reject_candidate(args.candidate_id, reviewer=args.by, reason=args.reason)
        elif args.memory_action == "grant":
            space = store.space_for_repo(repository_root(args.repo))
            principal = MemoryPrincipal(args.task, args.bot, space, args.write)
            record = {"grant_file": str(write_grant_file(store, principal, args.file, lifetime_seconds=args.ttl))}
        elif args.memory_action == "revoke":
            store.revoke_grant(_read_grant(args.file))
            record = {"revoked": True}
        else:
            create_memory_server(store, _read_grant(args.file)).run(transport="stdio")
            return 0
    except (OSError, ValueError, KeyError, RelayError, WorkspaceError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(record, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the controller's scoped DeepHeart memory")
    parser.add_argument("--state-dir", type=Path, required=True)
    configure(parser)
    args = parser.parse_args(argv)
    return run(args, args.state_dir)


if __name__ == "__main__":
    raise SystemExit(main())
