"""Operator-initiated, one-message delivery check against the operator's own mailbox."""
from email.message import EmailMessage
from email.utils import formatdate, parseaddr
import hashlib
import re
import smtplib
import ssl
import time

from deepheart.capabilities.connections import ConnectionPlan, ImapConnector
from deepheart.capabilities.mailbox import MailboxQuery
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def self_delivery(root, bot: str, provider: str, marker: str, allow_send: bool):
    if not re.fullmatch(r"DH-[0-9A-F]{12}", marker):
        raise ValueError("Use a delivery identifier of the form DH- followed by 12 uppercase hex digits.")
    # The existing grant is read-only. The operator can authorize one numbered
    # self-addressed SMTP probe on the same provider. No SMTP grant is persisted.
    if provider != "qq.com":
        raise ValueError("This delivery check supports the QQ Mail IMAP/SMTP service.")
    stores = SQLiteRuntimeStores(root)
    grants = stores.queue().connection_grants(bot, "imap", provider, "local")
    if len(grants) != 1:
        raise ValueError("Select a Bot with exactly one authorized QQ mailbox.")
    key, encrypted = next(iter(grants.items()))
    endpoint, address, secret = GrantCipher(root).open_account(bot, "imap", provider, "local", key, encrypted)
    if (endpoint != "imap.qq.com" or ImapConnector().identify(address) != provider
            or key != hashlib.sha256(address.casefold().encode()).hexdigest()):
        raise ValueError("The saved grant does not match the selected QQ mailbox.")
    plan = ConnectionPlan(provider, endpoint, "只读收件箱")
    effects = stores.effects()
    operation = f"mail-self-check/{bot}/{key}/{marker}"
    subject = "DeepHeart " + marker
    body = "DeepHeart mail delivery verification " + marker
    request = {"bot": bot, "account_key": key, "marker": marker}
    query = MailboxQuery(criteria=["SUBJECT", marker], count=5, body=True)

    def read():
        connector = ImapConnector()
        _, result = connector.read_inbox(plan, address, secret, query)
        if not result["messages"]:
            # QQ can expose a delivered UID before its subject search index catches up.
            _, recent = connector.read_inbox(plan, address, secret, MailboxQuery(count=5))
            for uid, header in zip(recent.get("uids", []), recent["messages"]):
                if header["subject"] == subject and parseaddr(header["from"])[1].casefold() == address.casefold():
                    exact = MailboxQuery(criteria=["UID", str(uid)], where=f"subject == '{subject}'", count=1, body=True)
                    _, result = connector.read_inbox(plan, address, secret, exact)
                    if result.get("uidvalidity") != recent["uidvalidity"]:
                        return None
                    break
        for uid, mail in zip(result.get("uids", []), result["messages"]):
            if (mail["subject"] == subject and body in mail["excerpt"]
                    and parseaddr(mail["from"])[1].casefold() == address.casefold()):
                return {"status": "verified", "marker": marker, "uidvalidity": result["uidvalidity"], "uid": uid}
        return None

    prior = effects.operation_status(operation)
    if not allow_send and prior is None:
        return read() or {"status": "not_received", "marker": marker}
    if prior == "pending":
        receipt = read()
        if receipt:
            effects.execute(operation, request, lambda _: None, reconcile=lambda _: receipt)
        return receipt or {"status": "send_outcome_unknown", "marker": marker}
    if prior is None:
        message = EmailMessage()
        message["From"] = message["To"] = address
        message["Date"] = formatdate(localtime=True)
        message["Subject"] = subject
        message["Message-ID"] = f"<{marker}@{provider}>"
        message.set_content(body)
        with smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=15, context=ssl.create_default_context()) as smtp:
            smtp.login(address, secret)

            def send(_):
                smtp.send_message(message, from_addr=address, to_addrs=[address])
                return {"status": "smtp_accepted", "marker": marker}

            effects.execute(operation, request, send)
    deadline = time.monotonic() + 45
    while True:
        receipt = read()
        if receipt:
            return receipt
        if time.monotonic() >= deadline:
            return {"status": "awaiting_inbox", "marker": marker}
        time.sleep(3)
