"""Stage attachment projects on the original task and verify each approved change with Liepin."""
import asyncio
import json
import time

from deepheart.capabilities import liepin_projects as service
from deepheart.capabilities.browser.liepin_attachment import desktop
from deepheart.capabilities.discovery import publishers
from deepheart.capabilities.registry import CapabilityRegistry
from deepheart.capabilities.workflow_skills import check_workflow
from deepheart.capabilities.mcp_accounts import digest
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.runtime.state import relay_thread
from deepheart.runtime.storage.store import IndeterminateEffect
from deepheart.scheduling.task_ownership import task_binding
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.scheduler import TaskConflict, queue_for
from .capability_planning import _ask
from .record_review import record_pages, visible_record
from .resume_projects import explicit_period, extract_projects, suggest_periods
from .project_cards import compose_cards


def _account(root, queue, task):
    bundle = task.payload["mcp_session"]["bundle"]
    bot = task.payload["bot_id"]
    if (bundle["provider"] != "liepin" or bundle["endpoint"] != service.ENDPOINT or
            (task.payload.get("chat_context") and not Conversations(root).authorized(task.task_id, bot))):
        raise TaskConflict("原任务的猎聘授权已变化。")
    sealed = queue.mcp_grant(task.task_id, bundle["revision"])
    registry = CapabilityRegistry(root)
    binding = task_binding(root, task)
    registry.check(task.task_id, bundle, bot, binding)
    if not sealed:
        raise TaskConflict("旧任务没有保存原猎聘账号标识。请新建任务，重新核对简历后确认项目操作。")
    endpoint, version, secret = GrantCipher(root).open(bot, "account_mcp", "liepin", task.task_id, sealed)
    spec = publishers(root)["liepin"]
    if (endpoint != service.ENDPOINT or version != bundle["revision"] or
            spec["endpoint"] != endpoint or spec["session"] != bundle["account"]):
        raise TaskConflict("猎聘账号服务或授权版本已变化。")
    return spec, secret


def _action(action, summary):
    return {"kind": "approval_required", "action": action, "action_sha256": digest(action), "summary": summary}


def _fields(draft):
    fields = {k: v for k, v in draft.items() if k in {"name", "start", "end", "compName", "position", "descr", "duty", "achievement"}}
    if not fields.get("start") or not fields.get("end") or fields["end"] == "至今":
        raise ValueError("项目需要可提交的起止月份。")
    if draft.get("estimated"):
        fields["descr"] = (fields.get("descr", "") + "\n项目起止月份为估算。").strip()
    if any(len(fields.get(k, "")) > 1000 for k in ("descr", "duty", "achievement")):
        raise ValueError("项目正文超过猎聘字段限制。")
    return fields


def _dates(row):
    def month(key):
        value = row[key]
        return f"{value[:4]}.{value[4:]}"
    return f"{month('start')}–{month('end')}"


def stage_projects(root, key, version, *, estimate=False, pair_only=False):
    queue = queue_for(root)
    task = queue.get(key)
    if (task.status != "paused" or task.pause_version != version or
            (task.pause_detail or {}).get("action", {}).get("kind") != "review_record"):
        raise TaskConflict("原任务当前不在简历审核阶段。")
    _account(root, queue, task)
    source = desktop("attachment-controls")
    return queue.pair_project_window(key, version, {"file": source["source"], "fingerprint": source["fingerprint"],
                                                    "estimate": estimate}, start=not pair_only)


def _project_skill(root, task):
    registry = CapabilityRegistry(root)
    registry.load_installed()
    return check_workflow(root, task, "liepin-projects", registry=registry)


