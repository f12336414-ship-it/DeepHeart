"""Read public catalogs and verify task-scoped capabilities without running downloaded code."""

import asyncio
import hashlib
import io
import json
import os
import re
import stat
import zipfile
from datetime import timedelta
from typing import Literal
from urllib.parse import urlsplit

import httpx
import jmespath
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, Field

from .mcp_accounts import _listed_tools, confirmed_result, digest, account_manifest, check_live_access
from deepheart.bots.skills.skill_catalog import SKILLS_REPO, ReadOnlySkill, documentation_skill_metadata
from deepheart.bots.recipes import read_recipe_content


class DiscoveryQuery(BaseModel):
    """Find a way to perform a missing operation. Use a public service/skill slug, never account data."""
    model_config = ConfigDict(extra="forbid")
    service: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,47}$", description="Public English product or skill name")
    operation: str = Field(min_length=1, max_length=120, description="Requested operation in the user's language")
    intent: Literal["inquire", "execute"]
    requires: Literal["guidance", "read", "write"] = Field(
        description="guidance for working with supplied text, read for external data, write for external changes")


PUBLIC_DIRECTORY = "https://api.github.com/repos/punkpeye/awesome-mcp-servers/readme"
MCP_REGISTRY = "https://registry.modelcontextprotocol.io/v0.1/servers"

# Publisher-reviewed endpoints and tools that the controller can actually enable.
# Listings from the public directory alone never grant network access or executable permissions.
PUBLISHERS = {
    "liepin": {
        "aliases": {"liepin", "liepin-jobs"}, "source": "https://www.liepin.com/mcp/auth",
        "endpoint": "https://open-agent.liepin.com/mcp/user", "tools": {"user-search-job", "my-resume"},
        "write_tools": {"user-apply-job": "data.applicationId || data.applyId || applicationId || applyId"},
        "review": {"subject": "简历", "tool": "my-resume", "next_action": "查找岗位",
                   "criteria": "展示实际的求职方向、工作经历、项目和教育背景。检查信息是否完整、经历是否清楚、成果是否有依据。"},
        "unversioned_record": True,
        "session": {"name": "猎聘求职 MCP", "authorization_url": "https://www.liepin.com/mcp/auth",
                    "header": "x-user-token", "probe": "user-search-job", "probe_arguments": {"jobName": "软件测试", "page": 0}},
    },
    "microsoft-learn": {
        "aliases": {"microsoft", "microsoft-learn", "microsoft-docs", "azure", "mslearn"},
        "source": "https://learn.microsoft.com/en-us/training/support/mcp",
        "endpoint": "https://learn.microsoft.com/api/mcp",
        "tools": {"microsoft_docs_search", "microsoft_code_sample_search"},
    },
    "zhihu": {
        "aliases": {"zhihu"}, "source": "https://developer.zhihu.com/", "tools": set(),
        "reference": "https://developer-cdn.zhihu.com/zhihu-cli/releases/stable/skill/zhihu-cli-skill.zip",
        "reference_member": "zhihu/references/creator.md",
    },
}


class AccountSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    authorization_url: str
    header: str = Field(pattern=r"^(Authorization|[xX]-[A-Za-z0-9-]+)$")
    probe: str
    probe_arguments: dict = Field(default_factory=dict)


class RecordReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=30)
    tool: str = Field(min_length=1, max_length=80)
    next_action: str = Field(min_length=1, max_length=60)
    criteria: str = Field(min_length=1, max_length=450)


class Publisher(BaseModel):
    model_config = ConfigDict(extra="forbid")
    aliases: set[str]
    source: str
    endpoint: str
    tools: set[str] = Field(default_factory=set)
    write_tools: dict[str, str] = Field(default_factory=dict)
    write_bindings: set[str] = Field(default_factory=set)
    session: AccountSession | None = None
    review: RecordReview | None = None


def publishers(root):
    sources = dict(PUBLISHERS)
    path = root / "capability_sources.json"
    if not path.exists():
        return sources
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or path.is_symlink() or path.is_junction()
            or (os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o022))):
        raise PermissionError("能力来源配置必须由控制器所有。")
    for name, entry in json.loads(read_recipe_content(path)).items():
        spec = Publisher.model_validate(entry)
        spec.aliases.add(name)
        if (not (spec.tools or spec.write_tools) or spec.tools.intersection(spec.write_tools)
                or (spec.write_tools and not spec.write_bindings and not spec.session)
                or (spec.session and spec.session.probe not in spec.tools)
                or (spec.review and (not spec.session or spec.review.tool not in spec.tools))):
            raise ValueError("需分别列出允许的读取和写入工具。")
        for expression in spec.write_tools.values():
            jmespath.compile(expression)
        if name in sources:
            spec.aliases.update(sources[name]["aliases"])
        if (any(not re.fullmatch("[a-z0-9][a-z0-9-]{0,47}", alias) for alias in spec.aliases)
                or any(spec.aliases & known["aliases"] for other, known in sources.items() if other != name)):
            raise ValueError("能力来源名称无效或重复。")
        for url in (spec.endpoint, spec.source, *([spec.session.authorization_url] if spec.session else [])):
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("能力来源须为不含凭据的 HTTPS 地址。")
        sources[name] = {**sources.get(name, {}), **spec.model_dump(exclude_none=True)}
    return sources


