"""Select a declared controller operation using the recipient Bot's model."""

import json
from typing import Literal
from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from fastbot.capabilities.assistant.acp_adapter import resolve_assistant_acp_adapter
from fastbot.capabilities.connections import installed_connectors
from fastbot.runtime.models.client import configured_model, invoke_structured
from fastbot.runtime.models.model_router import ModelRequest, ModelUnavailable


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str
    arguments_json: str = Field(description="Tool arguments encoded as a JSON object string. Use '{}' for no arguments.")


class ReferencedMailQuery(BaseModel):
    """Read exactly the email referenced in this chat. Select the requested field."""
    model_config = ConfigDict(extra="forbid")
    field: Literal["content","sender","subject","date"] = "content"


def catalog(adapters):
    tools = {"conversation": "Ordinary chat, explanation, or analysis of supplied materials.",
             "unavailable": "A requested real action is unavailable, ambiguous, or needs a target."}
    for name, adapter in adapters.items():
        tools[f"{name}.connect"] = "Connect a new account using this connector; prompt for authorization."
        tools[f"{name}.check"] = "Verify whether this Bot can access its account now. Does not retrieve its records."
        for operation, schema in getattr(adapter, "operations", {}).items():
            tools[f"{name}.{operation}"] = schema.model_json_schema()
    return tools


def validate_call(call, adapters, request, *, referenced=False):
    if referenced:
        if call.tool == "imap.read_message":
            args = ReferencedMailQuery.model_validate_json(call.arguments_json)
            return {"tool": call.tool, "arguments": args.model_dump()}
        if call.tool != "unavailable":
            raise ValueError("请使用这条消息引用的邮件。")
    if call.tool not in catalog(adapters):
        raise ValueError("模型选择了未安装的工具。")
    args = json.loads(call.arguments_json)
    if not isinstance(args, dict):
        raise ValueError("工具参数必须是对象。")
    name, _, operation = call.tool.partition(".")
    schema = getattr(adapters.get(name), "operations", {}).get(operation)
    if schema:
        args = schema.model_validate(args, context={"request": request}).model_dump(mode="json", exclude_none=True)
    elif args:
        raise ValueError("这个工具不接受附加参数。")
    return {"tool": call.tool, "arguments": args}


def select_tool(state_dir, stores, task, cancel, model_factory=None):
    payload = task.payload
    bot_id = payload.get("bot_id", "analyst")
    ref = None
    if "chat_context" in payload:
        from fastbot.scheduling.conversations import Conversations
        ctx = payload["chat_context"]
        if ctx["inbound"] != task.task_id:
            raise ValueError("该会话已停止派单或 Bot 授权已变更。")
        ref = ctx.get("ref")
        call = Conversations(state_dir).planned_call(task.task_id, bot_id, ref)
        if call is not None:
            return validate_call(ToolCall(tool=call["tool"], arguments_json=json.dumps(call["arguments"])),
                                 installed_connectors(), payload["request"], referenced=bool(ref))
    card = stores.registry().get(bot_id)
    adapters = installed_connectors()
    tools = {"imap.read_message": ReferencedMailQuery.model_json_schema()} if ref else catalog(adapters)
    prompt = json.dumps({
        "request": payload["request"], "local_date": date.today().isoformat(), "bot": {"name": card.name, "duty": card.duty},
        "has_attached_material": bool(payload.get("snapshot_ids") or payload.get("document_manifest_id")),
        "saved_accounts": stores.queue().connection_inventory(bot_id), "tools": tools,
    }, ensure_ascii=False)
    system = (
        "Select the single tool that fulfills the user's intent. Interpret colloquial language and implied "
        "service in the context of the recipient Bot. For live external data always select its actual read tool, "
        "even without a saved account. The controller handles authorization. For permission/status only use check. "
        "Use connect only for setup. Use conversation only if the user wants no external action or live fact. "
        "If an external request cannot be fully satisfied, a required target/filter is missing or unsupported, "
        "or the user asks for multiple external operations, select unavailable. Do not invent targets or data. "
        "Never use any local tools, browse, or perform the request yourself. Output only a JSON tool call "
        'with keys tool and arguments_json (a JSON-encoded object string).'
    )
    explicit = payload.get("model_overrides", {}).get(bot_id)
    router = stores.model_router()
    routing = ModelRequest(f"select-tool:{task.task_id}", bot_id, required=frozenset({"structured"}),
                           tier=card.model_tier or "fast", priority=task.priority, explicit_model=explicit)
    acp = resolve_assistant_acp_adapter(state_dir, bot_id) if model_factory in (None, configured_model) else None
    if acp:
        model = None
        if router:
            try:
                model = router.prepare(routing, protocol="acp").spec.name
            except ModelUnavailable:
                if explicit:
                    raise
        data = acp.select_tool(system, prompt, model=model, cancel_event=cancel)
        call = ToolCall.model_validate(data)
    else:
        factory = model_factory or configured_model
        model = None if router else factory(fast=True)
        call = invoke_structured(model, ToolCall, [{"role": "system", "content": system},
                                                   {"role": "user", "content": prompt}], routing=routing, router=router)
    return validate_call(call, adapters, payload["request"], referenced=bool(ref))
