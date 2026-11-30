"""Installed workflow instructions and the controller-owned dependencies they may use."""

import hashlib
import re
from copy import deepcopy
from importlib.resources import files

import yaml
from cryptography.fernet import InvalidToken

from deepheart.bots.registry import BotRegistry
from deepheart.bots.skills.skill_catalog import ReadOnlySkill, documentation_skill_metadata
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.task_ownership import task_binding
from deepheart.scheduling.scheduler import queue_for
from .browser.liepin_attachment import desktop
from .liepin_projects import ENDPOINT as LIEPIN_MCP
from .mcp_accounts import digest


# A bundled document names approved integrations. It cannot specify a program,
# arbitrary network destination, or desktop command to run.
_RUNTIMES = {"liepin-projects": "DeepHeart worker 与配对的 Windows 桌面"}
_DEPENDENCIES = {
    "liepin.account-mcp": {"kind": "account_mcp", "provider": "liepin", "endpoint": LIEPIN_MCP,
                           "tools": ["my-resume"], "label": "猎聘账号 MCP（读取简历）"},
    "liepin.windows-projects": {"kind": "paired_desktop", "provider": "liepin", "surface": "windows",
                                "scope": "project_desktop", "site": "c.liepin.com",
                                "label": "此任务配对的 Windows 猎聘简历窗口"},
}


def _bundle(name):
    if name not in _RUNTIMES:
        raise KeyError("没有这个随包工作流。")
    body = files(__package__).joinpath("skills", name, "SKILL.md").read_bytes().decode("utf-8")
    declared_name, description = documentation_skill_metadata(body)
    header = yaml.safe_load(body.split("---", 2)[1])
    compatibility = header.get("compatibility")
    keys = compatibility.split() if isinstance(compatibility, str) else []
    if declared_name != name or not keys or len(set(keys)) != len(keys) or any(k not in _DEPENDENCIES for k in keys):
        raise ValueError("工作流声明的运行依赖无效。")
    dependencies = [deepcopy(_DEPENDENCIES[k]) for k in keys]
    version = hashlib.sha256(body.encode()).hexdigest()
    source = "deepheart:workflow/" + name
    skill = ReadOnlySkill(name, description, body, version, source, "DeepHeart", version)
    candidate = {"kind": "local_document", "provider": "DeepHeart", "name": name, "description": description,
                 "revision": version, "source": source, "runtime": _RUNTIMES[name], "dependencies": dependencies,
                 "permission": "使用已配对的简历窗口和已授权的账号，每次写入需单独确认"}
    return candidate, skill


def bundled_skills():
    """Read package resources only. Listing a skill never accesses a browser or an account."""
    return tuple(_bundle(name) for name in _RUNTIMES)


def _account_ready(root, queue, task, registry, binding, dependency):
    bundle = task.payload.get("mcp_session", {}).get("bundle") or {}
    operations = bundle.get("operations", {})
    if (bundle.get("kind") != "account_mcp" or bundle.get("provider") != dependency["provider"]
            or bundle.get("endpoint") != dependency["endpoint"]
            or bundle.get("revision") != digest({k: v for k, v in bundle.items() if k != "revision"})
            or any(name not in operations or operations[name].get("receipt") for name in dependency["tools"])):
        raise PermissionError("当前任务缺少工作流指定的账号 MCP 或只读工具。")
    bot = task.payload["bot_id"]
    if registry.check(task.task_id, bundle, bot, binding) is None:
        ticket = registry.ticket(bundle, bot, binding)
        if ticket and ticket["status"] != "registered":
            raise PermissionError("原任务的账号 MCP 未启用。")
    sealed = queue.mcp_grant(task.task_id, bundle["revision"])
    if sealed:
        try:
            endpoint, version, secret = GrantCipher(root).open(bot, "account_mcp", bundle["provider"], task.task_id, sealed)
        except (ValueError, InvalidToken):
            raise PermissionError("此账号授权与原任务不一致。") from None
        if endpoint != bundle["endpoint"] or version != bundle["revision"] or not secret:
            raise PermissionError("此账号授权对应的版本或服务已变化。")
    elif not registry.saved_account(task, bundle, binding):
        raise PermissionError("请为当前用户和 Bot 完成账号 MCP 登录授权。")


def _desktop_ready(task, dependency):
    pairing = task.payload.get("mcp_session", {}).get(dependency["scope"]) or {}
    fingerprint = pairing.get("fingerprint", "")
    if not re.fullmatch("[0-9a-f]{64}", fingerprint) or not pairing.get("file"):
        raise PermissionError("请先为原任务配对已登录的简历窗口和附件。")
    # This verifies the currently visible account/tab/attachment through the trusted adapter.
    view = desktop("attachment-controls", fingerprint=fingerprint)
    if (view.get("site") != dependency["site"] or view.get("fingerprint") != fingerprint
            or view.get("source") != pairing["file"]):
        raise PermissionError("窗口、账号或附件与原任务的配对不同。")


def check_workflow(root, task, workflow_name, *, registry, binding_for=task_binding):
    """Return verified instructions. A paired legacy task can use its own workflow once."""
    candidate, skill = _bundle(workflow_name)
    queue = queue_for(root)
    current = queue.get(task.task_id)
    bot = current.payload["bot_id"]
    card = BotRegistry(root / "relay.sqlite").get(bot)
    if (current.status not in {"paused", "queued", "running"} or current.cancel_requested
            or card.status != "active" or not card.is_readonly_role
            or any(task.payload.get(key) != current.payload.get(key)
                   for key in ("bot_id", "chat_context", "web_dialog", "mcp_session"))):
        raise PermissionError("原任务、Bot 或工作流配对已变化。")
    binding = binding_for(root, current)
    ticket = registry.ticket(candidate, bot, binding)
    if ticket is None:
        registry.load_installed()
        ticket = registry.ticket(candidate, bot, binding)
    if not ticket or ticket["status"] != "registered":
        raise PermissionError("请先在注册中心登记当前版本的工作流 Skill。")
    use = registry.check(current.task_id, candidate, bot, binding)
    needs_private_pairing = not use and not ticket["granted"]
    has_desktop = any(dep["kind"] == "paired_desktop" for dep in candidate["dependencies"])
    if needs_private_pairing and (not has_desktop or ticket["epoch"] or ticket["generation"] > 1):
        raise PermissionError("工作流授权已撤销或版本已替换，请重新确认。")
    for dependency in candidate["dependencies"]:
        if dependency["kind"] == "account_mcp":
            _account_ready(root, queue, current, registry, binding, dependency)
        elif dependency["kind"] == "paired_desktop":
            _desktop_ready(current, dependency)
        else:
            raise PermissionError("当前 worker 无法验证这项运行依赖。")
    if binding != binding_for(root, current):
        raise PermissionError("原任务的用户绑定已变化。")
    if use:
        registry.check(current.task_id, candidate, bot, binding)
    else:
        # A verified per-task desktop pairing can pin this execution only. It never
        # creates a reusable user grant and it cannot resurrect a revoked grant.
        once = not ticket["granted"]
        registry.use(candidate, current, binding, ticket, approved=once, once=once)
    return skill