def prepare_projects(root, stores, queue, lease, stopping, allowed):
    from .model_calls import ControllerModels
    task = lease.task
    models = ControllerModels.for_task(root, stores, task)
    state = task.payload["mcp_session"]
    pairing = state["project_desktop"]
    if not allowed():
        raise TaskConflict("原会话的猎聘授权已变化。")
    skill = _project_skill(root, task)
    spec, secret = _account(root, queue, task)
    source = desktop("attachment-source", fingerprint=pairing["fingerprint"])
    pages = source["pages"]
    if source["source"] != pairing["file"] or not pages or len(pages) != source["page_count"] or not all(p.strip() for p in pages):
        raise ValueError("附件页数不完整。")
    artifacts = stores.artifacts()
    thread = relay_thread(task.task_id)
    source_id = artifacts.put(thread, "liepin-selected-attachment.txt", "\f".join(pages).encode())
    def ask(system, prompt, schema):
        instructions = skill.body + "\n\n" + system
        return _ask(root, models, instructions, prompt, schema, stopping)
    drafts = extract_projects(pages, ask)
    revision = asyncio.run(service.contract(spec))
    record = asyncio.run(service.call(spec, secret, revision, "my-resume", {}))
    screen = desktop("project-audit", fingerprint=pairing["fingerprint"])
    cards = {c["name"]: c for c in screen["projects"]}
    online = service.section(record)
    for draft in drafts:
        name = draft["name"]
        existing = service.find_project(online, name)
        if bool(existing) != (name in cards):
            raise ValueError("网页项目与猎聘账号记录不一致，请核对打开的窗口。")
        if existing:
            fields = cards[name]["fields"]
            start, end = explicit_period(f"{fields['startDate']}–{fields['endDate']}")
            if not start or not service.matches(existing, {"name": name, "start": start, "end": end}):
                raise ValueError("在线项目的起止月份尚未核对。")
            draft.update(start=start, end=end, estimated="项目起止月份为估算" in fields["desc"])
    if pairing.get("estimate"):
        drafts = suggest_periods(drafts, pages, ask)
    if any(not d.get("start") or not d.get("end") for d in drafts):
        return queue.pause(lease, {"kind": "clarification", "summary": "附件有项目缺少起止月份，请补充对应时间，或明确要求拟定标有估算的月份。"})
    drafts, coverage = compose_cards(drafts, pages, ask)
    audit = {"attachment_pages": len(pages), "source": source_id, "visible_before": {
        name: sum(service.canon(point) in service.canon(cards[name]["card"]) for point in points) if name in cards else 0
        for name, points in coverage.items()}, "points": coverage}
    audit_id = artifacts.put(thread, "liepin-card-audit.json", json.dumps(audit, ensure_ascii=False).encode())
    detail = project_proposal(task, artifacts, source_id, source, drafts, revision, record, audit=audit_id, coverage=coverage)
    return queue.pause(lease, detail, checkpoint={"mcp_session": {**state, "prepare_projects": False}})


def project_proposal(task, artifacts, source_id, source, drafts, revision, record, *, audit=None, coverage=None):
    key, thread = task.task_id, relay_thread(task.task_id)
    actual = service.section(record)
    operations, text, overview = [], [], []
    for draft in drafts:
        fields = _fields(draft)
        current = service.find_project(actual, fields["name"])
        if service.matches(current, fields):
            overview.append(f"已有相同内容 · {fields['name']}")
            continue
        name = "add-project-exp"
        if current:
            identifier = service.project_id(current)
            if identifier is None:
                raise ValueError("发现同名项目，但猎聘没有返回可核对的项目编号。")
            name = "modify-project-exp"
            fields["id"] = identifier
        operations.append({"tool": name, "fields": fields, "before": digest(service.canon(current or ""))})
        status = "更新" if current else "新增"
        label = f"{status} · {fields['name']} · {_dates(fields)}" + ("（估算）" if draft.get("estimated") else "")
        overview.append(label)
        text.append(label + "\n" + "\n".join(f"{title}：{fields[k]}" for k, title in
            (("compName", "公司"), ("position", "职务"), ("descr", "项目卡片"), ("duty", "项目职责"), ("achievement", "项目业绩")) if fields.get(k)))
    if not operations:
        snapshot = visible_record(record)
        ref = artifacts.put(thread, "liepin-verified-record.txt", snapshot.encode())
        summary = "附件内的项目均已在猎聘核对一致，请审查。\n" + "\n".join(overview)
        action = {"kind": "review_record", "task": key, "subject": "简历", "record_digest": digest(snapshot),
                  "snapshot": ref, "pages": len(record_pages(snapshot)), "preview_digest": digest(summary)}
    else:
        presentation = "\n\n".join(text)
        ref = artifacts.put(thread, "liepin-project-draft.txt", presentation.encode())
        plan = artifacts.put(thread, "liepin-project-actions.json", json.dumps(operations, ensure_ascii=False).encode())
        action = {"kind": "write_projects", "task": key, "subject": "项目草稿", "snapshot": ref, "plan": plan,
                  "pages": len(record_pages(presentation)), "source": source_id, "file": source["source"],
                  "tool_revision": revision, "account_revision": task.payload["mcp_session"]["bundle"]["revision"]}
        if audit:
            action["card_audit"] = audit
        summary = (f"按猎聘附件《{source['source']}》整理了以下项目。\n" + "\n".join(overview)
                   + "\n\n请审查。确认即授权助手仅在当前猎聘账号写入以上项目，写完逐条读回。")
        if any(d.get("estimated") for d in drafts):
            summary += "估算月份也会在对应项目的线上描述中注明。"
        if coverage:
            summary += f"\n卡片会展示附件的 {sum(map(len, coverage.values()))} 条工作要点；保存后助手会重新打开网页核对。"
    return _action(action, summary)


