"""Read bounded inbox selections over an already authenticated, read-only IMAP session."""

from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser

import jmespath
from imapclient.exceptions import IMAPClientError
from pydantic import BaseModel, ConfigDict, Field, field_validator


class MailboxReadError(Exception):
    """An inbox was opened but the requested selection could not be read."""


class MailboxQuery(BaseModel):
    """Search the authorized INBOX. Combine conditions with JMESPath on live envelopes.
    For local calendar dates compare the ISO received string. Use body=true only for requested text.
    """
    model_config = ConfigDict(strict=True, extra="forbid")
    mailbox: str | None = Field(default=None, min_length=1, max_length=320, description=(
        "Which authorized inbox to search, only if explicitly named: its account address or provider domain. "
        "Sender and recipient filters belong in where. Omit for the Bot's default inbox."
    ))
    where: str | None = Field(default=None, min_length=1, max_length=1024, description=(
        "Boolean JMESPath expression on each envelope. Fields: received (local YYYY-MM-DD), "
        "subject, sender, to, cc, flags (array), size (bytes). Combine with &&, ||, !, contains(). "
        "Compare strings using single-quoted literals, e.g. received >= '2025-06-01' && received <= '2025-06-30'."
    ))
    criteria: list[str] = Field(default_factory=lambda: ["ALL"], min_length=1, max_length=64, description=(
        "Optional native IMAPClient SEARCH argument list, e.g. ['TEXT','invoice']. "
        "Use where for envelope filters, especially local received dates. Some servers over-return date matches."
    ))
    offset: int = Field(default=0, ge=0, le=999)
    count: int = Field(default=1, ge=1, le=5)
    oldest: bool = False
    body: bool = False

    @field_validator("where")
    @classmethod
    def valid_expression(cls, value):
        if value is not None:
            try:
                jmespath.compile(value)
            except (jmespath.exceptions.JMESPathError, RecursionError) as exc:
                raise ValueError("无效的邮件筛选表达式。") from exc
        return value

    @field_validator("criteria")
    @classmethod
    def valid_tokens(cls, tokens):
        if any(not t or len(t) > 1024 or not t.isprintable() for t in tokens):
            raise ValueError("邮件搜索参数须为可打印文本。")
        return tokens


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _clean(value, limit):
    return " ".join(str(value or "").split())[:limit]


def _message(raw: bytes, body: bool, *, text_limit=600) -> dict:
    mail = BytesParser(policy=policy.default).parsebytes(raw, headersonly=not body)
    item = {name: _clean(mail.get(name), 300) for name in ("subject", "from", "date", "to", "cc")}
    if body:
        part = mail.get_body(preferencelist=("plain", "html"))
        excerpt = ""
        if part is not None:
            data = part.get_payload(decode=True) or b""
            try:
                excerpt = data.decode(part.get_content_charset() or "utf-8", "replace")
            except LookupError:
                excerpt = data.decode("utf-8", "replace")
            if part.get_content_type() == "text/html":
                html = _VisibleText()
                html.feed(excerpt)
                excerpt = " ".join(html.parts)
        item["excerpt"] = _clean(excerpt, text_limit)
    return item


_HEADERS = "BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO CC DATE)]<0.16384>"
_BODY = "BODY.PEEK[]<0.65536>"


def _literal(row, prefix):
    for key, value in row.items():
        if isinstance(key, bytes) and key.upper().startswith(prefix) and isinstance(value, bytes):
            return value
    raise MailboxReadError("收件箱未返回所选邮件的数据。")


def _fetch(client, uids, fields):
    rows = client.fetch(uids, fields)
    if any(uid not in rows for uid in uids):
        raise MailboxReadError("所选邮件已移动或删除，请重新搜索收件箱。")
    return rows


