"""Discover, propose, and use a capability on its original task."""

import json
import logging
import os
from threading import Event

from deepheart.capabilities import discovery
from deepheart.capabilities.mcp_accounts import check_before_call
from deepheart.runtime.models.model_router import BudgetLimit, ModelUnavailable
from .model_calls import ControllerModels
from deepheart.capabilities.registry import CapabilityRegistry, account_consent_note, permission_description
from deepheart.scheduling.capability_identity import capability_id
from deepheart.scheduling.task_ownership import task_binding
from .capability_planning import Selection, need_source, read_answer, select_candidate, upstream_evidence
from deepheart.runtime.state import relay_thread
from deepheart.runtime.storage.store import EffectNotStarted, IndeterminateEffect
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.scheduler import DeliveryCancelled, LeaseLost, TaskConflict, TaskSteered


def run_discovery(root, stores, queue, lease, stopping: Event):
    task = lease.task
    payload, bot = task.payload, task.payload["bot_id"]
    query = discovery.DiscoveryQuery.model_validate(payload["tool_call"]["arguments"])
    catalog = stores.skills()
    chat = payload.get("chat_context")
    binding = Conversations(root).authorized_binding(task.task_id, bot) if chat else None

    def allowed():
        card = stores.registry().get(bot)
        control = queue.control(lease)
        return (card.status == "active" and card.is_readonly_role and not control.cancel_requested and not control.steer_version
                and (chat is None or (binding and chat["inbound"] == task.task_id and
                                      Conversations(root).authorized_binding(task.task_id, bot) == binding)))

    registry = CapabilityRegistry(root)

    def result(summary, *, fulfilled, **evidence):
        data = dict(tool="capability.discover", summary=summary, fulfilled=fulfilled, **evidence)
        if fulfilled or query.intent == "inquire":
            return queue.finish(lease, data, steer_version=0)
        return queue.fail(lease, summary, steer_version=0, public_summary=summary)

    try:
        if not allowed():
            return queue.fail(lease, "当前任务的 Bot 授权已失效。")
        owner = task_binding(root, task)
        if payload.get("mcp_session"):
            bundle = payload["mcp_session"]["bundle"]
            pending = (task.pause_detail or {}).get("action", {})
            replacing = pending.get("kind") in {"enable_capability", "grant_capability"} and pending.get("registry") and task.approval
            if not replacing:
                registry.check(task.task_id, bundle, bot, owner)
            def session_allowed():
                registry.check(task.task_id, bundle, bot, task_binding(root, task))
                return allowed()
            from .mcp_session import advance_session, verify_session
            if payload["mcp_session"].get("check_result"):
                return verify_session(root, stores, queue, lease, query, stopping)
            with check_before_call(session_allowed):
                return advance_session(root, stores, queue, lease, query, stopping, session_allowed)
        models = ControllerModels.for_task(root, stores, task)
        detail = task.pause_detail or {}
        approval = task.approval or {}
        action = detail.get("action", {})
        if approval and (
            action.get("kind") in {"browser_login", "install_deps", "start_service", "enable_heartbeat", "continue_unlimited"}
            or (detail.get("kind") == "browser_login" and approval.get("kind") == "browser_login")
        ):
            from .muse import run_muse_solve_fallback
            return run_muse_solve_fallback(root, stores, queue, lease, stopping)
        if approval:
            expected = {"kind": "action_approval", "pause_version": task.pause_version,
                        "action_sha256": discovery.digest(action)}
            if approval.get("use_once") is True and action.get("registry") and action.get("kind") in {"enable_capability", "grant_capability"}:
                expected["use_once"] = True
            if (query.intent != "execute" or detail.get("kind") != "approval_required"
                    or action.get("kind") not in {"enable_capability", "grant_capability", "call_capability", "retry_discovery"} or action.get("task") != task.task_id
                    or approval != expected):
                return queue.fail(lease, "原安装申请已失效。")
        def execute(action, *, approved):
            candidate = action["candidate"]
            def live():
                registry.check(task.task_id, candidate, bot, task_binding(root, task))
                return allowed()
            with check_before_call(live):
                return execute_checked(action, approved=approved)

        def execute_checked(action, *, approved):
            candidate, arguments = action["candidate"], action["arguments"]
            ticket = action.get("registry")
            if action["kind"] in {"enable_capability", "grant_capability"} and ticket:
                registry.use(candidate, task, task_binding(root, task), ticket, approved=approved,
                             once=bool(approval.get("use_once")))
            registry.check(task.task_id, candidate, bot, task_binding(root, task))
            if action["kind"] in {"enable_capability", "grant_capability"} and candidate["kind"] == "account_mcp":
                return queue.transfer(lease, "light", checkpoint={
                    "mcp_session": {"bundle": candidate, "completed": [], "steps": []}})
            if action["kind"] == "call_capability":
                from .mcp_session import execute_write, pause_unstarted_write
                if candidate.get("access") != "write" or query.requires != "write" or not allowed():
                    return result("本次任务没有这项写入授权。", fulfilled=False)
                def write(begin):
                    if not allowed():
                        raise DeliveryCancelled("当前会话授权已变化。")
                    registry.check(task.task_id, candidate, bot, task_binding(root, task))
                    return discovery.use_remote(root, candidate, arguments, binding=binding, before_write=begin)
                try:
                    receipt = execute_write(queue, lease, stores.effects(), "capability-write/" + task.task_id,
                                            action, write)
                except EffectNotStarted:
                    return pause_unstarted_write(queue, lease)
                except (DeliveryCancelled, TaskSteered):
                    return queue.fail(lease, "任务已取消或变更，写入未开始。")
                except IndeterminateEffect:
                    reason = "服务的写入结果尚未核实。请核对服务方记录，本任务不会重复发送。"
                    return queue.fail(lease, reason, public_summary=reason)
                return result("服务已返回执行回执：\n" + receipt, fulfilled=True, source=candidate["source"])
            if candidate["kind"] in {"local_document", "document"} and query.requires == "guidance":
                skill = registry.skill(candidate, catalog)
                if skill is None or skill.sha256 != action["content_sha256"] or not allowed():
                    return result("技能内容或授权已变化，需要重新确认。", fulfilled=False)
                catalog.enable_document(relay_thread(task.task_id), bot, skill, stopping)
                return queue.transfer(lease, "light", checkpoint={"kind": "assistance",
                                      "tool_call": {"tool": "conversation", "arguments": {}}})
            if candidate["kind"] == "mcp" and candidate.get("access") == query.requires == "write" and allowed():
                discovery.use_remote(root, candidate, binding=binding)  # Verify without making a tool call.
                execution = {**action, "kind": "call_capability"}
                summary = (f"{candidate['name']} 已核验。是否向 {candidate['endpoint']} 执行以下写入？\n"
                           + json.dumps(arguments, ensure_ascii=False))
                return queue.pause(lease, {"kind": "approval_required", "action": execution,
                                           "action_sha256": discovery.digest(execution), "summary": summary})
            if candidate["kind"] == "mcp" and candidate.get("access") == query.requires == "read" and allowed():
                answer = discovery.use_remote(root, candidate, arguments)
                artifact = stores.artifacts().put(relay_thread(task.task_id), "mcp-result.txt", answer.encode())
                return result(read_answer(root, models, payload["request"], answer, stopping), fulfilled=True,
                              source=candidate["source"], revision=candidate["revision"], result_artifact=artifact)
            return result("申请中的工具与当前任务所需权限不匹配。", fulfilled=False)

        if approval and action["kind"] != "retry_discovery":
            return execute(action, approved=True)

        public_service = payload.get("approved_catalog_query")
        installed = registry.registered(query)
        if installed and query.requires == "guidance":
            candidates, leads, checked, errors = installed, [], ["本机注册中心"], []
        else:
            # The MCP publisher negotiates the live contract before we compare the registered fingerprint.
            candidates, leads, checked, errors = discovery.search_catalogs(
                root, query, catalog, binding, **({"public_service": public_service} if public_service else {}))
            known = {capability_id(item) for item in installed}
            candidates.sort(key=lambda c: capability_id(c) not in known)
        if len(candidates) == 1 and candidates[0]["kind"] == "account_mcp":
            choice = Selection(index=0)
        else:
            choice = select_candidate(root, models, payload["request"], candidates, stopping) if candidates else Selection()
        if choice.index is None or choice.index >= len(candidates):
            op = query.operation
            evidence = upstream_evidence(root, models, query, leads, stopping) if leads else None
            if evidence:
                summary = f"{evidence['finding']} 当前 Bot 还没跑通「{op}」。\n{evidence['source']}"
            elif leads:
                summary = f"查到与「{op}」相关的候选 {leads[0]['name']}，还未验证它能在当前 Bot 上完成这项操作。"
            else:
                summary = f"现有工具和已查目录里，还没找到能完成「{op}」的方案。"
            if errors:
                summary += " 暂时未能核查：" + "、".join(errors) + "。"
                if query.intent == "inquire" and not checked and not leads:
                    return queue.fail(lease, summary, public_summary=summary, steer_version=0)
            if query.intent == "execute":
                if (
                    query.requires != "write"
                    and os.environ.get("DEEPHEART_MUSE_AUTOSOLVE", "").strip().lower() in {"1", "true", "yes", "on"}
                ):
                    from .muse import run_muse_solve_fallback
                    return run_muse_solve_fallback(
                        root, stores, queue, lease, stopping, discovery_note=summary, leads=leads
                    )
                return need_source(queue, lease, query, summary, leads)
            return result(summary, fulfilled=False, sources=checked, candidates=[item["name"] for item in leads],
                          evidence=evidence, errors=errors)
        candidate = candidates[choice.index]
        arguments = json.loads(choice.arguments_json)
        if not isinstance(arguments, dict) or len(json.dumps(arguments, ensure_ascii=False)) > 1200:
            return result("这次工具参数无法在对话中完整展示，请缩小这次操作的范围。", fulfilled=False)
        content_sha = None
        skill = None
        if candidate["kind"] in {"document", "local_document"}:
            skill = registry.skill(candidate, catalog)
            if skill is None or arguments:
                raise ValueError("无可用的技能文档")
            content_sha = skill.sha256
        elif candidate["kind"] == "mcp" and query.intent == "execute":
            from jsonschema import validate
            validate(arguments, candidate["schema"])
        registry.observe(candidate, skill)
        ticket = registry.ticket(candidate, bot, owner)
        if query.intent == "inquire":
            return result(f"查到了可用的 {candidate['name']}，可以用于「{query.operation}」。来源：{candidate['source']}",
                          fulfilled=False, capability_available=True, source=candidate["source"])
        action = {"kind": "enable_capability", "task": task.task_id, "name": candidate["name"],
                  "source": candidate["source"], "candidate": candidate, "arguments": arguments,
                  "content_sha256": content_sha}
        action["registry"] = ticket
        if ticket["granted"]:
            return execute(action, approved=False)
        bot_name = stores.registry().get(bot).name
        if ticket["status"] == "registered":
            action["kind"] = "grant_capability"
            summary = f"{candidate['name']} 已登记。允许「{bot_name}」今后在这里为你使用该版本吗？"
        else:
            summary = f"找到 {candidate['name']}。是否登记，并允许「{bot_name}」今后在这里为你使用该版本？"
        summary += f"\n来源：{candidate['source']}\n权限：{permission_description(candidate)}\n版本：{(content_sha or candidate['revision'])[:12]}"
        if candidate["kind"] == "account_mcp":
            summary += "\n" + account_consent_note(owner, ticket)
        else:
            summary += "\n也可以选择仅本次。"
        if arguments:
            summary += "\n服务地址：" + candidate["endpoint"] + "\n拟提交：" + json.dumps(arguments, ensure_ascii=False)
        proposal = {"kind": "approval_required", "action": action, "action_sha256": discovery.digest(action),
                    "summary": summary}
        if query.requires == "read" and candidate.get("access") == "read":
            return queue.wait_for_read_registration(lease, proposal)
        return queue.pause(lease, proposal)
    except (BudgetLimit, ModelUnavailable) as exc:
        reason = "当前模型预算或配置无法继续此任务，请在控制台检查模型配置。"
        return queue.fail(lease, str(exc), public_summary=reason, steer_version=0)
    except PermissionError as exc:
        return queue.fail(lease, str(exc), public_summary=str(exc), steer_version=0)
    except (LeaseLost, TaskConflict):
        raise
    except Exception as exc:
        # Internal details may contain provider data; only the class is kept in the operator error.
        logging.getLogger(__name__).warning("capability workflow %s interrupted (%s)", task.task_id, type(exc).__name__)
        if query.intent == "execute" and queue.delivery(task.task_id) is None:
            return need_source(queue, lease, query, "工具查询或执行结果的核验暂未成功，已取得的回执会保留。")
        summary = "本次未能验证技能或工具，原操作未执行成功。"
        return queue.fail(lease, f"{summary} ({type(exc).__name__})", public_summary=summary, steer_version=0)
