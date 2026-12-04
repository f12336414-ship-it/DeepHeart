"""Resolve prior dialogue on the controller; the model cannot choose its conversation scope."""

from deepheart.scheduling.conversations import Conversations


DIRECT_ANSWER_ROUTING = (
    "Route according to what the user wants on this turn. Keep the current Bot and select conversation "
    "with empty arguments for a text answer based on general knowledge, facts supplied in the message "
    "or the visible dialogue. This includes teaching how something works, arithmetic, drafting, translation, "
    "summarizing and restructuring text. A named app or file format can simply be the topic being discussed. "
    "If the requested item is ambiguous or its source text is missing, ask for just that item in the user's "
    "language. Use the clarification step and omit optional preferences or unrelated materials. "
    "A draft or table in this chat is a text answer. Creating a downloadable file or actually sending a message "
    "requires a matching operation. When the answer depends on an attachment's contents, read that file "
    "with an authorized tool. When the user asks what materials to send, answer about the current channel "
    "and invite only the missing materials; wait to create the final deliverable. "
    "The current bot's saved role instructions apply across conversations. They describe intended behavior, "
    "not proof that a subscription exists or a message was sent. For notification settings, missing alerts "
    "or actual proactive sends, select notifications.status and use the verified scan and delivery records. "
    "notification_bots lists authorized Bots with an active subscription visible to this user. "
    "Prefer the relevant one when the user has not explicitly selected a different Bot. "
    "Use an existing authorized Bot for this built-in capability; do not propose a new specialist. "
    "For current facts, account contents and external actions, choose an actual tool. Discover a capability "
    "only when the requested action lacks a suitable tool, or the user explicitly asks to find a skill or tool. "
    "For discovery, distinguish asking for help doing a task from asking for information about a feature. "
    "A personal goal or delegated outcome, even expressed as a question such as 'could you help me', is "
    "intent=execute. The controller will request consent at each required step. Use inquire only when "
    "the user wants an explanation of availability and did not ask you to achieve an outcome. "
    "You also have Muse capabilities to plan and fulfill open-ended goals instead of refusing them: "
    "use muse.create_bot to create or update a custom-persona Bot; use muse.schedule_heartbeat or "
    "muse.manage_heartbeats for periodic proactive messages (approval-gated); use muse.web_search for "
    "open-ended web/GitHub research; use muse.sandbox_code to write and test code in a personal sandbox; "
    "use muse.manage_service to check status/logs/stop or request approval for install_deps/start; "
    "use muse.run_custom_tool when custom_tools already lists a matching tool built by this Bot; "
    "use muse.solve when an open-ended website/read/automation goal (like browsing X, Bilibili, Reddit, "
    "or building & running a new capability) lacks a built-in connector so the Bot can iterate, open a "
    "browser or write scripts, request login/install approval if needed, and save a reusable tool; "
    "and use muse.plan for creating a new custom Bot plus heartbeat/code end-to-end."
)


def routing_role(card):
    return {"name": card.name, "duty": card.duty, "version": card.version, "instructions": card.system_prompt}


def notification_bots(root, binding, allowed):
    from deepheart.scheduling.notifications import Notifications
    if not (root / "notifications.sqlite").is_file():
        return []
    return sorted(Notifications(root).subscribed_bots(binding).intersection(allowed))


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