def run_projects(root, stores, queue, lease, allowed):
    task = lease.task
    gate = task.pause_detail["action"]
    is_recheck = gate["kind"] == "check_projects"
    action = gate["write_action"] if is_recheck else gate
    if (gate["task"] != task.task_id or action.get("task") != task.task_id or action.get("kind") != "write_projects"
            or task.approval != {"kind": "action_approval", "pause_version": task.pause_version, "action_sha256": digest(gate)}
            or task.payload["mcp_session"]["bundle"]["revision"] != action["account_revision"] or not allowed()):
        raise TaskConflict("本次项目操作需要对原账号、原草稿的明确确认。")
    if is_recheck and queue.delivery(task.task_id) != action:
        raise TaskConflict("无对应的待核对项目提交。")
    if not is_recheck and task.payload["mcp_session"]["bundle"].get("access") == "read":
        raise TaskConflict("此账号连接只允许读取。要写入简历，请先为本任务授权可写连接。")
    if action.get("card_audit"):
        _project_skill(root, task)
    thread = relay_thread(task.task_id)
    plan = json.loads(stores.artifacts().read(thread, action["plan"]).content)
    spec, secret = _account(root, queue, task)
    audit = json.loads(stores.artifacts().read(thread, action["card_audit"]).content) if action.get("card_audit") else None
    def call(tool, fields):
        return asyncio.run(service.call(spec, secret, action["tool_revision"], tool, fields))
    def read():
        return service.section(call("my-resume", {}))
    def saved(block, fields):
        # The official text view can combine duties and results. The paired editor verifies
        # every individual field before completion. Require an actual service row in either path.
        expected = {k: fields[k] for k in ("name", "start", "end", "descr") if k in fields} if audit else fields
        return service.matches(block, expected) and (not audit or "id" not in fields or service.project_id(block) == fields["id"])
    queue.reserve_delivery(lease, action, steer_version=0)
    verified = []
    reason = ""
    try:
        for op in plan:
            fields = op["fields"]
            title = fields["name"]
            if not allowed() or queue.control(lease).cancel_requested:
                raise TaskConflict("已停止后续项目写入。")
            current = service.find_project(read(), title)
            operation = f"liepin-project/{task.task_id}/{action['plan']}/{digest(title)}"
            already_sent = stores.effects().operation_status(operation) in {"pending", "completed"}
            if not (service.matches(current, fields) or (already_sent and saved(current, fields))):
                if is_recheck or digest(service.canon(current or "")) != op["before"]:
                    reason = f"「{title}」当前内容与草稿对应的记录不同，需核对。"
                    break
                def submit(_):
                    control = queue.control(lease)
                    if not allowed() or control.cancel_requested or control.steer_version:
                        raise TaskConflict("提交前授权或任务已变化。")
                    return call(op["tool"], fields)
                try:
                    stores.effects().execute(operation, op, submit)
                except IndeterminateEffect:
                    # A timeout may follow a successful save. Re-read the account and never repeat a pending write.
                    pass
                for delay in (0, 1, 2):
                    if delay:
                        time.sleep(delay)
                    current = service.find_project(read(), title)
                    if saved(current, fields):
                        break
                else:
                    reason = f"「{title}」的保存结果还没有从猎聘完整读回。"
                    break
            period = _dates(fields) + ("（估算）" if "项目起止月份为估算。" in fields.get("descr", "") else "")
            verified.append((title, period))
    except (ValueError, TimeoutError, OSError, ExceptionGroup):
        reason = "猎聘暂时没有返回可逐项核对的记录。"
    if reason:
        gate = {"kind": "check_projects", "task": task.task_id, "write_action": action}
        return queue.pause(lease, _action(gate, f"已从猎聘核对 {len(verified)}/{len(plan)} 项。{reason}后续写入已暂停，可确认只读复查。"))
    # This snapshot and the per-field comparisons come from the same authenticated service.
    try:
        record = visible_record(call("my-resume", {}))
        current = service.section(record)
        complete = all(saved(service.find_project(current, op["fields"]["name"]), op["fields"]) for op in plan)
    except (ValueError, TimeoutError, OSError, ExceptionGroup):
        complete = False
    if not complete:
        gate = {"kind": "check_projects", "task": task.task_id, "write_action": action}
        return queue.pause(lease, _action(gate, "最终回读与项目草稿有差异，请确认只读复查。"))
    visible_points = None
    if audit:
        pairing = task.payload["mcp_session"]["project_desktop"]
        try:
            desktop("project-refresh", fingerprint=pairing["fingerprint"])
            checked = desktop("project-audit", fingerprint=pairing["fingerprint"])
            visible_points = verify_cards(plan, audit["points"], checked["projects"])
            editor_snapshot = []
            for card in checked["projects"]:
                fields = card["fields"]
                labels = (("name","项目名称"), ("startDate","开始"), ("endDate","结束"), ("compName","公司"),
                          ("title","职务"), ("desc","项目卡片"), ("duty","项目职责"), ("achievement","项目业绩"))
                editor_snapshot.append("\n".join(f"{label}：{fields[key]}" for key, label in labels if fields.get(key)))
            # Keep the rest of the reviewed profile and show the actual fields on the website.
            record = record.replace(current, visible_record("\n\n".join(editor_snapshot)), 1)
        except (ValueError, TimeoutError, OSError, RuntimeError) as exc:
            gate = {"kind": "check_projects", "task": task.task_id, "write_action": action}
            msg = str(exc) if isinstance(exc, ValueError) else "桌面暂不可用。"
            return queue.pause(lease, _action(gate, "猎聘接口已保存，网页仍待核验。" + msg + "确认后仅重新读取。"))
    ref = stores.artifacts().put(thread, "liepin-verified-record.txt", record.encode())
    state = {**task.payload["mcp_session"], "reviewed": None, "steps": [], "check_result": False, "prepare_projects": False,
             "project_readback": {"source": action["file"], "source_snapshot": action["source"], "snapshot": ref,
                                  "projects": verified, "visible_points": visible_points}}
    return queue.transfer(lease, "light", confirmed_delivery=action, checkpoint={"mcp_session": state})


