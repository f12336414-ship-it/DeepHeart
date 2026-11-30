"""Resolve the verified account owner for a web, private-channel or local task."""

import re

from .conversations import Conversations


def task_binding(root, task, *, chat_db=None):
    payload = task.payload
    if "chat_context" in payload:
        if chat_db is None:
            binding = Conversations(root).authorized_binding(task.task_id, payload["bot_id"], distinguish_simulation=True)
        else:
            binding = Conversations.authorized_binding_in(chat_db, task.task_id, payload["bot_id"], distinguish_simulation=True)
        if not binding or payload["chat_context"].get("inbound") != task.task_id:
            raise PermissionError("原私聊对这个 Bot 的授权已失效。")
        return binding
    if "web_dialog" in payload:
        owner = payload["web_dialog"].get("owner", "")
        if not re.fullmatch("[0-9a-f]{64}", owner):
            raise PermissionError("无法确认网页用户。")
        return "web:" + owner
    return "local"
