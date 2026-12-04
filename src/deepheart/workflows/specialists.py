"""Authorize a new specialist on the original task before discovering or enabling its tools."""

from pydantic import BaseModel, ConfigDict, Field

from deepheart.bots.registry import BotCard, RegistryConflict
from deepheart.capabilities.discovery import digest
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import identity


def local_dispatch(payload):
    return (payload.get("choose_tool") and "chat_context" not in payload
            and not any(payload.get(k) for k in ("memory_repo", "snapshot_ids", "document_manifest_id", "model_overrides")))


def can_assign(payload):
    return (local_dispatch(payload) and payload.get("entry_bot") == payload.get("bot_id", "analyst")
            and not payload.get("routed_from"))


class Recipient(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    bot_id: str = Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_-]{0,63}$")
    name: str = Field(default="", max_length=64)
    duty: str = Field(default="", max_length=200)


def specialist_for(call, proposed=None):
    if call["tool"] == "conversation" or call["tool"].startswith(("document.", "muse.")):
        return None
    if call["tool"] == "capability.discover" and call["arguments"]["intent"] == "inquire":
        return None
    if proposed is not None:
        return proposed
    args = call["arguments"]
    if call["tool"] == "capability.discover" and args["intent"] == "execute" and args["requires"] != "guidance":
        service = args["service"]
        return Recipient(bot_id=f"auto-{service}", name=f"{service} 助手", duty=f"处理 {service} 的服务请求")
    return None


def private_recipient(recipient, binding):
    if not recipient.bot_id.startswith("auto-"):
        raise ValueError("只能为此私聊申请新的专用助手。")
    key = recipient.bot_id[:47] + "-" + identity("specialist", binding, recipient.bot_id)[:16]
    return recipient.model_copy(update={"bot_id": key})


def resolve_recipient(registry, recipient, *, create=False, registration=None):
    key = recipient.bot_id
    try:
        card = registry.get(key)
    except KeyError:
        if not create:
            raise
        if not key.startswith("auto-") or not recipient.name or not recipient.duty:
            raise ValueError("新 Bot 需要专属编号、名称和职责。")
        card = BotCard(key, recipient.name, recipient.duty,
                       "根据用户目标使用控制器提供的工具。缺少能力时申请安装，涉及外部写入时先确认。")
        try:
            card = registry.register(card, operation_id=registration or f"dispatch-specialist/{key}")
        except RegistryConflict:
            card = registry.get(key)
    if registration and not registry.registered_by(key, registration):
        raise ValueError("该编号已属于另一个助手，无法授权给此私聊。")
    if not card.is_readonly_role or card.status != "active" or card.lifecycle != "persistent":
        raise ValueError("目标 Bot 未启用或不属于只读团队。")
    return key


def assign_or_propose(root, registry, queue, lease):
    task = lease.task
    payload = task.payload
    recipient = Recipient.model_validate(payload["tool_call"]["recipient"])
    entry = payload["bot_id"]
    chat = Conversations(root) if "chat_context" in payload else None
    binding = None
    if chat:
        if payload["chat_context"] != {"inbound": task.task_id, "ref": None}:
            raise ValueError("此私聊任务不能转交。")
        binding = chat.specialist_binding(task.task_id, entry, recipient.bot_id)
        if not binding:
            raise ValueError("此私聊未授权入口 Bot 派单。")
    elif not can_assign(payload):
        raise ValueError("此任务不能变更接单 Bot。")

    action = {"kind": "create_specialist", "task": task.task_id, "entry": entry,
              "recipient": recipient.model_dump(), "binding": binding}
    if payload["tool_call"]["tool"] == "capability.discover":
        action["public_service"] = payload["tool_call"]["arguments"]["service"]
    fingerprint = digest(action)
    detail = task.pause_detail or {}
    approved = (detail.get("action") == action and detail.get("action_sha256") == fingerprint
                and task.approval == {"kind": "action_approval", "pause_version": task.pause_version,
                                      "action_sha256": fingerprint})
    if task.approval and not approved:
        raise ValueError("创建助手需要确认当前任务显示的申请。")
    registration = f"private-specialist/{binding}/{recipient.bot_id}" if chat else None
    control = queue.control(lease)
    if control.cancel_requested or control.steer_version:
        raise ValueError("任务已取消或目标已变化。")
    try:
        if chat and not approved:
            # Existing authorized peers are handed off by the inbox. A new binding needs its own decision.
            raise KeyError(recipient.bot_id)
        bot_id = resolve_recipient(registry, recipient, create=approved, registration=registration)
    except KeyError:
        if not recipient.bot_id.startswith("auto-") or not recipient.name or not recipient.duty:
            raise ValueError("缺少新助手的名称或职责。")
        scope = "并允许它接收本私聊的任务" if chat else ""
        summary = (f"要创建「{recipient.name}」{scope}吗？职责：{recipient.duty}。"
                   "确认后继续这条任务，查找所需的技能或 MCP。安装、登录和外部写入会分别提示。")
        if "public_service" in action:
            summary += f"\n公开目录查询词：{action['public_service']}"
        return queue.pause(lease, {"kind": "approval_required", "action": action,
                                   "action_sha256": fingerprint, "summary": summary})
    if chat:
        chat.assign_specialist(task.task_id, entry, bot_id, binding)
    return queue.assign_recipient(lease, bot_id)
