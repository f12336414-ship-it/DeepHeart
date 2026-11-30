"""The controller's installed capability versions and their user/bot grants."""

import json
import re
from dataclasses import asdict

from deepheart.bots.registry import RegistryConflict
from deepheart.bots.skills.skill_catalog import ReadOnlySkill, SkillCatalog
from deepheart.scheduling.capability_grants import CapabilityGrants, wake_read_registrations
from deepheart.scheduling.capability_identity import capability_id, credential_context
from deepheart.scheduling.mcp_task_accounts import account_transaction
from deepheart.scheduling.task_ownership import task_binding
from . import discovery
from .workflow_skills import bundled_skills
from .mcp_accounts import digest


_DOC = {"document", "local_document"}


def permission_description(candidate):
    return candidate["permission"].replace("仅本任务使用 ", "可调用 ").replace("本任务只读使用", "只读使用")


def account_consent_note(binding, ticket):
    if binding == "local":
        owner = "本机控制台"
    elif binding.startswith("simulation:"):
        owner = "后台模拟会话"
    elif binding.startswith("web:"):
        owner = "当前网页身份"
    else:
        owner = "当前私聊账号"
    if ticket["granted"]:
        status = "已允许这个 Bot 使用此版本"
    elif ticket["epoch"] > 0:
        status = "对此版本的长期授权已关闭"
    else:
        status = "尚无可复用的长期授权"
    return (f"{owner}{status}。「以后允许」可让这个 Bot 在此身份下复用已登录的账号。"
            "「仅本次」只用于当前任务。")


