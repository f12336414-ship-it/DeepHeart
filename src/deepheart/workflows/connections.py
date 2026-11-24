"""Run service discovery and keep operator authorization separate from task text."""

import hashlib
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import InvalidToken
from deepheart.capabilities.connections import (
    ConnectionPlan, ConnectionUnavailable, VerifiedAccount, IssueLookupError, installed_connectors,
)
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.capabilities.mailbox import MailboxReadError
from deepheart.scheduling.scheduler import Task, TaskConflict, TaskLease, TaskQueue
from .dialogue import prior_turns, user_request_scope


def _receipt(plan: ConnectionPlan, verified: VerifiedAccount) -> dict:
    return {"provider": plan.provider, "endpoint": plan.endpoint, "proof": verified.proof,
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "summary": f"{plan.provider} 已连接。{verified.proof}。"}


def _execute(adapter, plan, account, secret, call, *, chat=False):
    _, operation = call["tool"].split(".", 1)
    if operation in ("connect", "check"):
        verified = adapter.verify(plan, account, secret)
        result = _receipt(plan, verified)
        if operation == "check":
            result.update(available=True, summary=f"可以。刚刚验证了 {plan.provider} 的连接，{verified.proof}。")
    else:
        schema = getattr(adapter, "operations", {}).get(operation)
        if schema is None:
            raise ConnectionUnavailable("连接器已不再提供所选工具。")
        args = schema.model_validate(call["arguments"])
        verified, data = getattr(adapter, operation)(plan, account, secret, args)
        if not data.get("proof") or not data.get("summary"):
            raise ConnectionUnavailable("工具没有返回可验证的操作结果。")
        result = {**_receipt(plan, verified), **data}
    result["tool"] = call["tool"]
    if call["tool"] == "imap.read_inbox":
        uids = result.pop("uids", [])
        validity = result.pop("uidvalidity", None)
        if chat and uids:
            result["mail_source"] = {
                "provider": plan.provider, "account": _account_key(verified.identity), "endpoint": plan.endpoint,
                "username_format": plan.username_format, "validity": validity, "uids": uids,
            }
    return verified, result