def _get(url, *, params=None, raw=False, binary=False, limit=2_000_000):
    headers = {"Accept": "application/vnd.github.raw+json" if raw else "application/json"}
    with httpx.stream("GET", url, params=params, headers=headers, timeout=7, follow_redirects=False) as response:
        response.raise_for_status()
        data = bytearray()
        for part in response.iter_bytes():
            data.extend(part)
            if len(data) > limit:
                raise ValueError("目录响应过大")
    if binary:
        return bytes(data)
    return data.decode() if raw else json.loads(data)


def public_documents():
    tree = _get(SKILLS_REPO + "/git/trees/main", params={"recursive": "1"})
    if tree.get("truncated"):
        raise ValueError("技能目录不完整")
    by_folder = {}
    for entry in tree["tree"]:
        match = re.fullmatch(r"skills/([a-z0-9-]+)/(.+)", entry["path"])
        if match:
            by_folder.setdefault(match[1], {})[match[2]] = entry
    documents = []
    for name, files in by_folder.items():
        if "SKILL.md" not in files or set(files) - {"SKILL.md", "LICENSE", "LICENSE.txt", "LICENSE.md"}:
            continue
        item = files["SKILL.md"]
        if item.get("mode") == "100644" and item.get("size", 65537) <= 65536 and re.fullmatch("[0-9a-f]{40}", item["sha"]):
            documents.append(dict(kind="document", name=name, source=SKILLS_REPO + "/git/blobs/" + item["sha"],
                                  revision=item["sha"], permission="本任务只读使用 SKILL.md", provider="Anthropic"))
    return documents


def verified_document(candidate, catalog):
    if candidate["kind"] == "local_document":
        return next((s for s in catalog.reviewed_documents() if s.name == candidate["name"]
                     and s.sha256 == candidate["revision"] and s.source == candidate["source"]), None)
    sha = candidate["revision"]
    if not re.fullmatch("[0-9a-f]{40}", sha) or candidate["source"] != SKILLS_REPO + "/git/blobs/" + sha:
        raise ValueError("技能来源无效")
    text = _get(candidate["source"], raw=True, limit=65536)
    data = text.encode()
    if hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != sha:
        raise ValueError("技能内容与已列出的版本不一致")
    name, description = documentation_skill_metadata(text)
    if name != candidate["name"]:
        raise ValueError("技能名称不匹配")
    return ReadOnlySkill(name, description, text, hashlib.sha256(data).hexdigest(),
                         candidate["source"], "operator", sha)


async def _mcp(provider, config, access, expected=None, arguments=None, *, before_write=None):
    async with asyncio.timeout(22), httpx.AsyncClient(follow_redirects=False, timeout=12) as client:
        async with streamable_http_client(config["endpoint"], http_client=client) as (rx, tx, _), ClientSession(rx, tx) as session:
            await session.initialize()
            tools = await _listed_tools(session)
            found = []
            for tool in tools:
                writable = access == "write"
                approved_names = config.get("write_tools" if writable else "tools", set())
                if (tool.name not in approved_names or not tool.annotations
                        or tool.annotations.readOnlyHint is not (not writable)):
                    continue
                contract = dict(endpoint=config["endpoint"], name=tool.name, schema=tool.inputSchema,
                                output_schema=tool.outputSchema,
                                annotations=tool.annotations.model_dump(mode="json"), description=tool.description)
                if writable:
                    contract["receipt"] = config["write_tools"][tool.name]
                item = dict(kind="mcp", provider=provider, name=tool.name, source=config["source"], endpoint=config["endpoint"],
                            revision=digest(contract), schema=tool.inputSchema, access=access,
                            permission="向此服务发送写入请求，执行前另行确认具体参数" if writable else "向此服务提交查询，只读")
                found.append(item)
                if expected == item and arguments is not None:
                    from jsonschema import validate
                    validate(arguments, tool.inputSchema)
                    check_live_access()
                    if writable:
                        if before_write is None:
                            raise PermissionError("写入需要已审核任务的发送记录。")
                        before_write()
                    result = await session.call_tool(tool.name, arguments, read_timeout_seconds=timedelta(seconds=12))
                    return confirmed_result(result, contract.get("receipt"))
            if expected is not None and expected not in found:
                raise ValueError("服务端的工具或权限已变化")
            return found


