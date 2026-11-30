import asyncio
import hashlib
import json
from threading import Event

import pytest
from mcp import types

from deepheart.capabilities import discovery
from deepheart.entrypoints.channels import LocalChannels
from deepheart.workflows import capability_discovery as flow
from deepheart.workflows.connector_selection import ToolCall, validate_call
from deepheart.workflows.engine import RelayEngine


def request(root, intent, requires):
    channels = LocalChannels(root)
    RelayEngine(root).require_readonly_bot("analyst")
    args = {"service": "example", "operation": "使用示例", "intent": intent, "requires": requires}
    task = channels.queue.submit({"kind": "connection", "bot_id": "analyst", "request": "使用示例",
                                  "tool_call": {"tool": "capability.discover", "arguments": args}}, pool="light")
    def work():
        lease = channels.queue.claim("test", pool="light")
        assert lease.task.task_id == task.task_id
        return flow.run_discovery(root, channels.stores, channels.queue, lease, Event())
    return channels, work


@pytest.mark.parametrize("intent", ["inquire", "execute"])
def test_read_tool_requires_approval_for_exact_operation(tmp_path, monkeypatch, intent):
    candidate = dict(kind="mcp", name="search", revision="a" * 64, permission="read", provider="example", access="read",
                     endpoint="https://example.org/mcp",
                     source="https://example.org", schema={"type": "object", "properties": {"term": {"type": "string"}}})
    calls = []
    monkeypatch.setattr(discovery, "search_catalogs", lambda *_: ([candidate], [], ["published"], []))
    monkeypatch.setattr(flow, "select_candidate", lambda *_: flow.Selection(index=0, arguments_json='{"term":"hello"}'))
    def call(root, candidate, arguments):
        calls.append((candidate, arguments))
        return "actual text"
    monkeypatch.setattr(discovery, "use_remote", call)
    channels, work = request(tmp_path, intent, "read")
    first = work()
    assert calls == []
    if intent == "inquire":
        assert first.status == "completed" and first.result["capability_available"]
        return
    assert first.status == "paused" and "hello" in first.pause_detail["summary"]
    channels.approve(first.task_id, pause_version=first.pause_version, action_sha256=first.pause_detail["action_sha256"])
    finished = work()
    assert finished.task_id == first.task_id and finished.status == "completed"
    assert finished.result["summary"] == "actual text"
    assert calls == [(candidate, {"term": "hello"})]
    assert channels.stores.artifacts().read("queue:" + first.task_id, finished.result["result_artifact"]).content == b"actual text"


def test_write_request_checks_sources_without_proposing_a_document_or_running_remote_code(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "_get", lambda url, **kw: "# Servers\n- [Example](https://github.com/acme/example)")
    query = discovery.DiscoveryQuery(service="example", operation="公开回复", intent="execute", requires="write")
    candidates, leads, _, errors = discovery.search_catalogs(tmp_path, query, None)
    assert not candidates and not errors and leads[0]["source"] == "https://github.com/acme/example"
    monkeypatch.setattr(flow, "upstream_evidence", lambda *_: None)
    _, work = request(tmp_path, "execute", "write")
    task = work()
    assert task.status == "paused" and task.pause_detail["action"]["kind"] == "retry_discovery" and not task.approval


@pytest.mark.parametrize("outcome", ["accepted", "prepare_failed", "cancel_preflight", "lost_receipt"])
def test_reviewed_write_needs_separate_approval_and_never_retries_an_uncertain_send(tmp_path, monkeypatch, outcome):
    candidate = dict(kind="mcp", provider="demo", name="post", access="write", source="https://example.org",
                     endpoint="https://example.org/mcp", permission="write", revision="a" * 64, schema={"type": "object"})
    monkeypatch.setattr(discovery, "search_catalogs", lambda *_: ([candidate], [], ["local"], []))
    monkeypatch.setattr(flow, "select_candidate", lambda *_: flow.Selection(index=0, arguments_json='{"text":"hello"}'))
    calls = []
    def remote(root, candidate, arguments=None, **kwargs):
        if arguments is not None:
            if outcome == "prepare_failed":
                raise ValueError("synthetic manifest mismatch")
            if outcome == "cancel_preflight":
                channels.cancel(install.task_id)
            kwargs["before_write"]()
        calls.append(arguments)
        if arguments and outcome == "lost_receipt":
            raise TimeoutError()
        return "receipt-1"
    monkeypatch.setattr(discovery, "use_remote", remote)
    channels, work = request(tmp_path, "execute", "write")
    install = work()
    assert calls == [] and install.pause_detail["action"]["kind"] == "enable_capability"
    channels.approve(install.task_id, pause_version=install.pause_version, action_sha256=install.pause_detail["action_sha256"])
    execution = work()
    assert calls == [None] and execution.status == "paused"
    assert execution.pause_detail["action"]["kind"] == "call_capability" and "hello" in execution.pause_detail["summary"]
    channels.approve(execution.task_id, pause_version=execution.pause_version, action_sha256=execution.pause_detail["action_sha256"])
    final = work()
    if outcome == "cancel_preflight":
        assert final.status == "cancelled" and calls == [None]
        assert not channels.queue.delivery(final.task_id)
        return
    if outcome == "prepare_failed":
        assert final.status == "paused" and "尚未提交" in final.pause_detail["summary"]
        assert not channels.queue.delivery(final.task_id) and calls == [None]
        outcome = "accepted"
        channels.approve(final.task_id, pause_version=final.pause_version, action_sha256=final.pause_detail["action_sha256"])
        final = work()
    assert calls == [None, {"text": "hello"}]
    if outcome == "lost_receipt":
        assert final.status == "failed" and "未核实" in final.error
    else:
        assert final.status == "completed" and "receipt-1" in final.result["summary"]


