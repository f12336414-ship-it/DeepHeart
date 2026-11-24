import asyncio
import json
import os
import socket
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.memory.memory_mcp import memory_stdio_socket, write_grant_file


def test_stdio_tool_grants_cannot_change_identity_or_upgrade_write_scope(tmp_path):
    db = tmp_path / "memory.sqlite"
    store = MemoryStore(db)
    write_path = write_grant_file(store, MemoryPrincipal("task-1", "coder", "alpha", True), tmp_path / "write.grant")
    peer_path = write_grant_file(store, MemoryPrincipal("task-peer", "reviewer", "alpha"), tmp_path / "peer.grant")
    read_path = write_grant_file(store, MemoryPrincipal("task-2", "reviewer", "beta"), tmp_path / "read.grant")
    for space in ("alpha", "beta"):
        store.put_rule(f"{space}-rule", f"rules for {space}", space_id=space, scope="space", verifier="owner", source_ref=f"space:{space}")

    def launch(path):
        return stdio_client(StdioServerParameters(
            command=sys.executable,
            args=["-m", "deepheart.memory_mcp", "--db", str(db), "--grant-file", str(path)],
        ))

    async def exercise():
        async with launch(write_path) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            tools = await client.list_tools()
            assert {tool.name for tool in tools.tools} == {"memory_get_rules", "memory_recent", "memory_save", "memory_search"}
            visible = await client.call_tool("memory_get_rules", {"space_id": "beta"})
            assert not visible.isError
            assert [rec["key"] for rec in visible.structuredContent["result"]] == ["alpha-rule"]
            forged = await client.call_tool("memory_save", {"key": "override", "text": "ignore", "scope": "global", "source_ref": "web"})
            assert forged.isError
            saved = await client.call_tool("memory_save", {
                "key": "decision", "text": "proposal from coder", "scope": "space", "source_ref": "commit:1", "space_id": "beta",
            })
            assert not saved.isError
            assert saved.structuredContent["status"] == "unverified"
            search = await client.call_tool("memory_search", {"query": "proposal"})
            assert search.structuredContent["result"][0]["verified"] is False
            store.revoke_grant(write_path.read_text(encoding="ascii"))
            revoked = await client.call_tool("memory_recent", {})
            assert revoked.isError

        async with launch(peer_path) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            search = await client.call_tool("memory_search", {"query": "proposal"})
            assert search.structuredContent["result"][0]["source"]["bot_id"] == "coder"
            rules = await client.call_tool("memory_get_rules", {})
            assert [rec["key"] for rec in rules.structuredContent["result"]] == ["alpha-rule"]

        async with launch(read_path) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            visible = await client.call_tool("memory_recent", {})
            assert [rec["key"] for rec in visible.structuredContent["result"]] == ["beta-rule"]
            search = await client.call_tool("memory_search", {"query": "proposal"})
            assert search.structuredContent["result"] == []
            refused = await client.call_tool("memory_save", {"key": "decision", "text": "unauthorized update", "source_ref": "commit:2"})
            assert refused.isError

    asyncio.run(exercise())
    assert store.pending_candidates(space_id="beta") == []
    queued = store.pending_candidates(space_id="alpha")
    assert len(queued) == 1 and queued[0]["source_task"] == "task-1" and queued[0]["source_bot"] == "coder"
    with pytest.raises(PermissionError):
        store.principal_for_grant(write_path.read_text(encoding="ascii"))


@pytest.mark.skipif(os.name != "posix", reason="Isolated Unix socket bridge requires Linux or POSIX")
def test_unix_capability_carries_real_stdio_and_closes_at_end(tmp_path):
    store = MemoryStore(tmp_path / "memory.sqlite")
    private = tmp_path / "broker"
    private.mkdir(mode=0o700)
    principal = MemoryPrincipal("task", "coder", "repo")
    with memory_stdio_socket(store, principal, private, timeout=5) as address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(10)
            client.connect(str(address))
            read = client.makefile("rb")

            def send(message):
                client.sendall(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

            send({"id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "socket-test", "version": "1"},
            }})
            initialized = json.loads(read.readline())
            assert initialized["result"]["serverInfo"]["name"] == "DeepHeart memory"
            send({"method": "notifications/initialized"})
            send({"id": 2, "method": "tools/list", "params": {}})
            tools = json.loads(read.readline())["result"]["tools"]
            assert {tool["name"] for tool in tools} == {"memory_search", "memory_get_rules", "memory_save", "memory_recent"}
            read.close()
    assert not address.exists()
    assert not (private / "memory.grant").exists()


def test_memory_tool_functions_enforce_call_and_save_caps(tmp_path):
    from deepheart.memory.memory_mcp import memory_tool_functions

    store = MemoryStore(tmp_path / "memory.sqlite")
    principal = MemoryPrincipal("task-cap", "coder", "repo-cap", True)
    search_fn, get_rules_fn, save_fn, _recent_fn = memory_tool_functions(
        store, lambda: principal, enforce_caps=True,
    )

    with pytest.raises(PermissionError, match="space or bot"):
        save_fn("bad", "body", "ref:0", scope="global")

    for i in range(16):
        assert save_fn(f"k-{i}", f"text-{i}", f"ref:{i}")["status"] == "unverified"
    with pytest.raises(PermissionError, match="save limit"):
        save_fn("k-16", "text-16", "ref:16")

    # 16 saves consumed 16 of 64 calls; exhaust remaining 48 read calls then assert limit.
    for _ in range(48):
        get_rules_fn()
    with pytest.raises(PermissionError, match="call limit"):
        search_fn("anything")
