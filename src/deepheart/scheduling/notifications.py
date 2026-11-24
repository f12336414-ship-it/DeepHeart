"""Durable inbox cursors and a per-recipient notification outbox."""

import hashlib
import json
import time
from pathlib import Path

from deepheart.runtime.storage.store import _SQLite

MAX_WAIT = 15 * 24 * 60 * 60


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS bindings(
 id TEXT PRIMARY KEY, bot TEXT NOT NULL, channel TEXT NOT NULL, sealed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS subscriptions(
 id TEXT PRIMARY KEY, bot TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL,
 endpoint TEXT NOT NULL, username_format TEXT NOT NULL, validity INTEGER NOT NULL,
 last_uid INTEGER NOT NULL, retention INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 error TEXT, checked REAL);
CREATE TABLE IF NOT EXISTS targets(sub TEXT NOT NULL, binding TEXT NOT NULL,
 validity INTEGER NOT NULL, after_uid INTEGER NOT NULL, PRIMARY KEY(sub,binding));
CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY, sub TEXT NOT NULL, uid INTEGER NOT NULL,
 created REAL NOT NULL, content TEXT NOT NULL,validity INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS deliveries(
 id TEXT PRIMARY KEY, notice TEXT NOT NULL, binding TEXT NOT NULL, state TEXT NOT NULL,
 expires REAL NOT NULL, next_try REAL NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
 claimed REAL, receipt TEXT, error TEXT, published REAL NOT NULL DEFAULT 0,
 lane TEXT NOT NULL DEFAULT 'notifications', accepted_at REAL, quote_alias TEXT);
CREATE INDEX IF NOT EXISTS delivery_due ON deliveries(state,next_try);
CREATE TABLE IF NOT EXISTS chat_endpoints(
 binding TEXT PRIMARY KEY REFERENCES bindings(id), peer TEXT UNIQUE NOT NULL, bots TEXT NOT NULL, enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS chat_inbox(
 id TEXT PRIMARY KEY, binding TEXT NOT NULL, platform_id TEXT NOT NULL, text TEXT NOT NULL, quoted TEXT,
 created REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL DEFAULT 'new', route TEXT,
 published REAL NOT NULL DEFAULT 0, error TEXT, UNIQUE(binding,platform_id));
CREATE INDEX IF NOT EXISTS chat_due ON chat_inbox(state,published);
CREATE TABLE IF NOT EXISTS chat_simulations(inbound TEXT PRIMARY KEY REFERENCES chat_inbox(id));
CREATE TABLE IF NOT EXISTS chat_dialog_starts(
 binding TEXT NOT NULL REFERENCES bindings(id), started REAL NOT NULL,
 PRIMARY KEY(binding,started));
CREATE TABLE IF NOT EXISTS chat_reply_context(inbound TEXT PRIMARY KEY REFERENCES chat_inbox(id), sealed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS chat_poll_cursors(binding TEXT PRIMARY KEY REFERENCES bindings(id), cursor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_replies(
 id TEXT PRIMARY KEY, inbound TEXT NOT NULL, content TEXT NOT NULL, bot TEXT, ref TEXT);
CREATE INDEX IF NOT EXISTS chat_replies_by_inbound ON chat_replies(inbound);
CREATE TABLE IF NOT EXISTS chat_web_forms(
 reply TEXT PRIMARY KEY REFERENCES chat_replies(id), token TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS chat_listed_mail(
 reply TEXT NOT NULL REFERENCES chat_replies(id), position INTEGER NOT NULL, ref TEXT NOT NULL,
 provider TEXT NOT NULL, account TEXT NOT NULL, endpoint TEXT NOT NULL, username_format TEXT NOT NULL,
 validity INTEGER NOT NULL, uid INTEGER NOT NULL, PRIMARY KEY(reply,position));
CREATE INDEX IF NOT EXISTS chat_listed_mail_by_ref ON chat_listed_mail(ref);
"""


class Notifications:
    def __init__(self, state_dir: Path):
        self.db = _SQLite(state_dir / "notifications.sqlite", _SCHEMA)

    def subscribe(self, bot, provider, account, plan, cursor, channel, binding, sealed, retention=MAX_WAIT):
        if not 1 <= retention <= MAX_WAIT:
            raise ValueError("待领取时长须在 1 秒到 15 天之间。")
        sub = identity(bot, provider, account, "INBOX")
        with self.db.write() as con:
            con.execute("INSERT INTO bindings VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET sealed=excluded.sealed",
                        (binding, bot, channel, sealed))
            con.execute("""INSERT INTO subscriptions
                (id,bot,provider,account,endpoint,username_format,validity,last_uid,retention)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET active=1,error=NULL,
                validity=excluded.validity,last_uid=excluded.last_uid,endpoint=excluded.endpoint,
                username_format=excluded.username_format,retention=excluded.retention
                WHERE active=0 OR validity!=excluded.validity""",
                        (sub, bot, provider, account, plan.endpoint, plan.username_format, *cursor, retention))
            con.execute("""INSERT INTO targets(sub,binding,validity,after_uid) VALUES(?,?,?,?)
                ON CONFLICT(sub,binding) DO UPDATE SET validity=excluded.validity,after_uid=excluded.after_uid
                WHERE targets.validity!=excluded.validity""", (sub, binding, *cursor))
        return sub

    def subscriptions(self):
        with self.db.connect() as con:
            return [dict(r) for r in con.execute("SELECT * FROM subscriptions WHERE active=1")]

    def stop(self, bot, sub):
        with self.db.write() as con:
            changed = con.execute("UPDATE subscriptions SET active=0,error='stopped' WHERE bot=? AND id=?",
                                  (bot, sub))
            if changed.rowcount:
                con.execute("""UPDATE deliveries SET state='stopping' WHERE state='claimed'
                               AND notice IN (SELECT id FROM notices WHERE sub=?)""", (sub,))
                con.execute("""UPDATE deliveries SET state='cancelled' WHERE state='pending'
                               AND notice IN (SELECT id FROM notices WHERE sub=?)""", (sub,))
                con.execute("DELETE FROM targets WHERE sub=?", (sub,))
                con.execute("""UPDATE bindings SET sealed=X'' WHERE bot=? AND id NOT IN (SELECT binding FROM targets)
                               AND id NOT IN (SELECT binding FROM chat_endpoints WHERE enabled=1)""",
                            (bot,))
            return bool(changed.rowcount)

    def commit_page(self, sub, validity, uids, clock=time.time):
        now = clock()
        with self.db.write() as con:
            row = con.execute("SELECT * FROM subscriptions WHERE id=? AND active=1", (sub["id"],)).fetchone()
            if not row or row["validity"] != sub["validity"] or row["last_uid"] != sub["last_uid"]:
                return
            if validity != row["validity"]:
                con.execute("UPDATE subscriptions SET error='mailbox_identity_changed',active=0,checked=? WHERE id=?",
                            (now, row["id"]))
                return
            targets = con.execute("SELECT binding,after_uid FROM targets WHERE sub=? AND validity=?",
                                  (row["id"], validity)).fetchall()
            for uid in sorted(set(uids)):
                if uid <= row["last_uid"]:
                    continue
                notice = identity(row["id"], validity, uid)
                content = f"DeepHeart 邮箱通知：你的收件箱收到了一封新邮件。\n通知编号 FB-{notice[:10]}"
                con.execute("INSERT OR IGNORE INTO notices(id,sub,uid,created,content,validity) VALUES(?,?,?,?,?,?)",
                            (notice, row["id"], uid, now, content, validity))
                for dest in targets:
                    if uid <= dest["after_uid"]:
                        continue
                    binding = dest["binding"]
                    con.execute("""INSERT OR IGNORE INTO deliveries(id,notice,binding,state,expires,next_try)
                                   VALUES(?,?,?,'pending',?,?)""",
                                (identity(notice, binding), notice, binding, now + row["retention"], now))
            con.execute("UPDATE subscriptions SET last_uid=?,checked=?,error=NULL WHERE id=?",
                        (max([row["last_uid"], *uids]), now, row["id"]))

    def pending(self, now, lane="notifications"):
        with self.db.write() as con:
            con.execute("UPDATE deliveries SET state='expired' WHERE state='pending' AND expires<=?", (now,))
            con.execute("""UPDATE deliveries SET state='unknown',error='interrupted_after_claim'
                           WHERE state IN ('claimed','stopping') AND claimed<?""", (now - 180,))
            con.execute("""UPDATE notices SET content='' WHERE content!='' AND NOT EXISTS(
                SELECT 1 FROM deliveries WHERE notice=notices.id AND state IN ('pending','claimed'))""")
            return [dict(r) for r in con.execute("""SELECT id,expires,attempt FROM deliveries
                WHERE state='pending' AND next_try<=? AND published<=? AND lane=?
                ORDER BY published,next_try,id LIMIT 250""", (now, now, lane))]

    def published(self, delivery, attempt, now):
        with self.db.write() as con:
            con.execute("UPDATE deliveries SET published=? WHERE id=? AND attempt=? AND state='pending'",
                        (now + 30, delivery, attempt))

    def read_failed(self, sub, now):
        with self.db.write() as con:
            con.execute("UPDATE subscriptions SET checked=?,error='imap_read_failed' WHERE id=? AND active=1",
                        (now, sub["id"]))

    def claim(self, delivery, attempt, now, lane="notifications"):
        with self.db.write() as con:
            changed = con.execute("""UPDATE deliveries SET state='claimed',claimed=?
                WHERE id=? AND state='pending' AND attempt=? AND next_try<=? AND expires>? AND lane=?""",
                                  (now, delivery, attempt, now, now, lane))
            if not changed.rowcount:
                return None
            if lane == "replies":
                row = con.execute("""SELECT b.*,r.content,ctx.sealed AS reply_context,f.token AS form_token,
                    i.id AS inbound_id,
                    CASE WHEN sim.inbound IS NULL THEN i.platform_id END AS reply_to,
                    (SELECT count(*) FROM chat_replies other WHERE other.inbound=r.inbound AND other.rowid<=r.rowid)
                    AS sequence FROM deliveries d
                    JOIN chat_replies r ON r.id=d.notice JOIN chat_inbox i ON i.id=r.inbound
                    LEFT JOIN chat_simulations sim ON sim.inbound=i.id
                    LEFT JOIN chat_reply_context ctx ON ctx.inbound=i.id
                    LEFT JOIN chat_web_forms f ON f.reply=r.id
                    JOIN bindings b ON b.id=i.binding AND b.id=d.binding
                    JOIN chat_endpoints e ON e.binding=b.id AND e.enabled=1 WHERE d.id=?
                    AND (r.bot IS NULL OR r.bot IN (SELECT value FROM json_each(e.bots)))""",(delivery,)).fetchone()
                if not row:
                    con.execute("UPDATE deliveries SET state='cancelled' WHERE id=?", (delivery,))
                    return None
            else:
                row = con.execute("""SELECT b.*, n.content FROM deliveries d JOIN bindings b ON b.id=d.binding
                                      JOIN notices n ON n.id=d.notice WHERE d.id=?""", (delivery,)).fetchone()
            return dict(row)

    def finish(self, delivery, attempt, state, *, receipt=None, error=None, retry_at=0, quote_alias=None):
        with self.db.write() as con:
            con.execute("""UPDATE deliveries SET state=CASE WHEN state='stopping' AND ?='pending'
                           THEN 'cancelled' ELSE ? END, receipt=?, error=?,next_try=?,published=0,attempt=attempt+?,
                           accepted_at=?,quote_alias=?
                           WHERE id=? AND attempt=? AND (state IN ('claimed','stopping')
                           OR (state='unknown' AND ?='accepted'))""",
                        (state, state, receipt, error, retry_at, int(state == "pending"),
                         time.time() if state == "accepted" else None, quote_alias, delivery, attempt, state))

    def status(self, bot):
        with self.db.connect() as con:
            subs = con.execute("SELECT id,provider,active,checked,error FROM subscriptions WHERE bot=?", (bot,))
            deliveries = con.execute("""SELECT substr(n.id,1,10) AS marker,b.channel,d.state,d.receipt,d.error
                FROM deliveries d JOIN notices n ON d.notice=n.id JOIN bindings b ON d.binding=b.id
                WHERE b.bot=? ORDER BY n.created DESC LIMIT 20""", (bot,))
            return {"subscriptions": [dict(r) for r in subs], "deliveries": [dict(r) for r in deliveries]}
