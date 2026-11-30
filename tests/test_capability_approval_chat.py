import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from deepheart.entrypoints.channels import LocalChannels
from deepheart.scheduling.conversations import Conversations
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows import message_routing
from deepheart.workflows.engine import RelayEngine


BOT = "analyst"
APP = "test-app"
CONFIRM = re.compile(r"确认安装\s+([a-zA-Z0-9]{12})\b")


def bind(store, channel, peer="owner"):
    binding = identity(BOT, channel, APP, peer)
    store.configure(binding, APP, peer, [BOT], channel=channel, new_binding=(BOT, b"test-binding"))
    return binding


def pause_for_review(channels, store, channel, *, action_kind="enable_capability", mid="original", **fields):
    original = store.receive(APP, "owner", mid, "帮我使用 Example 功能", channel=channel)
    store.pin(original, {"entry_bot": BOT, "bot": BOT, "ref": None})
    store.submitted(original)
    channels.queue.submit({
        "kind": "connection", "bot_id": BOT, "request": "帮我使用 Example 功能",
        "chat_context": {"inbound": original, "ref": None},
    }, task_id=original, pool="light")
    lease = channels.queue.claim("test-worker", pool="light")
    assert lease.task.task_id == original
    action = {"kind": action_kind, "name": "Example", "source": "https://example.org", "scope": "read", **fields}
    digest = hashlib.sha256(json.dumps(action, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    paused = channels.queue.pause(lease, {"kind": "approval_required", "action": action,
                                        "action_sha256": digest, "summary": "允许为本任务启用 Example 吗？"})
    message_routing.collect(store, channels)
    rid = identity("reply", original, f"pause-{paused.pause_version}")
    with store.db.connect() as conn:
        prompt = conn.execute("SELECT content FROM chat_replies WHERE id=?", (rid,)).fetchone()["content"]
    return paused, rid, prompt


def mark_delivered(root, rid):
    notices = Notifications(root)
    assert notices.claim(rid, 0, time.time(), "replies")
    assert notices.begin_send(rid, 0, time.time())
    notices.finish(rid, 0, "accepted", receipt="receipt-" + rid)


@pytest.fixture
def chat(tmp_path, monkeypatch):
    channels = LocalChannels(tmp_path)
    RelayEngine(tmp_path).require_readonly_bot(BOT)
    # Free-form messages can go through ordinary routing but never authorize changes.
    monkeypatch.setattr(message_routing, "choose", lambda *_: {"entry_bot": BOT, "question": "普通对话"})
    return channels, Conversations(tmp_path)


@pytest.mark.parametrize("channel", ["qq", "weixin"])
def test_confirmation_resumes_only_original_task_and_survives_replay(tmp_path, chat, channel):
    channels, store = chat
    bind(store, channel)
    paused, rid, prompt = pause_for_review(channels, store, channel)
    token = CONFIRM.search(prompt)
    assert token, prompt
    mark_delivered(tmp_path, rid)
    text = token.group()
    key = store.receive(APP, "owner", "confirm", text, channel=channel)
    message_routing.dispatch(tmp_path, store, channels, key, Event())
    task = channels.status(paused.task_id)
    assert task.status == "queued"
    assert task.approval == {"kind": "action_approval", "pause_version": paused.pause_version,
                             "action_sha256": paused.pause_detail["action_sha256"]}

    lease = channels.queue.claim("resumed", pool="light")
    assert lease.task.task_id == paused.task_id
    channels.queue.finish(lease, {"summary": "Example 结果"})
    assert store.receive(APP, "owner", "confirm", text, channel=channel) == key
    message_routing.dispatch(tmp_path, store, channels, key, Event())
    repeated = store.receive(APP, "owner", "confirm-again", text, channel=channel)
    message_routing.dispatch(tmp_path, store, channels, repeated, Event())
    assert channels.queue.claim("unexpected", pool="light") is None
    assert channels.status(paused.task_id).status == "completed"


@pytest.mark.parametrize("adjustment", [0, -5], ids=["same-tick", "clock-back-five-seconds"])
@pytest.mark.parametrize("timing", ["accepted-first", "confirm-first", "reset"])
def test_prompt_visibility_follows_database_order_not_wall_time(tmp_path, chat, monkeypatch, adjustment, timing):
    channels, store = chat
    bind(store, "qq")
    wall = time.time()
    monkeypatch.setattr(time, "time", lambda: wall)
    _, rid, prompt = pause_for_review(channels, store, "qq")
    if timing != "confirm-first":
        mark_delivered(tmp_path, rid)
    wall += adjustment
    if timing == "reset":
        store.receive(APP, "owner", "new-conversation", "/new")
    key = store.receive(APP, "owner", "answer", CONFIRM.search(prompt)[0])
    if timing == "confirm-first":
        wall += adjustment
        mark_delivered(tmp_path, rid)
    assert [row["reply"] for row in store.visible_install_requests(key)] == ([rid] if timing == "accepted-first" else [])


def test_first_reply_is_immediately_claimable_after_clock_steps_back(tmp_path, chat):
    channels, store = chat
    bind(store, "qq")
    _, rid, _ = pause_for_review(channels, store, "qq")
    notices = Notifications(tmp_path)
    assert notices.claim(rid, 0, time.time() - 5, "replies")


@pytest.mark.parametrize("old_receipt", [False, True])
def test_new_confirmation_of_preexisting_pause_requires_receipt_at_arrival(tmp_path, chat, old_receipt):
    channels, store = chat
    bind(store, "qq")
    _, rid, prompt = pause_for_review(channels, store, "qq")
    if old_receipt:
        mark_delivered(tmp_path, rid)
    # A database created before the arrival/receipt sequence was recorded.
    with store.db.write() as db:
        db.execute("DELETE FROM chat_event_order")
    key = store.receive(APP, "owner", "confirmation", CONFIRM.search(prompt)[0])
    if not old_receipt:
        mark_delivered(tmp_path, rid)
    assert [row["reply"] for row in store.visible_install_requests(key)] == ([rid] if old_receipt else [])


def test_pending_replies_preserve_insertion_order_even_if_clock_steps_back(tmp_path, chat, monkeypatch):
    _, store = chat
    bind(store, "qq")
    notices = Notifications(tmp_path)
    wall = time.time()
    monkeypatch.setattr(time, "time", lambda: wall)
    expected = []
    for number in range(4):
        key = store.receive(APP, "owner", str(number), "普通消息")
        store.pin(key, {"question": "已收到"})
        store.reply(key, "已收到")
        expected.append(identity("reply", key, "final"))
        wall -= 5
    assert [r["id"] for r in notices.pending(wall, "replies")] == expected


@pytest.mark.parametrize("case", [
    "other_peer", "simulated", "reset", "revoked", "archived_bot", "expired", "not_delivered", "delivered_too_late",
    "wrong_token", "quoted_confirmation",
])
def test_invalid_confirmation_cannot_resume_original(tmp_path, chat, case):
    channels, store = chat
    binding = bind(store, "qq")
    paused, rid, prompt = pause_for_review(channels, store, "qq")
    match = CONFIRM.search(prompt)
    assert match, prompt
    text = match.group()
    if case not in {"not_delivered", "delivered_too_late"}:
        mark_delivered(tmp_path, rid)
    peer = "stranger" if case == "other_peer" else "owner"
    if case == "other_peer":
        bind(store, "qq", peer)
    elif case == "reset":
        store.receive(APP, peer, "new", "/new")
    elif case == "revoked":
        store.configure(binding, APP, peer, ["different-bot"])
    elif case == "archived_bot":
        channels.stores.registry().set_archived(BOT, True)
    elif case == "expired":
        with store.db.write() as conn:
            conn.execute("UPDATE chat_inbox SET expires=? WHERE id=?", (time.time() - 1, paused.task_id))
    elif case == "wrong_token":
        text = text[:-1] + ("1" if text[-1] == "0" else "0")
    elif case == "quoted_confirmation":
        text = f"如果我说『{text}』会怎样？"
    key = store.receive(APP, peer, "response", text, simulated=case == "simulated")
    if case == "delivered_too_late":
        mark_delivered(tmp_path, rid)
    message_routing.dispatch(tmp_path, store, channels, key, Event())
    task = channels.status(paused.task_id)
    assert task.status == "paused" and task.approval is None


def test_decline_ends_only_the_requested_proposal(tmp_path, chat):
    channels, store = chat
    bind(store, "qq")
    paused, rid, prompt = pause_for_review(channels, store, "qq")
    other, _, _ = pause_for_review(channels, store, "qq", mid="separate")
    token = CONFIRM.search(prompt)
    assert token, prompt
    mark_delivered(tmp_path, rid)
    key = store.receive(APP, "owner", "decline", f"拒绝安装 {token[1]}")
    message_routing.dispatch(tmp_path, store, channels, key, Event())
    task = channels.status(paused.task_id)
    assert task.status == "cancelled" and task.approval is None
    assert channels.status(other.task_id).status == "paused"


@pytest.mark.parametrize("case", ["single", "ambiguous", "write", "wrong_quote", "simulated", "other_user"])
def test_unqualified_confirmation_only_for_single_delivered_setup(tmp_path, chat, case):
    channels, store = chat
    bind(store, "qq")
    task, rid, _ = pause_for_review(channels, store, "qq",
                                    action_kind="call_capability" if case == "write" else "enable_capability")
    mark_delivered(tmp_path, rid)
    if case == "ambiguous":
        _, another, _ = pause_for_review(channels, store, "qq", mid="another")
        mark_delivered(tmp_path, another)
    peer = "stranger" if case == "other_user" else "owner"
    if case == "other_user":
        bind(store, "qq", peer)
    key = store.receive(APP, peer, "plain", "确认", quoted="different-message" if case == "wrong_quote" else None,
                        simulated=case == "simulated")
    message_routing.dispatch(tmp_path, store, channels, key, Event())
    assert channels.status(task.task_id).status == ("queued" if case == "single" else "paused")


def test_bare_confirm_lists_three_scopes_and_quote_selects_only_displayed_read_request(tmp_path, chat):
    channels, store = chat
    bind(store, "qq")
    drafts, draft_reply, _ = pause_for_review(channels, store, "qq", action_kind="write_projects", mid="draft")
    mark_delivered(tmp_path, draft_reply)
    jobs, job_reply, _ = pause_for_review(channels, store, "qq", mid="application",
                                           candidate={"name": "猎聘", "access": "write"})
    mark_delivered(tmp_path, job_reply)
    read, read_reply, _ = pause_for_review(channels, store, "qq", mid="registry-read",
                                          candidate={"name": "猎聘", "access": "read"}, registry={"version": "read"})
    mark_delivered(tmp_path, read_reply)
    message = store.receive(APP, "owner", "plain", "确认")
    message_routing.dispatch(tmp_path, store, channels, message, Event())
    with store.db.connect() as db:
        menu = db.execute("SELECT content FROM chat_replies WHERE id=?", (identity("reply", message, "final"),)).fetchone()[0]
    assert menu.index("只读") < menu.index("含写入") < menu.index("修改线上简历")
    assert "仅原任务" in menu and "以后允许或仅本次" in menu
    assert all(channels.status(t.task_id).status == "paused" for t in (drafts, jobs, read))
    decision = store.receive(APP, "owner", "quoted-read", "确认", quoted="receipt-" + read_reply)
    message_routing.dispatch(tmp_path, store, channels, decision, Event())
    assert channels.status(read.task_id).status == "queued"
    assert all(channels.status(t.task_id).status == "paused" for t in (drafts, jobs))


def test_unrelated_action_is_not_approvable_via_install_command(chat):
    channels, store = chat
    bind(store, "qq")
    _, _, prompt = pause_for_review(channels, store, "qq", action_kind="publish")
    assert CONFIRM.search(prompt) is None


@pytest.mark.parametrize("verb", ["确认安装", "拒绝安装"])
def test_old_install_decision_cannot_change_a_later_approval(tmp_path, chat, verb):
    channels, store = chat
    bind(store, "qq")
    old, rid, prompt = pause_for_review(channels, store, "qq")
    token = CONFIRM.search(prompt)
    assert token, prompt
    mark_delivered(tmp_path, rid)
    channels.approve(old.task_id, pause_version=old.pause_version,
                     action_sha256=old.pause_detail["action_sha256"])
    lease = channels.queue.claim("resumed", pool="light")
    current = channels.queue.pause(lease, {"kind": "approval_required", "action": {"kind": "publish"},
                                          "action_sha256": "a" * 64, "summary": "另一个操作"})
    key = store.receive(APP, "owner", "old-response", f"{verb} {token[1]}")
    message_routing.dispatch(tmp_path, store, channels, key, Event())
    assert channels.status(old.task_id) == current


@pytest.mark.parametrize("verb,expected_status", [("确认安装", "queued"), ("拒绝安装", "cancelled")])
def test_recovery_after_decision_preserves_its_reply(tmp_path, chat, monkeypatch, verb, expected_status):
    channels, store = chat
    bind(store, "qq")
    original, rid, prompt = pause_for_review(channels, store, "qq")
    token = CONFIRM.search(prompt)
    assert token, prompt
    mark_delivered(tmp_path, rid)
    key = store.receive(APP, "owner", "decision", f"{verb} {token[1]}")
    recorded = []

    def stop_before_reply(_, content, *args, **kwargs):
        recorded.append(content)
        raise RuntimeError("simulated restart before writing the reply")

    with monkeypatch.context() as patch:
        patch.setattr(store, "reply", stop_before_reply)
        with pytest.raises(RuntimeError, match="simulated restart"):
            message_routing.dispatch(tmp_path, store, channels, key, Event())
    assert channels.status(original.task_id).status == expected_status
    message_routing.dispatch(tmp_path, Conversations(tmp_path), LocalChannels(tmp_path), key, Event())
    with store.db.connect() as conn:
        final = conn.execute("SELECT content FROM chat_replies WHERE id=?", (identity("reply", key, "final"),))
        assert [r["content"] for r in final] == recorded


@pytest.mark.parametrize("channel", ["qq", "weixin"])
@pytest.mark.parametrize("command", ["numbered", "natural", "natural_before_route", "accept_review"])
def test_review_followup_after_restart_replays_original_ack(tmp_path, chat, monkeypatch, channel, command):
    channels, store = chat
    bind(store, channel)
    original, rid, _ = pause_for_review(channels, store, channel, action_kind="review_record")
    mark_delivered(tmp_path, rid)
    answer = "请补上第一段的工作地点"
    if command == "numbered":
        answer = f"补充 {message_routing._install_token(original)} {answer}"
    meaning = "approve_review" if command == "accept_review" else "revise_review"
    if command == "accept_review":
        answer = "简历已经没问题了"
    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", lambda *_: None)
    monkeypatch.setattr(message_routing.ControllerModels, "structured",
                        lambda *_, **__: message_routing.PendingReply(meaning=meaning))
    inbound = store.receive(APP, "owner", "answer", answer, channel=channel)
    recorded = []

    def interrupt_before_outbox(key, content, *args, **kwargs):
        recorded.append(content)
        raise RuntimeError("restart before outbox")

    with monkeypatch.context() as patch:
        if command == "natural_before_route":
            patch.setattr(store, "pin", lambda key, route: interrupt_before_outbox(key, route["question"]))
        else:
            patch.setattr(store, "reply", interrupt_before_outbox)
        with pytest.raises(RuntimeError, match="restart before outbox"):
            message_routing.dispatch(tmp_path, store, channels, inbound, Event())
    worker = channels.queue.claim("resumed", pool="light")
    assert worker.task.task_id == original.task_id
    channels.queue.finish(worker, {"summary": "已处理"})
    restarted = Conversations(tmp_path)

    def recover(_):
        message_routing.dispatch(tmp_path, restarted, LocalChannels(tmp_path), inbound, Event())

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(recover, range(2)))
    with restarted.db.connect() as db:
        assert [row[0] for row in db.execute(
            "SELECT content FROM chat_replies WHERE id=?", (identity("reply", inbound, "final"),))] == recorded
    assert channels.queue.claim("unexpected", pool="light") is None


@pytest.mark.parametrize("channel", ["qq", "weixin"])
def test_budget_limit_on_answer_delivers_status_and_keeps_question_open(tmp_path, chat, monkeypatch, channel):
    channels, store = chat
    bind(store, channel)
    original, rid, _ = pause_for_review(channels, store, channel, action_kind="review_record")
    mark_delivered(tmp_path, rid)
    inbound = store.receive(APP, "owner", "answer", "再改一下日期", channel=channel)
    monkeypatch.setattr(message_routing, "resolve_assistant_acp_adapter", lambda *_: None)

    def exhausted(*args, **kwargs):
        raise message_routing.BudgetLimit("test")

    monkeypatch.setattr(message_routing.ControllerModels, "structured", exhausted)
    for _ in range(2):
        message_routing.dispatch(tmp_path, store, channels, inbound, Event())
    with store.db.connect() as db:
        receipts = db.execute("SELECT content FROM chat_replies WHERE inbound=?", (inbound,)).fetchall()
    assert len(receipts) == 1 and "模型预算" in receipts[0][0]
    assert channels.status(original.task_id).status == "paused"


@pytest.mark.parametrize("outcome", ["receipt", "lost_receipt", "cancel_during_write"])
def test_approved_chat_write_sends_once_after_the_distinct_execution_prompt(tmp_path, chat, monkeypatch, outcome):
    from deepheart.capabilities import discovery
    from deepheart.workflows import capability_discovery as flow

    channels, store = chat
    owner_binding = bind(store, "qq")
    request = "用 Example 发布一条内容为 hello 的消息"
    original = store.receive(APP, "owner", "write", request)
    store.pin(original, {"entry_bot": BOT, "bot": BOT, "ref": None})
    store.submitted(original)
    channels.queue.submit({
        "kind": "connection", "request": request, "bot_id": BOT, "chat_context": {"inbound": original, "ref": None},
        "tool_call": {"tool": "capability.discover", "arguments": {
            "service": "example", "operation": "发布消息", "intent": "execute", "requires": "write"}},
    }, pool="light", task_id=original)
    candidate = {"kind": "mcp", "provider": "example", "access": "write", "name": "send",
                 "revision": "b" * 64, "endpoint": "https://example.org/mcp", "source": "https://example.org",
                 "permission": "提交消息", "schema": {"type": "object"}}
    monkeypatch.setattr(discovery, "search_catalogs", lambda *_args: ([candidate], [], ["official"], []))
    monkeypatch.setattr(flow, "select_candidate", lambda *_args: flow.Selection(index=0, arguments_json='{"text":"hello"}'))
    sends = []

    def call_service(root, selected, arguments=None, *, binding=None, before_write=None):
        assert selected == candidate
        assert binding == owner_binding
        if arguments is None:
            return []  # Catalog verification made no external change.
        before_write()
        sends.append(arguments)
        if outcome == "lost_receipt":
            raise TimeoutError("response lost")
        if outcome == "cancel_during_write":
            try:
                channels.cancel(original)
            except TaskConflict:
                pass
        return "example-receipt-123"

    monkeypatch.setattr(discovery, "use_remote", call_service)

    def work():
        lease = channels.queue.claim("worker", pool="light")
        assert lease and lease.task.task_id == original
        task = flow.run_discovery(tmp_path, channels.stores, channels.queue, lease, Event())
        message_routing.collect(store, channels)
        return task

    def reply_id(phase):
        return identity("reply", original, phase)

    def text_of(reply):
        with store.db.connect() as conn:
            return conn.execute("SELECT content FROM chat_replies WHERE id=?", (reply,)).fetchone()["content"]

    def say(mid, text):
        key = store.receive(APP, "owner", mid, text)
        message_routing.dispatch(tmp_path, store, channels, key, Event())

    install = work()
    install_reply = reply_id(f"pause-{install.pause_version}")
    install_token = CONFIRM.search(text_of(install_reply))[1]
    mark_delivered(tmp_path, install_reply)
    say("not-install", f"确认执行 {install_token}")
    assert channels.status(original).status == "paused" and not sends
    say("install", f"确认安装 {install_token}")
    execution = work()
    assert not sends and execution.pause_version > install.pause_version
    execute_reply = reply_id(f"pause-{execution.pause_version}")
    prompt = text_of(execute_reply)
    assert "https://example.org/mcp" in prompt and "hello" in prompt
    execute_token = re.search(r"确认执行\s+([a-zA-Z0-9]{12})\b", prompt)[1]
    assert execute_token != install_token
    mark_delivered(tmp_path, execute_reply)
    say("old-code", f"确认执行 {install_token}")
    say("wrong-verb", f"确认安装 {execute_token}")
    say("wrong-label", f"确认执行 {execute_token}（取消该操作）")
    assert channels.status(original).status == "paused" and not sends
    copied = f"确认执行 {execute_token}（{execution.pause_detail['summary'].splitlines()[0]}）"
    if outcome == "lost_receipt":
        # A previously unrecognised full-line copy had already been routed as a separate task.
        previous = store.receive(APP, "owner", "copied-before-fix", copied)
        store.pin(previous, {"bot": BOT, "ref": None})
        store.submitted(previous)
        channels.queue.submit({"request": copied}, task_id=previous)
        channels.queue.pause(channels.queue.claim("stale-child"), {"kind": "clarification"})
        message_routing.collect(store, channels)
        assert channels.status(previous).status == "cancelled"
    else:
        say("execute", copied)
    final = work()
    say("replayed", f"确认执行 {execute_token}")
    assert sends == [{"text": "hello"}] and channels.queue.claim("unexpected", pool="light") is None
    if outcome == "lost_receipt":
        assert final.status == "failed" and "未核实" in text_of(reply_id("final"))
    else:
        assert final.status == "completed" and "example-receipt-123" in text_of(reply_id("final"))