def run_connection(queue: TaskQueue, lease: TaskLease, state_dir: Path) -> Task:
    task = lease.task
    payload = task.payload
    call = payload["tool_call"]
    if "chat_context" in payload:
        from deepheart.scheduling.conversations import Conversations
        chat = Conversations(state_dir)
        ctx = payload["chat_context"]
        if ctx["inbound"] != task.task_id or not chat.authorized(ctx["inbound"],payload["bot_id"]):
            return queue.fail(lease,"当前私聊的 Bot 授权已停用。")
    if call["tool"] == "imap.read_message":
        from deepheart.capabilities.notifications.mail import _granted_inbox
        from deepheart.capabilities.mailbox import read_message
        try:
            if "chat_context" in payload:
                src = chat.mail_source(ctx["inbound"],payload["bot_id"],ctx["ref"])
            else:
                args = call["arguments"]
                visible = next((r for r in queue.web_turns(task.task_id) if r["turn_id"] == args["turn_id"]
                                and r["bot"] == payload["bot_id"] and r["listed_mail"]), None)
                if not visible or not 1 <= args["position"] <= visible["listed_mail"]:
                    raise ValueError("当前会话没有这封邮件的授权引用。")
                original = queue.get(visible["turn_id"]).result["mail_source"]
                src = {**original, "bot": visible["bot"], "original_validity": original["validity"],
                       "uid": original["uids"][args["position"] - 1]}
            plan = ConnectionPlan(src["provider"],src["endpoint"],"只读",username_format=src["username_format"])
            with _granted_inbox(state_dir,src["bot"],src["provider"],src["account"],plan) as (_,client,folder):
                result = read_message(client,folder,validity=src["original_validity"],uid=src["uid"],
                                      field=call["arguments"]["field"])
        except (ConnectionUnavailable, MailboxReadError, ValueError) as exc:
            return queue.fail(lease,str(exc),steer_version=0)
        return queue.finish(lease,result,steer_version=0)
    if call["tool"] == "unavailable":
        return queue.fail(lease, "现有工具无法完整执行这个请求，或缺少要查询的目标。")
    if call["tool"] == "csdn.search_articles":
        from deepheart.capabilities.browser.browser import search_csdn
        from deepheart.runtime.sandbox import ToolBlockedError, ToolExecutionError
        try:
            result = search_csdn(state_dir, call["arguments"]["query"], None)
        except (OSError, ValueError, ToolBlockedError, ToolExecutionError) as exc:
            return queue.fail(lease, f"CSDN 浏览器无法启动：{exc}")
        if result.get("status") != "completed" or not result.get("title") or not result.get("url"):
            return queue.fail(lease, result.get("error") or "CSDN 没有返回可核验的文章标题。")
        return queue.finish(lease, {"tool": call["tool"], "title": result["title"], "url": result["url"],
                                    "summary": result["title"] + "\n" + result["url"],
                                    "proof": result.get("source") or "CSDN 搜索结果"}, steer_version=0)
    name, operation = call["tool"].split(".", 1)
    adapters = installed_connectors()
    adapter = adapters.get(name)
    if adapter is None:
        return queue.fail(lease, "任务所选的连接器已停用。")
    if call["tool"] == "imap.read_inbox":
        try:
            turns = prior_turns(state_dir, queue, task)
            scope = user_request_scope(turns, payload["request"])
            provider, address = adapter.search_scope(call["arguments"].get("mailbox"), scope)
        except ConnectionUnavailable as exc:
            return queue.fail(lease, str(exc))
    else:
        provider = adapter.match(payload["request"]) or getattr(adapter, "default_provider", "")
        hint = getattr(adapter, "requested_account", None)
        address = hint(payload["request"]) if hint else None
    if not provider and operation != "connect":
        saved = [row["provider"] for row in queue.connection_inventory(payload["bot_id"]) if row["connector"] == name]
        if len(saved) > 1:
            return queue.pause(lease, {"kind": "connection_discovery", "summary": "这个 Bot 有多个已授权服务，请在查询中指定账号。"})
        if saved:
            provider = saved[0]
        elif operation == "check":
            return queue.finish(lease, {"tool": call["tool"], "available": False, "summary": "这个 Bot 还没有匹配的账号授权。"}, steer_version=0)
    if not provider and callable(getattr(adapter, "identify", None)):
        identified = task.approval or {}
        if identified.get("kind") != "connection_identification" or identified.get("connector") != name:
            return queue.pause(lease, {"kind": "connection_identification", "connector": name,
                                       "account_label": adapter.identification_label, "summary": "填写账号后，DeepHeart 会查找服务并继续原任务。"})
        provider = identified["provider"]
    choices = [(name, adapter)]
    if operation == "connect" and provider:
        choices.extend((other, item) for other, item in adapters.items()
                       if other != name and item.match(payload["request"]) == provider)
    for name, adapter in choices:
        try:
            plan = adapter.discover(provider)
            break
        except ConnectionUnavailable as exc:
            failure = str(exc)
    else:
        return queue.pause(lease, {"kind": "connection_discovery", "summary": failure})
    call = {**call, "tool": f"{name}.{operation}"}
    detail = {"kind": "connection_authorization", "connector": name, "plan": asdict(plan), "tool_call": call,
              "summary": f"请授权{plan.scope}，授权后会继续执行原任务。"}
    if operation == "connect":
        return queue.pause(lease, detail)
    grants = queue.connection_grants(payload["bot_id"], name, provider)
    if address:
        key = _account_key(address)
        grants = {key: grants[key]} if key in grants else {}
    if len(grants) > 1:
        message = f"{provider} 有多个已授权账号，请指定要使用的账号。"
        return queue.pause(lease, {"kind": "connection_discovery", "summary": message})
    if not grants and operation == "check":
        return queue.finish(lease, {"tool": call["tool"], "available": False, "summary": "这个 Bot 没有该账号的授权。"}, steer_version=0)
    if not grants and operation != getattr(adapter, "public_operation", None):
        return queue.pause(lease, detail)
    account = secret = ""
    account_key = None
    if grants:
        (account_key, encrypted), = grants.items()
        try:
            endpoint, account, secret = GrantCipher(state_dir).open(payload["bot_id"], name, provider, account_key, encrypted)
        except (InvalidToken, ValueError):
            return queue.pause(lease, {**detail, "summary": "本机无法解密已保存的授权，请重新授权。"})
        if endpoint != plan.endpoint:
            return queue.pause(lease, {**detail, "summary": "服务地址发生变化，请重新授权。"})
    try:
        verified, result = _execute(adapter, plan, account, secret, call, chat=bool(payload.get("chat_context") or payload.get("web_dialog")))
        if account_key and _account_key(verified.identity) != account_key:
            raise ConnectionUnavailable("服务返回的身份发生变化，请重新授权。")
    except (MailboxReadError, IssueLookupError) as exc:
        return queue.fail(lease, str(exc), steer_version=0)
    except ConnectionUnavailable as exc:
        return queue.pause(lease, {**detail, "summary": str(exc)})
    return queue.finish(lease, result, steer_version=0)