def test_documents_with_extra_files_or_changed_bytes_cannot_be_enabled(monkeypatch):
    text = "---\nname: example\ndescription: Read documentation\n---\nReviewed content."
    data = text.encode()
    revision = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    tree = [{"path": f"skills/{name}/SKILL.md", "sha": revision, "mode": "100644", "size": len(data)}
            for name in ("example", "with-code")]
    tree.append({"path": "skills/with-code/run.py"})
    monkeypatch.setattr(discovery, "_get", lambda url, **kw: {"tree": tree} if "trees" in url else text)
    candidate, = discovery.public_documents()
    assert candidate["name"] == "example" and discovery.verified_document(candidate, None).body == text
    monkeypatch.setattr(discovery, "_get", lambda *a, **kw: text + "changed")
    with pytest.raises(ValueError):
        discovery.verified_document(candidate, None)


def test_public_page_uses_the_exact_supplied_url():
    call = ToolCall(tool="browser.read_page", arguments_json=json.dumps({"url": "https://example.org/news"}))
    assert validate_call(call, {}, "请读 https://example.org/news。")["arguments"]["url"].endswith("/news")
    with pytest.raises(ValueError):
        validate_call(call, {}, "只谈谈网页")


def test_catalog_outage_does_not_complete_inquiry(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "search_catalogs", lambda *_: ([], [], [], ["公开目录"]))
    _, work = request(tmp_path, "inquire", "read")
    task = work()
    assert task.status == "failed" and "暂时未能核查" in task.result["public_error"]


def test_list_tools_follows_cursor_and_rejects_cycles():
    calls = []

    class Session:
        async def list_tools(self, cursor):
            calls.append(cursor)
            return types.ListToolsResult(
                tools=[types.Tool(name=cursor or "first", inputSchema={})],
                nextCursor="second" if cursor is None or cyclic else None)

    cyclic = False
    assert [tool.name for tool in asyncio.run(discovery._listed_tools(Session()))] == ["first", "second"]
    cyclic = True
    with pytest.raises(ValueError, match="分页"):
        asyncio.run(discovery._listed_tools(Session()))
    assert calls == [None, "second", None, "second"]


@pytest.mark.parametrize("success, receipt, valid", [(True, "message-1", True), (False, "err-id", False),
                                                       (True, None, False), (True, True, False)])
def test_write_receipt_matches_contract(success, receipt, valid):
    result = types.CallToolResult(content=[], structuredContent={"success": success, "comment": {"id": receipt}})
    if valid:
        assert discovery.confirmed_result(result, "success && comment.id") == receipt
    else:
        with pytest.raises(ValueError):
            discovery.confirmed_result(result, "success && comment.id")


def test_reviewed_write_source_preserves_alias_and_requires_bound_identity(tmp_path):
    spec = {"source": "https://example.org", "endpoint": "https://example.org/mcp", "aliases": ["zh"],
            "write_tools": {"post": "success && comment.id"}, "write_bindings": ["owner"]}
    path = tmp_path / "capability_sources.json"
    path.write_text(json.dumps({"zhihu": spec}))
    source = discovery.publishers(tmp_path)["zhihu"]
    assert source["aliases"] == {"zh", "zhihu"} and source["reference_member"]
    with pytest.raises(PermissionError):
        discovery.use_remote(tmp_path, {"provider": "zhihu", "access": "write"}, binding="other")
    spec["write_bindings"].clear()
    path.write_text(json.dumps({"zhihu": spec}))
    with pytest.raises(ValueError):
        discovery.publishers(tmp_path)
