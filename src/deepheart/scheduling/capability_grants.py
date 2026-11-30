"""Task-scoped access to centrally registered capabilities on the scheduler database."""

from deepheart.runtime.storage.store import _SQLite
from .capability_identity import capability_id
from .mcp_task_accounts import covered_read_registration
from .scheduler import _task, queue_for
from .task_ownership import task_binding


_SCHEMA = """
CREATE TABLE IF NOT EXISTS capability_packages(
 id TEXT PRIMARY KEY, active TEXT, blocked INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0, edit INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS capability_versions(
 id TEXT NOT NULL, version TEXT NOT NULL, manifest TEXT NOT NULL, document TEXT,
 PRIMARY KEY(id,version));
CREATE TABLE IF NOT EXISTS capability_permissions(
 id TEXT NOT NULL, version TEXT NOT NULL, bot_id TEXT NOT NULL, binding TEXT NOT NULL,
 enabled INTEGER NOT NULL, epoch INTEGER NOT NULL DEFAULT 0, ciphertext BLOB,
 PRIMARY KEY(id,version,bot_id,binding));
CREATE TABLE IF NOT EXISTS capability_task_uses(
 task TEXT NOT NULL, id TEXT NOT NULL, version TEXT NOT NULL, bot_id TEXT NOT NULL, binding TEXT NOT NULL,
 generation INTEGER NOT NULL, epoch INTEGER NOT NULL, persistent INTEGER NOT NULL, PRIMARY KEY(task,id));
"""


def wake_read_registrations(conn, root, source, ticket):
    rows = conn.execute("""SELECT * FROM tasks WHERE status='paused' AND cancel_requested=0 AND steer_version=0
        AND approval IS NULL AND json_extract(pause_detail,'$.kind')='approval_required'
        AND json_extract(pause_detail,'$.action.registry.id')=? AND json_extract(pause_detail,'$.action.registry.version')=?
        AND json_extract(pause_detail,'$.action.registry.scope')=? AND json_extract(payload,'$.bot_id')=?
        AND (json_type(payload,'$.chat_context') IS NOT NULL)=?""",
        (ticket["id"], ticket["version"], ticket["scope"], source.payload["bot_id"], "chat_context" in source.payload))
    for row in rows.fetchall():
        waiter = _task(row)
        if covered_read_registration(conn, root, waiter, waiter.pause_detail):
            conn.execute("UPDATE tasks SET status='queued',pause_detail=NULL WHERE task_id=?", (waiter.task_id,))


class CapabilityGrants:
    def __init__(self, root):
        self.root = root
        # The task transition and its account grant can commit in the same SQLite transaction.
        self.db = _SQLite(root / "queue.sqlite", _SCHEMA)

    def check(self, task_id, candidate, bot, binding=None):
        """Validate a pinned version and its consent. A pre-registry task may have no use record."""
        ident, version = capability_id(candidate), candidate["revision"]
        with self.db.connect() as db:
            db.execute("BEGIN")
            package = db.execute("SELECT * FROM capability_packages WHERE id=?", (ident,)).fetchone()
            use = db.execute("SELECT * FROM capability_task_uses WHERE task=? AND id=?", (task_id, ident)).fetchone()
            if package and (package["blocked"] or (package["active"] and package["active"] != version)):
                raise PermissionError("能力已停用或版本已变更。")
            # A signed historical task used its own account without an entry in this table.
            # It cannot establish consent after an administrator changed either grant generation.
            if not use:
                if not package or candidate["kind"] not in {"account_mcp", "mcp"}:
                    return None
                if binding is None:
                    binding = task_binding(self.root, queue_for(self.root).get(task_id))
                prior = db.execute("""SELECT epoch FROM capability_permissions
                    WHERE id=? AND version=? AND bot_id=? AND binding=?""", (ident, version, bot, binding)).fetchone()
                if package["generation"] > 1 or (prior and prior["epoch"] > 0):
                    raise PermissionError("原任务授权后能力已停用或权限已变更，请重新授权后发起任务。")
                return None
            grant = db.execute(
                "SELECT enabled,epoch FROM capability_permissions WHERE id=? AND version=? AND bot_id=? AND binding=?",
                (ident, version, bot, use["binding"]),
            ).fetchone()
        if binding is None:
            binding = task_binding(self.root, queue_for(self.root).get(task_id))
        if (not package or package["active"] != version or use["version"] != version or use["bot_id"] != bot
                or use["binding"] != binding or use["generation"] != package["generation"]
                or use["epoch"] != (grant["epoch"] if grant else 0) or (use["persistent"] and not (grant and grant["enabled"]))):
            raise PermissionError("这项任务的能力授权已被撤销或替换。")
        return dict(use)
