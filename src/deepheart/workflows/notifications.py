"""Mail discovery, queue publication and channel delivery are independent steps."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from cryptography.fernet import InvalidToken

from deepheart.capabilities.documents.office_files import CHAT_FILE_CHANNELS, MAX_DELIVERABLE_BYTES
from deepheart.capabilities.notifications import mail
from deepheart.capabilities.notifications.qq import SendFailure, send_qq
from deepheart.capabilities.notifications.weixin import PROVIDER as WEIXIN_PROVIDER, send_weixin
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.runtime.state import relay_thread
from deepheart.runtime.storage.store import ArtifactLimit
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores

CHANNELS = {"qq": ("api.bot.qq.com", send_qq), "weixin": (WEIXIN_PROVIDER, send_weixin)}


def _when(timestamp):
    return datetime.fromtimestamp(timestamp).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def _scan_summary(sub):
    channels = "、".join({"qq": "QQ", "weixin": "微信"}.get(c, c) for c in (sub["channels"] or "").split(",") if c)
    source = f"{sub['provider']} 收件箱" + (f" → {channels}" if channels else "")
    checked = _when(sub["checked"]) if sub["checked"] is not None else None
    if not sub["active"]:
        state = "收件箱标识已变更，订阅已暂停" if sub["error"] == "mailbox_identity_changed" else "订阅已停用"
    elif sub["error"]:
        state = f"{checked} 查信失败，无法确认是否有新邮件" if checked else "查信失败"
    elif checked:
        state = f"{checked} 查信成功，" + ("发现新邮件" if sub["found_new"] else "本次未发现新邮件")
    else:
        state = "已订阅，等待首次查信"
    return f"{source} · {state}"


def delivery_report(root, bot, binding, *, card=None):
    history = Notifications(root).delivery_history(bot, binding)
    lines = [_scan_summary(sub) for sub in history["subscriptions"][:5]]
    if len(history["subscriptions"]) > 5:
        lines.append(f"共有 {len(history['subscriptions'])} 项可见订阅，以上显示最近 5 项。")
    recent = history["recent"]
    if recent:
        states = {"accepted": "平台已接收", "pending": "等待发送", "preparing": "准备发送",
                  "claimed": "处理中", "sending": "发送中", "stopping": "正在停止",
                  "failed": "发送失败", "expired": "已过期", "cancelled": "已取消", "unknown": "投递结果待核对"}
        lines.append("最近的主动通知（最新在前）")
        for row in recent:
            when = _when(row["accepted_at"] or row["created"])
            channel = {"qq": "QQ", "weixin": "微信"}.get(row["channel"], row["channel"])
            lines.append(f"{when} · {channel} · {states.get(row['state'], '投递结果待核对')}")
    elif lines:
        lines.append("还没有查到主动通知的投递记录。")
    else:
        if card is not None:
            lines.append(f"这个 Bot 已保存的职责是“{card.duty}”。")
        lines.append("当前身份在这个 Bot 下没有可见的主动通知订阅或投递记录。")
        if binding.startswith("web:"):
            lines.append("如果之前在私聊设置了提醒，可以关联接收提醒的账号，在网页查看查信时间和投递结果。")
    result = {"tool": "notifications.status", "proof": "已查询当前身份的主动通知订阅、查信状态和投递记录。",
              "summary": "\n".join(lines)}
    if binding.startswith("web:"):
        result["notification_access"] = {"linked": history["linked"]}
    return result


def _bot_accepts_mail_events(root, bot_id: str) -> bool:
    relay_db = root / "relay.sqlite"
    if not relay_db.is_file():
        return False
    from deepheart.bots.registry import BotRegistry

    try:
        card = BotRegistry(relay_db).get(bot_id)
    except KeyError:
        return False
    return card.status == "active" and card.is_readonly_role


def scan(root, queue):
    if not (root / "notifications.sqlite").exists():
        return
    store = Notifications(root)

    def poll(sub):
        try:
            validity, uids = mail.changes(root, sub)
        except (mail.ConnectionUnavailable, ValueError, OSError):
            store.read_failed(sub, time.time())
            return
        new_uids = [u for u in sorted(set(uids)) if u > sub["last_uid"]]
        if new_uids and validity == sub["validity"] and _bot_accepts_mail_events(root, sub["bot"]):
            target_bindings = store.eligible_targets(sub["id"], validity, new_uids)
            previews = mail.fetch_previews(root, sub, new_uids, limit=5, text_limit=600) if target_bindings else []
            if target_bindings and previews:
                from deepheart.entrypoints.triggers import submit_bot_event

                lines = [
                    f"- [{item.get('date') or '未知时间'}] 发件人：{item.get('from')} | 主题：{item.get('subject')}\n"
                    f"  摘要：{(item.get('excerpt') or '（正文为空）')[:260]}"
                    for item in previews
                ]
                if len(new_uids) > len(previews):
                    lines.append(f"（本次共 {len(new_uids)} 封新邮件，以上展示最新 {len(previews)} 封）")
                try:
                    submit_bot_event(
                        root,
                        f"mail-sub:{sub['id']}",
                        f"uid-{min(new_uids)}-{max(new_uids)}",
                        bot_id=sub["bot"],
                        channel="mail",
                        event_kind="mail_arrival",
                        title=f"收到 {len(new_uids)} 封新邮件（{sub['provider']}）",
                        summary="\n".join(lines),
                        data={
                            "provider": sub["provider"],
                            "subscription_id": sub["id"],
                            "uids": new_uids,
                            "notify_bindings": target_bindings,
                            "messages": previews,
                        },
                        overlap="queue_one",
                    )
                    store.commit_page(sub, validity, uids, create_notices=False)
                    return
                except Exception:
                    pass
        store.commit_page(sub, validity, uids, create_notices=True)

    # IMAP calls can wait on an offline provider. Independent subscriptions can advance concurrently.
    with ThreadPoolExecutor(max_workers=4) as pool:
        scans = [pool.submit(poll, sub) for sub in store.subscriptions()]
        for result in scans:
            result.result()
    publish(store, queue)


def publish(store, queue, lane="notifications"):
    published = []
    try:
        for row in store.pending(time.time(), lane):
            if queue.put(row["id"], row["attempt"], row["expires"]):
                published.append(row)
    finally:
        if published:
            store.published(published, time.time())


def take_and_send(root, queue, channels=None, *, lane="notifications"):
    item = queue.take()
    if item is None:
        return False
    delivery, attempt = item
    store = Notifications(root)
    target = store.claim(delivery, attempt, time.time(), lane)
    if target is None:
        return True
    sending = False

    def begin_send(*, after_rejection=False):
        nonlocal sending
        if sending != after_rejection:
            raise SendFailure("unknown" if sending else "failed", "invalid_send_sequence")
        if not store.begin_send(delivery, attempt, time.time(), after_rejection=after_rejection):
            raise SendFailure("cancelled", "preparation_no_longer_current")
        sending = True

    try:
        try:
            provider, send = (CHANNELS if channels is None else channels)[target["channel"]]
            credentials = GrantCipher(root).open(target["bot"], target["channel"], provider,
                                                target["id"], target["sealed"])
        except (KeyError, ValueError, InvalidToken) as exc:
            raise SendFailure("failed", "invalid_channel_binding") from exc
        options = {"reply_to": target["reply_to"], "sequence": target["sequence"]} if lane=="replies" else {}
        if target["channel"] == "weixin" and lane == "replies" and target["reply_context"]:
            scope = identity("inbound", target["id"], target["reply_to"])
            options["context_token"], = GrantCipher(root).open(target["bot"], "weixin", provider, scope,
                                                               target["reply_context"])
        content = target["content"]
        if target.get("file_artifact"):
            if lane != "replies" or target["channel"] not in CHAT_FILE_CHANNELS:
                raise SendFailure("failed", "unsupported_document_channel")
            try:
                options["document"] = SQLiteRuntimeStores(root).artifacts().read(
                    relay_thread(target["inbound_id"]), target["file_artifact"], max_bytes=MAX_DELIVERABLE_BYTES)
            except (KeyError, ArtifactLimit) as exc:
                raise SendFailure("failed", "reply_document_unavailable") from exc
            if not store.can_send_file(delivery, attempt):
                store.finish(delivery, attempt, "cancelled", error="document_scope_changed")
                return True
        if target.get("form_token"):
            content += ("\n在运行 DeepHeart 的电脑上打开授权页：\nhttp://127.0.0.1:8765/?authorize="
                        + target["inbound_id"] + "#grant=" + target["form_token"])
        receipt = asyncio.run(send(credentials, content, before_send=begin_send, **options))
        if not sending:
            store.finish(delivery, attempt, "unknown", error="missing_dispatch_marker")
            return True
        if not isinstance(receipt, str) or not receipt.strip():
            raise SendFailure("unknown", "no_platform_receipt")
    except SendFailure as exc:
        state = "pending" if exc.state == "unknown" and not sending else exc.state
        error = str(exc)
    except Exception:
        state, error = ("unknown", "unconfirmed_send") if sending else ("pending", "preparation_unavailable")
    else:
        store.finish(delivery, attempt, "accepted", receipt=receipt, quote_alias=getattr(receipt, "quote_alias", None))
        return True
    if state == "pending" and attempt >= 8:
        state = "failed"
    store.finish(delivery, attempt, state, error=error, retry_at=time.time()+min(3600, 30*2**min(attempt, 8)))
    return True