def _account_key(account: str) -> str:
    return hashlib.sha256(account.encode()).hexdigest()


def identify_connection(queue: TaskQueue, task_id: str, version: int, account: str) -> Task:
    task = queue.get(task_id)
    detail = task.pause_detail or {}
    if task.status != "paused" or task.pause_version != version or detail.get("kind") != "connection_identification":
        raise TaskConflict("账号识别请求已失效。")
    name = detail["connector"]
    adapter = installed_connectors().get(name)
    if not callable(getattr(adapter, "identify", None)):
        raise ConnectionUnavailable("连接器已不可用。")
    provider = adapter.identify(account)
    return queue.resume(task_id, {"kind": "connection_identification", "connector": name,
                                  "provider": provider, "pause_version": version}, pause_version=version)


def authorize_connection(queue: TaskQueue, state_dir: Path, task_id: str, version: int,
                         account: str, secret: str) -> Task:
    task = queue.get(task_id)
    detail = task.pause_detail or {}
    if (task.status != "paused" or task.cancel_requested or task.pause_version != version
            or task.payload.get("kind") != "connection" or detail.get("kind") != "connection_authorization"):
        raise TaskConflict("本次授权已失效，请刷新任务。")
    if (not secret or len(secret) > 2048 or len(account) > 320
            or any(ord(c) < 32 or ord(c) == 127 for c in secret + account)):
        raise ConnectionUnavailable("授权信息无效。")
    name = detail["connector"]
    adapter = installed_connectors().get(name)
    if adapter is None:
        raise ConnectionUnavailable("连接器已不可用。")
    plan = ConnectionPlan(**detail["plan"])
    call = detail.get("tool_call")
    if not call:
        # Old pending forms predate pinned tool calls. Re-evaluate the original request before consuming credentials.
        from .connector_selection import select_tool
        from .runtime_stores import SQLiteRuntimeStores
        call = select_tool(state_dir, SQLiteRuntimeStores(state_dir), task, None)
        if call["tool"].partition(".")[0] != name:
            raise ConnectionUnavailable("所选工具与待授权的服务不一致，请重新派发。")
    account_hint = getattr(adapter, "requested_account", None)
    if call["tool"] == "imap.read_inbox":
        turns = prior_turns(state_dir, queue, task)
        scope = user_request_scope(turns, task.payload["request"])
        _, expected = adapter.search_scope(call["arguments"].get("mailbox"), scope)
    else:
        expected = account_hint(task.payload["request"]) if account_hint else None
    if expected and account_hint(account.strip()) != expected:
        raise ConnectionUnavailable("请使用查询中指定的邮箱地址授权。")
    try:
        verified, result = _execute(adapter, plan, account.strip(), secret, call, chat=bool(task.payload.get("chat_context") or task.payload.get("web_dialog")))
    except (MailboxReadError, IssueLookupError) as exc:
        raise ConnectionUnavailable(str(exc)) from None
    account_key = _account_key(verified.identity)
    ciphertext = GrantCipher(state_dir).seal(task.payload["bot_id"], name, plan.provider, account_key,
                                            [plan.endpoint, account.strip(), secret])
    return queue.finish_connection(task_id, version, connector=name, provider=plan.provider,
                                   account=account_key, ciphertext=ciphertext, result=result)