def verify_cards(plan, points, cards):
    by_name = {item["name"]: item for item in cards}
    if len(by_name) != len(cards):
        raise ValueError("网页含同名项目。")
    for op in plan:
        submitted = op["fields"]
        name = submitted["name"]
        if name not in by_name:
            raise ValueError(f"网页未显示「{name}」。")
        item = by_name[name]
        actual = item["fields"]
        for key, native in (("name","name"), ("compName","compName"), ("position","title"), ("descr","desc"),
                            ("duty","duty"), ("achievement","achievement")):
            if key in submitted and service.canon(actual[native]) != service.canon(submitted[key]):
                raise ValueError(f"「{name}」编辑框 {native} 与确认稿不同。")
        if explicit_period(f"{actual['startDate']}–{actual['endDate']}") != (submitted["start"], submitted["end"]):
            raise ValueError(f"「{name}」网页月份不同。")
        if service.canon(actual["desc"]) not in service.canon(item["card"]):
            raise ValueError(f"「{name}」卡片没有显示完整描述。")
    for name, titles in points.items():
        card = service.canon(by_name.get(name, {}).get("card", ""))
        if not all(service.canon(title) in card for title in titles):
            raise ValueError(f"「{name}」卡片仍缺附件中的要点。")
    return sum(map(len, points.values()))