def read_inbox(client, folder, query: MailboxQuery) -> dict:
    predicate = jmespath.compile(query.where) if query.where else None
    charset = "UTF-8" if any(not token.isascii() for token in query.criteria) else None
    try:
        ids = sorted(client.search(query.criteria, charset=charset), reverse=not query.oldest)
        if not predicate:
            ids = ids[query.offset:query.offset + query.count]
        selected = []
        skipped = 0
        for start in range(0, len(ids), 40):
            batch = ids[start:start + 40]
            rows = _fetch(client, batch, [_HEADERS, "INTERNALDATE", "FLAGS", "RFC822.SIZE"])
            for uid in batch:
                row = rows[uid]
                msg = _message(_literal(row, b"BODY[HEADER.FIELDS"), False)
                received = row[b"INTERNALDATE"].astimezone().date().isoformat()
                envelope = {
                    "received": received, "subject": msg["subject"], "sender": msg["from"],
                    "to": msg["to"], "cc": msg["cc"], "size": row[b"RFC822.SIZE"],
                    "flags": [flag.decode("utf-8", "replace") for flag in row[b"FLAGS"]],
                }
                if predicate:
                    matches = predicate.search(envelope)
                    if type(matches) is not bool:
                        raise MailboxReadError("邮件筛选表达式须返回真或假。")
                    if not matches:
                        continue
                    if skipped < query.offset:
                        skipped += 1
                        continue
                selected.append((uid, msg))
                if len(selected) == query.count:
                    break
            if len(selected) == query.count:
                break
        uids = [uid for uid, _ in selected]
        if query.body and uids:
            rows = _fetch(client, uids, [_BODY])
            for uid, msg in selected:
                msg["excerpt"] = _message(_literal(rows[uid], b"BODY[]"), True)["excerpt"]
    except (IMAPClientError, OSError, EOFError, KeyError, jmespath.exceptions.JMESPathError, RecursionError) as exc:
        raise MailboxReadError("邮箱查询未能完成，请检查搜索条件或重试。") from exc
    messages = [msg for _, msg in selected]
    if not messages:
        summary = "收件箱中没有该条件下请求的邮件。" if query.where or query.criteria != ["ALL"] or ids or query.offset else "收件箱目前是空的。"
        return {"messages": [], "summary": summary}
    lines = ["收件箱（最早在前）" if query.oldest else "收件箱（最新在前）"]
    for pos, msg in enumerate(messages, query.offset + 1):
        lines.append(f"{pos}. {msg['subject'] or '（无主题）'}")
        lines.append(f"发件人：{msg['from'] or '（未提供）'}" + (f"  ·  {msg['date']}" if msg["date"] else ""))
        if query.body:
            lines.append("正文摘录：" + (msg["excerpt"] or "邮件开头没有可显示的文字。"))
    return {"messages": messages, "summary": "\n".join(lines), "uidvalidity": folder[b"UIDVALIDITY"], "uids": uids}


def read_message(client, folder, *, validity, uid, field):
    if folder[b"UIDVALIDITY"] != validity:
        raise MailboxReadError("收件箱标识已变化，无法可靠定位原邮件。")
    body = field == "content"
    try:
        row = _fetch(client, [uid], [_BODY if body else _HEADERS])[uid]
        raw = _literal(row, b"BODY[]" if body else b"BODY[HEADER.FIELDS")
    except (IMAPClientError, OSError, EOFError) as exc:
        raise MailboxReadError("邮箱未能读取指定邮件。") from exc
    limit = 1700
    item = _message(raw, body, text_limit=limit+1)
    label_body = "正文摘录" if len(raw) >= 65536 or len(item.get("excerpt", "")) > limit else "正文"
    key, label = {"sender": ("from", "发件人"), "subject": ("subject", "主题"),
                  "date": ("date", "时间"), "content": ("excerpt", label_body)}[field]
    return {"summary": f"{label}：{item[key][:limit] or '（未提供）'}",
            "proof": "IMAPClient UID FETCH / BODY.PEEK", "tool": "imap.read_message"}