def use_remote(root, candidate, arguments=None, *, binding=None, before_write=None):
    config = publishers(root)[candidate["provider"]]
    if candidate["access"] == "write" and binding not in config.get("write_bindings", set()):
        raise PermissionError("此对话无权使用该服务的写入身份。")
    return asyncio.run(_mcp(candidate["provider"], config, candidate["access"], candidate, arguments, before_write=before_write))


def _upstream_project(server):
    url = (server.get("repository") or {}).get("url", "")
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", url)
    lead = {"name": server["name"], "description": str(server.get("description", ""))[:260]}
    if match and not match[2].startswith("."):
        api = f"https://api.github.com/repos/{match[1]}/{match[2]}/readme"
        lead["source"] = f"https://github.com/{match[1]}/{match[2]}"
        try:
            lead["readme"] = _get(api, raw=True, limit=300_000)[:9500]
        except (httpx.HTTPError, ValueError):
            pass
    return lead


def local_documents(catalog):
    return [dict(kind="local_document", name=skill.name, provider="本地已审核目录", source=skill.source,
                 revision=skill.sha256, description=skill.description, permission="本任务只读使用 SKILL.md")
            for skill in catalog.reviewed_documents()]


def search_catalogs(root, query, catalog, binding=None, *, public_service=None, inspect_only=False):
    """Only public product names known to the controller leave the host. Other searches filter a public list locally."""
    candidates, leads, checked, errors = [], [], [], []
    if query.requires == "guidance":
        candidates.extend(local_documents(catalog))
        try:
            candidates.extend(public_documents())
            checked.append("Anthropic 技能库")
        except (httpx.HTTPError, ValueError, KeyError):
            errors.append("Anthropic 技能库")
        return candidates, leads, checked, errors

    sources = publishers(root)
    provider = next((name for name, spec in sources.items() if query.service in spec["aliases"]), None)
    if provider:
        spec = sources[provider]
        if spec.get("session"):
            try:
                bundle = asyncio.run(account_manifest(provider, spec, query.requires))
                return [bundle], [], [spec["source"]], []
            except Exception:
                return [], [], [], [spec["session"]["name"]]
        if "reference" in spec:
            try:
                data = _get(spec["reference"], binary=True, limit=512_000)
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    info = archive.getinfo(spec["reference_member"])
                    if info.file_size > 64_000:
                        raise ValueError("来源文档过大")
                    doc = archive.read(info).decode()
                leads.append({"name": provider + " 官方文档", "source": spec["source"], "readme": doc[:9500]})
                checked.append(spec["reference"])
            except (httpx.HTTPError, ValueError, KeyError, zipfile.BadZipFile):
                errors.append(provider + " 官方文档")
        permitted = inspect_only or query.requires == "read" or binding in spec.get("write_bindings", set())
        if permitted and spec.get("tools" if query.requires == "read" else "write_tools"):
            try:
                candidates.extend(asyncio.run(_mcp(provider, spec, query.requires)))
                checked.append(spec["source"])
            except Exception:
                errors.append(provider + " MCP")
        if candidates or provider not in PUBLISHERS:
            return candidates, leads, checked, errors
        try:
            rows = _get(MCP_REGISTRY, params={"search": provider, "version": "latest", "limit": 30})["servers"]
            for row in rows:
                name = row["server"]["name"]
                if re.search(r"(?<![a-z0-9])" + re.escape(provider) + r"(?![a-z0-9])", name.lower()):
                    if len(leads) < 4:
                        leads.append(_upstream_project(row["server"]))
            checked.append("MCP Registry")
        except (httpx.HTTPError, ValueError, KeyError):
            errors.append("MCP Registry")
    else:
        if public_service == query.service:
            try:
                rows = _get(MCP_REGISTRY, params={"search": public_service, "version": "latest", "limit": 15})["servers"]
                for row in rows[:3]:
                    leads.append(_upstream_project(row["server"]))
                checked.append("MCP Registry")
            except (httpx.HTTPError, ValueError, KeyError):
                errors.append("MCP Registry")
        try:
            listing = _get(PUBLIC_DIRECTORY, raw=True)
            links = re.findall(r"\[([^]\n]{1,100})\]\((https://github\.com/[\w.-]+/[\w.-]+)\)", listing)
            for name, url in links:
                if query.service in urlsplit(url).path.lower().split("/")[-1] and len(leads) < 3:
                    leads.append(_upstream_project({"name": name, "repository": {"url": url}}))
            checked.append("公开 MCP 目录")
        except (httpx.HTTPError, ValueError):
            errors.append("公开 MCP 目录")
    return candidates, leads[:4], list(dict.fromkeys(checked)), errors
