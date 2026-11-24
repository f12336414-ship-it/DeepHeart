"""Resolve prior dialogue on the controller; the model cannot choose its conversation scope."""

from deepheart.scheduling.conversations import Conversations


def prior_turns(root, queue, task):
    if task.payload.get("web_dialog"):
        return queue.web_turns(task.task_id)
    ctx = task.payload.get("chat_context")
    if ctx:
        store = Conversations(root)
        bot = task.payload["bot_id"]
        if ctx["inbound"] != task.task_id or not store.authorized(task.task_id, bot):
            raise ValueError("此会话的授权已变化。")
        return store.turns_for(task.task_id, bot=bot)
    return []


def user_request_scope(turns, request):
    """Validate connector targets against what the user said, including prior turns."""
    return "\n".join([*(turn["user"] for turn in turns), request])
