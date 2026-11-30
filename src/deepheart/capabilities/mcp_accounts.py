"""Discover and call reviewed tools on a remote MCP using a single task's account grant."""

import asyncio
import hashlib
import json

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import timedelta

import httpx
import jmespath
from jsonschema import validate
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


_call_guard = ContextVar("capability_call_guard", default=None)


@contextmanager
def check_before_call(check):
    marker = _call_guard.set(check)
    try:
        yield
    finally:
        _call_guard.reset(marker)


def check_live_access():
    check = _call_guard.get()
    if check and not check():
        raise PermissionError("任务、用户或能力授权已失效。")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


async def _listed_tools(session):
    cursor = None
    seen = set()
    tools = []
    for _ in range(32):
        page = await session.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.nextCursor
        if cursor is None:
            return tools
        if cursor in seen:
            break
        seen.add(cursor)
    raise ValueError("服务端的工具目录分页不完整。")


def confirmed_result(result, receipt_expression, *, source_record=False):
    if result.isError:
        raise ValueError("服务报告操作失败。")
    text = "\n".join(block.text for block in result.content if block.type == "text").strip()
    structured = result.structuredContent
    if receipt_expression:
        receipt = jmespath.search(receipt_expression, structured if structured is not None else json.loads(text))
        if type(receipt) not in (str, int) or not str(receipt).strip():
            raise ValueError("服务没有返回约定的执行回执。")
        return str(receipt)[:400]
    answer = text or (json.dumps(structured, ensure_ascii=False) if structured is not None else "")
    if not answer:
        raise ValueError("服务没有返回可验证的查询结果。")
    if source_record:
        if len(answer) > 500000:
            raise ValueError("服务方资料超过可审核大小。")
        return answer
    return answer[:24000]


class AccountRequired(ValueError):
    pass


@asynccontextmanager
async def _session(spec, secret=None):
    if secret:
        check_live_access()
    headers = {spec["session"]["header"]: secret} if secret else {}
    async with asyncio.timeout(25), httpx.AsyncClient(headers=headers, follow_redirects=False, timeout=12) as client:
        async with streamable_http_client(spec["endpoint"], http_client=client) as (rx, tx, _):
            async with ClientSession(rx, tx) as session:
                await session.initialize()
                yield session


def _manifest(provider, spec, access, tools):
    operations = {}
    for tool in tools:
        receipt = spec.get("write_tools", {}).get(tool.name)
        if tool.name not in spec["tools"] and not (access == "write" and receipt):
            continue
        hint = tool.annotations.readOnlyHint if tool.annotations else None
        if hint is not None and hint != (not receipt):
            continue
        operations[tool.name] = {"description": tool.description or "", "schema": tool.inputSchema,
                                 "output_schema": tool.outputSchema, "receipt": receipt}
    if spec["session"]["probe"] not in operations:
        raise ValueError("服务未提供已核验的只读验证工具。")
    scopes = "、".join(sorted(operations))
    record = {"kind": "account_mcp", "provider": provider, "name": spec["session"]["name"],
              "source": spec["source"], "endpoint": spec["endpoint"], "operations": operations, "access": access,
              "account": spec["session"], "permission": f"仅本任务使用 {scopes}；每次写入另行确认"}
    if review := spec.get("review"):
        if review["tool"] not in operations or operations[review["tool"]]["receipt"]:
            raise ValueError("服务未提供所需的只读资料工具。")
        record["review"] = review
        record["permission"] += f"。先读取并展示{review['subject']}，由你确认后才{review['next_action']}"
    return {**record, "revision": digest(record)}


async def account_manifest(provider, spec, access):
    async with _session(spec) as session:
        return _manifest(provider, spec, access, await _listed_tools(session))


async def call_account_tool(spec, bundle, name, arguments, secret, *, before_write=None):
    # Check the locally approved destination before giving a transport the task secret.
    if (spec["endpoint"] != bundle["endpoint"] or spec["session"] != bundle["account"]
            or spec["source"] != bundle["source"]):
        raise ValueError("服务地址或授权配置发生变化，需要重新确认。")
    async with _session(spec, secret) as session:
        current = _manifest(bundle["provider"], spec, bundle["access"], await _listed_tools(session))
        if current != bundle or name not in current["operations"]:
            raise ValueError("服务的工具清单或版本发生变化，需要重新确认。")
        operation = current["operations"][name]
        validate(arguments, operation["schema"])
        check_live_access()
        if operation["receipt"]:
            if before_write is None:
                raise PermissionError("写入需要已审核任务的发送记录。")
            before_write()
        result = await session.call_tool(name, arguments, read_timeout_seconds=timedelta(seconds=12))
    if result.isError:
        detail = " ".join(block.text for block in result.content if block.type == "text").lower()
        if not operation["receipt"] and any(s in detail for s in ("401", "403", "unauthorized", "未授权", "未登录")):
            raise AccountRequired("服务方未接受本次账号授权。")
    answer = confirmed_result(result, operation["receipt"], source_record=name == (bundle.get("review") or {}).get("tool"))
    if secret and secret in answer:
        raise ValueError("服务返回了授权凭证，结果不能交付。")
    return answer
