"""Pair an owner's desktop once, retain both the platform's confirmation and its readback."""

import time

from deepheart.capabilities.browser import liepin_attachment
from deepheart.capabilities.mcp_accounts import digest
from deepheart.runtime.state import relay_thread
from deepheart.runtime.storage.store import IndeterminateEffect
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.scheduler import TaskConflict, queue_for
from .record_review import visible_record


def _proposal(action, summary):
    return {"kind": "approval_required", "action": action, "action_sha256": digest(action), "summary": summary}


def pair_desktop(root, key, version):
    queue = queue_for(root)
    task = queue.get(key)
    bundle = (task.payload.get("mcp_session") or {}).get("bundle", {})
    if (bundle.get("provider") != "liepin" or task.status != "paused" or task.pause_version != version
            or (task.pause_detail or {}).get("action", {}).get("kind") != "review_record"
            or (task.payload.get("chat_context") and not Conversations(root).authorized(key, task.payload["bot_id"]))):
        raise TaskConflict("此任务未在等待猎聘简历审核。")
    source = liepin_attachment.desktop("attachment-menu")
    if not source.get("available"):
        raise ValueError("该附件当前没有可用的同步操作。")
    action = {"kind": "sync_attachment", "phase": "sync", "task": key, "endpoint": "https://c.liepin.com/resume/edit",
              "file": source["source"], "target": source["fingerprint"], "before": source["record_digest"]}
    label = " · ".join(source["details"][:3])
    summary = (f"附件：{label}\n目标：当前猎聘账号的在线简历。是否执行猎聘的「同步至在线简历」？"
               "平台将解析该文件，已有栏目可能被更新或覆盖。完成后把线上内容交给你审查，岗位匹配仍会暂停。")
    return queue.pair_record_import(key, version, _proposal(action, summary))


def _readback(target, before, acknowledged):
    for _ in range(3):
        view = liepin_attachment.desktop("result", fingerprint=target)
        if view.get("status") == "dialog":
            return view
        if view.get("record", "").strip() and (acknowledged or view["record_digest"] != before):
            return view
        time.sleep(1)
    return {}


def run_import(root, stores, queue, lease, allowed):
    task = lease.task
    detail = task.pause_detail or {}
    state = task.payload["mcp_session"].copy()
    action = detail.get("action") or {}
    if (task.approval != {"kind":"action_approval","pause_version":task.pause_version,"action_sha256":digest(action)}
            or action.get("task") != task.task_id or action.get("kind") != "sync_attachment"
            or state["bundle"]["provider"] != "liepin" or not allowed()):
        raise TaskConflict("本次同步需要原任务中对指定附件的确认。")
    phase = action["phase"]
    target, before = action["target"], action["before"]
    operation = f"liepin-attachment/{task.task_id}/{target}/{phase}"
    # A second confirmation is for the provider's actual dialog. A retry only reads the online result.
    queue.reserve_delivery(lease, action, steer_version=0)
    try:
        sent = stores.effects().execute(operation, action, lambda _: liepin_attachment.desktop(
            phase, fingerprint=target, baseline=before if phase == "sync" else None, dialog=action.get("dialog_digest")))
    except IndeterminateEffect:
        sent = {}
    view = sent if sent.get("status") == "dialog" else _readback(target, before, sent.get("status") == "acknowledged")
    if view.get("status") == "dialog" and phase == "sync":
        next_action = {**action, "phase":"confirm", "dialog_digest":view["dialog_digest"]}
        pending = _proposal(next_action, f"猎聘对《{action['file']}》显示以下确认内容：\n{view['dialog']}\n是否提交这次同步？")
        return queue.transfer(lease, "light", confirmed_delivery=action, checkpoint={"mcp_session": {
            **state, "desktop_prompt": pending}})
    if view.get("record") and view.get("status") != "dialog":
        record = visible_record(view["record"])
        document = stores.artifacts().put(relay_thread(task.task_id), "liepin-online-after-sync.txt", record.encode())
        evidence = {"source": action["file"], "target": target, "record_digest": view["record_digest"],
                    "snapshot": document, "platform_receipt": sent.get("receipt"), "changed": view["record_digest"] != before}
        return queue.transfer(lease, "light", confirmed_delivery=action, checkpoint={"mcp_session": {
            **state, "desktop_sync": evidence, "desktop_prompt": None, "reviewed": None, "steps": [], "check_result": False}})
    return queue.pause(lease, {"kind":"external_reconciliation", "summary": "猎聘的同步结果仍待核对，原任务已暂停。请查看平台记录；助手已停止重复提交。"})
