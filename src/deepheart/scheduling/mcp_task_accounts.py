"""Keep account selection and wakeups scoped to an active task permission."""

from contextlib import contextmanager

from deepheart.runtime.connection_grants import GrantCipher
from deepheart.runtime.storage.store import submission_digest
from .capability_identity import capability_id, credential_context
from .task_ownership import task_binding


def _shared_secret(cipher, provider, permission):
    secret, = cipher.open(permission["bot_id"], "registry_account", provider,
                          credential_context(permission, permission["binding"]), permission["ciphertext"])
    return secret


def task_ciphertext(root, task, permission):
    bundle = task.payload["mcp_session"]["bundle"]
    bot, provider = task.payload["bot_id"], bundle["provider"]
    cipher = GrantCipher(root)
    secret = _shared_secret(cipher, provider, permission)
    return cipher.seal(bot, "account_mcp", provider, task.task_id, [bundle["endpoint"], bundle["revision"], secret])


def can_refresh_shared(conn, root, task, permission):
    previous = conn.execute("SELECT revision,ciphertext FROM task_mcp_grants WHERE task_id=?", (task.task_id,)).fetchone()
    if not previous:
        return True
    bundle = task.payload["mcp_session"]["bundle"]
    if not permission["ciphertext"] or previous["revision"] != bundle["revision"]:
        return False
    cipher = GrantCipher(root)
    prior = cipher.open(task.payload["bot_id"], "account_mcp", bundle["provider"], task.task_id, previous["ciphertext"])
    return prior == [bundle["endpoint"], bundle["revision"], _shared_secret(cipher, bundle["provider"], permission)]


@contextmanager
def account_transaction(db, task):
    with db.connect() as conn, conn:
        if "chat_context" in task.payload:
            # Hold the private-message authorization stable through the queue commit.
            chat_path = db.path.parent / "notifications.sqlite"
            if not chat_path.is_file():
                raise PermissionError("原私聊授权已失效。")
            conn.execute("ATTACH DATABASE ? AS channel", (str(chat_path),))
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def covered_read_registration(conn, root, task, detail):
    """Only initial read requests can return to discovery under a later durable grant."""
    action = detail.get("action", {})
    candidate, ticket = action.get("candidate", {}), action.get("registry") or {}
    call = task.payload.get("tool_call") or {}
    query = call.get("arguments", {})
    if (detail.get("kind") != "approval_required" or task.approval or task.cancel_requested
            or task.payload.get("kind") != "connection" or "mcp_session" in task.payload
            or action.get("kind") not in {"enable_capability", "grant_capability"} or action.get("task") != task.task_id
            or call.get("tool") != "capability.discover" or query.get("intent") != "execute" or query.get("requires") != "read"
            or candidate.get("kind") not in {"mcp", "account_mcp"} or candidate.get("access") != "read"
            or ticket.get("status") not in {"discovered", "registered"} or ticket.get("granted") is not False
            or detail.get("action_sha256") != submission_digest(action)):
        return False
    ident, version, bot = capability_id(candidate), candidate["revision"], task.payload["bot_id"]
    try:
        binding = task_binding(root, task, chat_db=conn)
    except PermissionError:
        return False
    if (ticket.get("id") != ident or ticket.get("version") != version
            or ticket.get("scope") != submission_digest([bot, binding])):
        return False
    # Activation advances the package generation; re-enabling an explicitly disabled grant
    # advances its epoch. A later disable, re-enable or version switch invalidates older forms.
    generation = ticket["generation"] + int(ticket["status"] == "discovered")
    epoch = ticket["epoch"] + int(ticket["epoch"] > 0)
    return conn.execute("""SELECT 1 FROM capability_packages p JOIN capability_permissions g ON g.id=p.id
        WHERE p.id=? AND p.blocked=0 AND p.active=? AND p.generation=? AND g.version=p.active
        AND g.bot_id=? AND g.binding=? AND g.enabled=1 AND g.epoch=?
        AND NOT EXISTS(SELECT 1 FROM task_mcp_grants WHERE task_id=?)
        AND NOT EXISTS(SELECT 1 FROM task_deliveries WHERE task_id=?)""",
        (ident, version, generation, bot, binding, epoch, task.task_id, task.task_id)).fetchone() is not None


def current_permission(conn, root, task):
    bundle = task.payload["mcp_session"]["bundle"]
    if task.payload.get("kind") != "connection" or bundle.get("kind") != "account_mcp":
        return None
    binding = task_binding(root, task, chat_db=conn)
    return conn.execute("""SELECT u.*,g.ciphertext FROM capability_task_uses u
        JOIN capability_packages p ON p.id=u.id AND p.active=u.version AND p.generation=u.generation AND p.blocked=0
        JOIN capability_permissions g ON g.id=u.id AND g.version=u.version AND g.bot_id=u.bot_id
            AND g.binding=u.binding AND g.epoch=u.epoch AND g.enabled=1
        WHERE u.task=? AND u.id=? AND u.version=? AND u.bot_id=? AND u.binding=? AND u.persistent=1""",
        (task.task_id, capability_id(bundle), bundle["revision"], task.payload["bot_id"], binding)).fetchone()


def before_first_account(conn, task):
    state = task.payload["mcp_session"]
    return (not task.approval and not (task.pause_detail or {}).get("action")
            and not state.keys() - {"bundle", "completed", "steps"} and not state.get("completed") and not state.get("steps")
            and not conn.execute("""SELECT 1 FROM task_mcp_grants WHERE task_id=?
                UNION ALL SELECT 1 FROM task_deliveries WHERE task_id=? LIMIT 1""",
                (task.task_id, task.task_id)).fetchone())


def waiting_rows(conn, source, permission):
    return conn.execute("""SELECT t.* FROM tasks t JOIN capability_task_uses u ON u.task=t.task_id
        WHERE t.status='paused' AND t.cancel_requested=0 AND t.task_id!=? AND u.persistent=1
        AND json_extract(t.pause_detail,'$.kind')='connection_authorization'
        AND json_extract(t.pause_detail,'$.connector')='account_mcp'
        AND json_extract(t.pause_detail,'$.await_first_shared_account')=1
        AND (json_type(t.payload,'$.chat_context') IS NOT NULL)=?
        AND u.id=? AND u.version=? AND u.bot_id=? AND u.binding=? AND u.generation=? AND u.epoch=?""",
        (source.task_id, "chat_context" in source.payload, permission["id"], permission["version"],
         permission["bot_id"], permission["binding"], permission["generation"], permission["epoch"])).fetchall()