class CapabilityRegistry(CapabilityGrants):
    def observe(self, candidate, skill=None):
        ident, version = capability_id(candidate), candidate["revision"]
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", version):
            raise ValueError("能力版本无效。")
        manifest = json.dumps(candidate, ensure_ascii=False, sort_keys=True)
        document = json.dumps(asdict(skill), ensure_ascii=False) if skill else None
        with self.db.write() as db:
            db.execute("INSERT OR IGNORE INTO capability_packages(id) VALUES(?)", (ident,))
            db.execute("INSERT OR IGNORE INTO capability_versions VALUES(?,?,?,?)", (ident, version, manifest, document))
            existing = db.execute("SELECT manifest,document FROM capability_versions WHERE id=? AND version=?",
                                  (ident, version)).fetchone()
            if existing["manifest"] != manifest or (document and existing["document"] not in (document, None)):
                raise RegistryConflict("相同版本的来源或内容发生变化。")
            if document and not existing["document"]:
                db.execute("UPDATE capability_versions SET document=? WHERE id=? AND version=?", (document, ident, version))
            package = db.execute("SELECT * FROM capability_packages WHERE id=?", (ident,)).fetchone()
        return {"id": ident, "version": version, "generation": package["generation"],
                "status": self._state(package, version)}

    @staticmethod
    def _state(package, version):
        if package["blocked"]:
            return "disabled"
        return "registered" if package["active"] == version else "discovered"

    def ticket(self, candidate, bot, binding):
        ident, version = capability_id(candidate), candidate["revision"]
        with self.db.connect() as db:
            row = db.execute("""SELECT p.*,coalesce(g.epoch,0) AS epoch,coalesce(g.enabled,0) AS granted
                FROM capability_packages p JOIN capability_versions v ON v.id=p.id
                LEFT JOIN capability_permissions g ON g.id=p.id AND g.version=v.version AND g.bot_id=? AND g.binding=?
                WHERE p.id=? AND v.version=?""", (bot, binding, ident, version)).fetchone()
        if not row:
            return None
        status = self._state(row, version)
        if status == "disabled":
            raise PermissionError("这项能力已在注册中心停用。")
        return {"id": ident, "version": version, "generation": row["generation"], "epoch": row["epoch"],
                "scope": digest([bot, binding]), "status": status, "granted": bool(row["granted"] and status == "registered")}

    @staticmethod
    def _activate(db, package, version):
        if package["blocked"] or package["active"] != version:
            db.execute("UPDATE capability_packages SET active=?,blocked=0,generation=generation+1,edit=edit+1 WHERE id=?",
                       (version, package["id"]))
            if package["active"] is not None or package["blocked"]:
                db.execute("UPDATE capability_permissions SET enabled=0,ciphertext=NULL,epoch=epoch+1 WHERE id=?",
                           (package["id"],))

    def set_state(self, ident, version, status, *, generation=None):
        if status not in {"registered", "disabled"}:
            raise ValueError("未知的能力状态。")
        with self.db.write() as db:
            package = self._package(db, ident, version)
            if generation is not None and generation != package["edit"]:
                raise RegistryConflict("能力状态已变化，请刷新。")
            if status == "registered":
                self._activate(db, package, version)
            elif not package["blocked"]:
                if package["active"] and package["active"] != version:
                    raise RegistryConflict("当前启用版本已经变化。")
                db.execute("UPDATE capability_packages SET blocked=1,generation=generation+1,edit=edit+1 WHERE id=?", (ident,))
                db.execute("UPDATE capability_permissions SET enabled=0,ciphertext=NULL,epoch=epoch+1 WHERE id=?", (ident,))

    @staticmethod
    def _package(db, ident, version):
        package = db.execute("SELECT * FROM capability_packages WHERE id=?", (ident,)).fetchone()
        if package is None:
            raise KeyError("找不到此能力。")
        if not db.execute("SELECT 1 FROM capability_versions WHERE id=? AND version=?", (ident, version)).fetchone():
            raise RegistryConflict("能力版本已变化。")
        return package

    @staticmethod
    def _grant(db, key, enabled):
        previous = db.execute("SELECT enabled FROM capability_permissions WHERE id=? AND version=? AND bot_id=? AND binding=?", key).fetchone()
        if previous and bool(previous["enabled"]) == enabled:
            return
        db.execute("UPDATE capability_packages SET edit=edit+1 WHERE id=?", (key[0],))
        db.execute("""INSERT INTO capability_permissions(id,version,bot_id,binding,enabled,epoch) VALUES(?,?,?,?,?,?)
            ON CONFLICT(id,version,bot_id,binding) DO UPDATE SET enabled=excluded.enabled,
            epoch=epoch+CASE WHEN enabled!=excluded.enabled THEN 1 ELSE 0 END,
            ciphertext=CASE WHEN excluded.enabled=0 THEN NULL ELSE ciphertext END""",
                   (*key, int(enabled), 0 if enabled else 1))

    def set_grant(self, ident, version, bot_id, binding, enabled, *, generation=None):
        with self.db.write() as db:
            package = self._package(db, ident, version)
            if generation is not None and generation != package["edit"]:
                raise RegistryConflict("能力状态已变化，请刷新。")
            if enabled and self._state(package, version) != "registered":
                raise RegistryConflict("请先登记并启用这个确切版本。")
            self._grant(db, (ident, version, bot_id, binding), enabled)

    def use(self, candidate, task, binding, displayed, *, approved=False, once=False):
        """Claim only the revision, owner and permissions which the human actually saw."""
        ident, version, bot = capability_id(candidate), candidate["revision"], task.payload["bot_id"]
        key = (ident, version, bot, binding)
        grant_read = approved and not once and candidate.get("access") == "read"
        with (account_transaction(self.db, task) if grant_read else self.db.write()) as db:
            if grant_read and task_binding(self.root, task, chat_db=db) != binding:
                raise PermissionError("原任务的账号授权已变化。")
            package = self._package(db, ident, version)
            grant = db.execute("SELECT enabled,epoch FROM capability_permissions WHERE id=? AND version=? AND bot_id=? AND binding=?", key).fetchone()
            epoch = grant["epoch"] if grant else 0
            replay = db.execute("SELECT * FROM capability_task_uses WHERE task=? AND id=?", (task.task_id, ident)).fetchone()
            if (replay and not package["blocked"] and package["active"] == version and replay["version"] == version
                    and replay["bot_id"] == bot and replay["binding"] == binding and replay["generation"] == package["generation"]
                    and replay["epoch"] == epoch and bool(replay["persistent"]) == (not once)
                    and (once or (grant and grant["enabled"]))):
                return dict(replay)
            # Another task can install this exact version while this user's first-install
            # form is open. Its explicit approval still addresses the same immutable package.
            first_install_completed = (approved and candidate.get("access") == "read" and "mcp_session" not in task.payload
                                       and displayed.get("status") == "discovered" and displayed["generation"] == 0
                                       and package["generation"] == 1 and package["active"] == version)
            if (package["blocked"] or displayed["id"] != ident or displayed["version"] != version or
                    displayed["scope"] != digest([bot, binding]) or
                    (displayed["generation"] != package["generation"] and not first_install_completed) or
                    displayed["epoch"] != epoch):
                raise PermissionError("这项申请的版本或用户授权已变化，请重新申请。")
            if approved:
                if once and package["active"] not in (None, version):
                    raise PermissionError("仅本次使用不能替换当前已登记的其他版本。")
                if package["active"] not in (None, version) and db.execute("""
                    SELECT 1 FROM capability_permissions WHERE id=? AND version=? AND enabled=1
                    AND (bot_id!=? OR binding!=?) LIMIT 1""", (ident, package["active"], bot, binding)).fetchone():
                    raise PermissionError("此版本还有其他用户或 Bot 在用，请在注册中心确认全局版本切换。")
                self._activate(db, package, version)
                if not once:
                    self._grant(db, key, True)
            elif self._state(package, version) != "registered" or not grant or not grant["enabled"]:
                raise PermissionError("当前 Bot 尚未获准为这位用户使用此版本。")
            current = db.execute("SELECT generation FROM capability_packages WHERE id=?", (ident,)).fetchone()[0]
            grant = db.execute("SELECT epoch FROM capability_permissions WHERE id=? AND version=? AND bot_id=? AND binding=?", key).fetchone()
            epoch = grant[0] if grant else 0
            db.execute("INSERT OR REPLACE INTO capability_task_uses VALUES(?,?,?,?,?,?,?,?)",
                       (task.task_id, ident, version, bot, binding, current, epoch, int(not once)))
            if grant_read:
                wake_read_registrations(db, self.root, task, displayed)
        return {"id": ident, "version": version, "generation": current, "epoch": epoch, "persistent": not once}

    def saved_account(self, task, bundle, binding):
        use = self.check(task.task_id, bundle, task.payload["bot_id"], binding)
        if not use or not use["persistent"]:
            return None
        with self.db.connect() as db:
            row = db.execute("""SELECT ciphertext FROM capability_permissions WHERE id=? AND version=? AND bot_id=?
                AND binding=? AND epoch=? AND enabled=1""", (use["id"], use["version"], use["bot_id"], binding, use["epoch"])).fetchone()
        if row and row[0]:
            from deepheart.runtime.connection_grants import GrantCipher
            return GrantCipher(self.root).open(use["bot_id"], "registry_account", bundle["provider"],
                                               credential_context(use, binding), row[0])[-1]
        return None

    def sealed_account(self, task, bundle, binding, secret):
        use = self.check(task.task_id, bundle, task.payload["bot_id"], binding)
        if use and use["persistent"]:
            from deepheart.runtime.connection_grants import GrantCipher
            sealed = GrantCipher(self.root).seal(use["bot_id"], "registry_account", bundle["provider"],
                                                 credential_context(use, binding), [secret])
            return (sealed, use["id"], use["version"], use["bot_id"], binding, use["epoch"], use["generation"])
        return None

    def skill(self, candidate, catalog):
        for manifest, skill in bundled_skills():
            if manifest == candidate:
                return skill
        if candidate["kind"] == "document":
            with self.db.connect() as db:
                row = db.execute("SELECT document FROM capability_versions WHERE id=? AND version=?",
                                 (capability_id(candidate), candidate["revision"])).fetchone()
            if row and row[0]:
                return ReadOnlySkill(**json.loads(row[0]))
        return discovery.verified_document(candidate, catalog)

    def registered(self, query):
        """Resolve an installed skill locally. Remote tools still negotiate their live MCP contract."""
        self.load_installed()
        with self.db.connect() as db:
            rows = db.execute("""SELECT v.manifest FROM capability_versions v JOIN capability_packages p
                ON v.id=p.id AND v.version=p.active WHERE p.blocked=0""").fetchall()
        result = []
        sources = discovery.publishers(self.root)
        for row in rows:
            item = json.loads(row[0])
            if item["kind"] in _DOC:
                if query.requires == "guidance" and query.service == item["name"]:
                    result.append(item)
            elif item.get("access") == query.requires and query.service in sources.get(item["provider"], {}).get("aliases", ()):
                result.append(item)
        return result

    def load_installed(self):
        for candidate, skill in bundled_skills():
            ident, version = capability_id(candidate), candidate["revision"]
            with self.db.connect() as db:
                row = db.execute("SELECT 1 FROM capability_versions WHERE id=? AND version=?", (ident, version)).fetchone()
            if not row:
                self.observe(candidate, skill)
            # Only the first shipped version is preinstalled. An updated or disabled version stays under admin control.
            with self.db.connect() as db:
                pending = db.execute("SELECT 1 FROM capability_packages WHERE id=? AND active IS NULL AND generation=0 AND blocked=0",
                                     (ident,)).fetchone()
            if pending:
                self._install_first(ident, version)
        self._known_sessions()

    def _install_first(self, ident, version):
        with self.db.write() as db:
            db.execute("""UPDATE capability_packages SET active=?,edit=edit+1,generation=generation+1 WHERE id=?
                AND active IS NULL AND generation=0 AND blocked=0""", (version, ident))

    def _known_sessions(self):
        # Existing task approvals prove installation of metadata only. Neither account nor user grants are imported.
        with self.db.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tasks'").fetchone():
                return
            rows = db.execute("""SELECT DISTINCT json_extract(payload,'$.mcp_session.bundle') FROM tasks
                WHERE json_type(payload,'$.mcp_session.bundle')='object' AND NOT EXISTS (
                    SELECT 1 FROM capability_versions v JOIN capability_packages p ON p.id=v.id
                    WHERE v.version=json_extract(tasks.payload,'$.mcp_session.bundle.revision')
                    AND (p.active IS NOT NULL OR p.generation>0 OR p.blocked=1))""").fetchall()
        sources = discovery.publishers(self.root)
        for row in rows:
            item = json.loads(row[0])
            spec = sources.get(item.get("provider"), {})
            version = item.get("revision")
            if (item.get("kind") != "account_mcp" or not spec.get("session") or spec["session"] != item.get("account")
                    or item.get("endpoint") != spec.get("endpoint") or item.get("source") != spec.get("source")
                    or version != digest({k:v for k,v in item.items() if k != "revision"})):
                continue
            ref = self.observe(item)
            self._install_first(ref["id"], version)

    def inventory(self):
        self.load_installed()
        with self.db.connect() as db:
            rows = db.execute("SELECT v.*,p.active,p.blocked,p.edit FROM capability_versions v JOIN capability_packages p USING(id) ORDER BY v.rowid DESC").fetchall()
            all_grants = db.execute("SELECT id,version,bot_id,binding FROM capability_permissions WHERE enabled=1 ORDER BY bot_id,binding").fetchall()
        entries = []
        for row in rows:
            c = json.loads(row["manifest"])
            doc = c["kind"] in _DOC
            available_tools = [] if doc else sorted(c["operations"]) if c["kind"] == "account_mcp" else [c["name"]]
            entries.append({"id":row["id"], "version":row["version"], "kind":"skill" if doc else "mcp",
                            "name":c["name"], "provider":c["provider"], "source":c["source"], "permission":permission_description(c),
                            "status":self._state(row, row["version"]), "generation":row["edit"], "tools":available_tools,
                            "runtime":c.get("runtime") or ("只读沙箱" if doc else "远程 MCP（HTTPS）"),
                            "dependencies":[dependency["label"] for dependency in c.get("dependencies", [])],
                            "grants":[{"bot_id":g["bot_id"],"binding":g["binding"]} for g in all_grants
                                      if (g["id"],g["version"]) == (row["id"],row["version"])]})
        sources = [{"id":k,"name":(spec.get("session") or {}).get("name",k),"kind":"mcp"}
                   for k,spec in discovery.publishers(self.root).items() if spec.get("endpoint")]
        sources.extend([{"id":"deepheart-skills","name":"随包工作流 Skill","kind":"skill"},
                        {"id":"local-skills","name":"本地审核的 Skill","kind":"skill"},
                        {"id":"anthropic-skills","name":"Anthropic Skills","kind":"skill"}])
        return {"entries":entries,"sources":sources}

    def discover(self, service, requires):
        query = discovery.DiscoveryQuery(service=service, operation=service, intent="inquire", requires=requires)
        catalog = SkillCatalog.from_environment(self.root)
        shipped = [c for c, _ in bundled_skills() if service in {c["name"], "deepheart-skills"}]
        if requires == "guidance" and shipped:
            candidates, errors = shipped, []
        elif requires == "guidance" and service == "local-skills":
            candidates, errors = discovery.local_documents(catalog), []
        else:
            candidates, _, _, errors = discovery.search_catalogs(self.root, query, catalog, inspect_only=True)
        selected = []
        for c in candidates:
            if c["kind"] in _DOC:
                if not (c in shipped or service == c["name"] or (service == "local-skills" and c["kind"] == "local_document")
                        or (service == "anthropic-skills" and c["kind"] == "document")):
                    continue
                skill = self.skill(c, catalog)
                if skill is None:
                    continue
            else:
                skill = None
            selected.append(self.observe(c, skill))
        if not selected:
            raise ValueError("未取得可核验的能力版本。" + ("暂未连通：" + "、".join(errors) if errors else ""))
        return selected
