from contextlib import nullcontext
from hashlib import sha256
from unittest.mock import Mock

import pytest

from deepheart.runtime.connection_grants import GrantCipher
from deepheart.runtime.storage.store import IndeterminateEffect
from deepheart.workflows import mail_delivery
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def test_self_delivery_requires_opt_in_and_reconciles_uncertain_send(tmp_path, monkeypatch):
    address = "123456789@qq.com"
    key = sha256(address.encode()).hexdigest()
    sealed = GrantCipher(tmp_path).seal_account("mail", "imap", "qq.com", "local", key, ["imap.qq.com", address, "example-code"])
    stores = SQLiteRuntimeStores(tmp_path)
    with stores.queue()._db.write() as con:
        con.execute("INSERT INTO connection_accounts VALUES(?,?,?,?,?,?)", ("local", "mail", "imap", "qq.com", key, sealed))
    marker = "DH-0123456789AB"
    received = {"messages": []}
    def read_inbox(_connector, _plan, _address, _secret, query):
        if query.criteria[0] == "SUBJECT":
            return None, {"messages": []}  # The service's subject search index is stale.
        if query.criteria == ["ALL"]:
            assert not query.body
            headers = [{k: v for k, v in mail.items() if k != "excerpt"} for mail in received["messages"]]
            return None, {**received, "messages": headers}
        assert query.criteria == ["UID", "17"] and query.body
        return None, received

    monkeypatch.setattr(mail_delivery.ImapConnector, "read_inbox", read_inbox)
    smtp = Mock()

    def send(message, *, from_addr, to_addrs):
        assert from_addr == address and to_addrs == [address]
        received.update(messages=[{"from": address, "subject": str(message["Subject"]), "excerpt": message.get_content()}],
                        uidvalidity=2, uids=[17])
        raise TimeoutError("socket closed after DATA")

    smtp.send_message.side_effect = send
    connect = Mock(return_value=nullcontext(smtp))
    monkeypatch.setattr(mail_delivery.smtplib, "SMTP_SSL", connect)
    check = mail_delivery.self_delivery
    assert check(tmp_path, "mail", "qq.com", marker, False)["status"] == "not_received"
    connect.assert_not_called()
    with pytest.raises(IndeterminateEffect):
        check(tmp_path, "mail", "qq.com", marker, True)
    for approved in (False, True):
        assert check(tmp_path, "mail", "qq.com", marker, approved)["uid"] == 17
    smtp.send_message.assert_called_once()
    connect.assert_called_once()
