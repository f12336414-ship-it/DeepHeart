"""Read-only incremental IMAP source. Initial enrollment starts at the next arrival."""

from cryptography.fernet import InvalidToken

from deepheart.capabilities.connections import ConnectionPlan, ConnectionUnavailable, ImapConnector
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.scheduling.scheduler import queue_for


def _granted_inbox(root, bot, provider, key, plan, binding, *, original_subscription=None):
    queue = queue_for(root)
    try:
        if binding is None:
            token = queue.original_notification_grant(original_subscription, bot, provider, key) if original_subscription else None
            if not token:
                raise ConnectionUnavailable("原邮箱通知订阅已失效。")
            endpoint, account, secret = GrantCipher(root).open(bot, "imap", provider, key, token)
        else:
            token = queue.connection_grants(bot, "imap", provider, binding).get(key)
            if not token:
                raise ConnectionUnavailable("这个用户尚未授权此 Bot 读取该邮箱。")
            endpoint, account, secret = GrantCipher(root).open_account(bot, "imap", provider, binding, key, token)
    except ConnectionUnavailable:
        raise
    except (InvalidToken, ValueError):
        raise ConnectionUnavailable("所选邮箱的本地授权需要重新验证。") from None
    if plan.endpoint != endpoint:
        raise ConnectionUnavailable("邮箱服务地址已变化，需要重新授权。")
    return ImapConnector()._inbox(plan, account, secret)


def _value(folder, name):
    value = folder.get(name)
    if not isinstance(value, int) or value < 1:
        raise ConnectionUnavailable("邮箱没有提供可持续跟踪的 UID 游标。")
    return value


def baseline(root, bot, provider, binding):
    grants = queue_for(root).connection_grants(bot, "imap", provider, binding)
    if len(grants) != 1:
        raise ConnectionUnavailable("此订阅需要该 Bot 有一个明确的已授权邮箱。")
    key = next(iter(grants))
    plan = ImapConnector().discover(provider)
    with _granted_inbox(root, bot, provider, key, plan, binding) as (_, client, folder):
        validity = _value(folder, b"UIDVALIDITY")
        last = _value(folder, b"UIDNEXT") - 1
        if folder.get(b"EXISTS"):
            last = max([last, *client.search(["UID", f"{last + 1}:*"])])
        return key, plan, (validity, last)


def changes(root, sub):
    plan = ConnectionPlan(sub["provider"], sub["endpoint"], "只读收件箱", username_format=sub["username_format"])
    with _granted_inbox(root, sub["bot"], sub["provider"], sub["account"], plan, sub["account_binding"],
                        original_subscription=sub["id"]) as (_, client, folder):
        validity = _value(folder, b"UIDVALIDITY")
        if validity != sub["validity"]:
            return validity, []
        start = sub["last_uid"] + 1
        # Some IMAP servers expose a new UID before updating the SELECT UIDNEXT response.
        uids = sorted({uid for uid in client.search(["UID", f"{start}:*"]) if uid >= start})
        return validity, uids[:200]


def fetch_previews(root, sub, uids, *, limit: int = 5, text_limit: int = 600) -> list[dict]:
    """Read bounded header+excerpt previews for newly arrived UIDs without marking seen."""
    target_uids = sorted({int(u) for u in uids if int(u) > 0})[-max(1, int(limit)):]
    if not target_uids:
        return []
    from deepheart.capabilities.mailbox import _BODY, _literal, _message

    plan = ConnectionPlan(sub["provider"], sub["endpoint"], "只读收件箱", username_format=sub["username_format"])
    try:
        with _granted_inbox(
            root,
            sub["bot"],
            sub["provider"],
            sub["account"],
            plan,
            sub.get("account_binding"),
            original_subscription=sub["id"],
        ) as (_, client, folder):
            if _value(folder, b"UIDVALIDITY") != sub["validity"]:
                return []
            if not hasattr(client, "fetch"):
                return []
            rows = client.fetch(target_uids, [_BODY])
    except Exception:
        return []

    previews: list[dict] = []
    for uid in target_uids:
        row = rows.get(uid)
        if not isinstance(row, dict):
            continue
        try:
            raw = _literal(row, b"BODY[]")
            msg = _message(raw, True, text_limit=text_limit)
        except Exception:
            continue
        previews.append({
            "uid": uid,
            "subject": msg.get("subject") or "（无主题）",
            "from": msg.get("from") or "（未知发件人）",
            "date": msg.get("date") or "",
            "excerpt": msg.get("excerpt") or "",
        })
    return previews
