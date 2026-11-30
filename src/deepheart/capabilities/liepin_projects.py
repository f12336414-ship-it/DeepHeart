"""Liepin's personal MCP project tools and read-after-write checks on the same account."""
import json
import re
import unicodedata

from jsonschema import validate

from .mcp_accounts import _listed_tools, _session, digest, check_live_access


ENDPOINT = "https://open-agent.liepin.com/mcp/user"
_NAMES = {"add-project-exp", "modify-project-exp", "my-resume"}
_FIELDS = {"name", "start", "end", "compName", "position", "descr", "duty", "achievement"}


async def _contract(session):
    tools = {t.name: t.inputSchema for t in await _listed_tools(session) if t.name in _NAMES}
    if set(tools) != _NAMES or not {"name", "start", "end"} <= set(tools["add-project-exp"].get("required", [])):
        raise ValueError("猎聘项目接口已变化。")
    return tools


async def contract(spec):
    if spec["endpoint"] != ENDPOINT:
        raise ValueError("无法核对猎聘官方项目服务。")
    async with _session(spec) as session:
        return digest(await _contract(session))


async def call(spec, secret, revision, name, fields):
    if spec["endpoint"] != ENDPOINT or name not in _NAMES:
        raise ValueError("当前操作超出猎聘项目权限。")
    if set(fields) - (_FIELDS | ({"id"} if name == "modify-project-exp" else set())):
        raise ValueError("项目字段超出已核对的范围。")
    async with _session(spec, secret) as session:
        schemas = await _contract(session)
        if digest(schemas) != revision:
            raise ValueError("项目接口已变化，需要重新核对。")
        validate(fields, schemas[name])
        check_live_access()
        response = await session.call_tool(name, fields)
    if response.isError:
        raise ValueError("猎聘未确认该操作。")
    raw = response.structuredContent
    if raw is None:
        raw = json.loads("\n".join(block.text for block in response.content if block.type == "text"))
    if not isinstance(raw, dict) or type(raw.get("errCode")) is not int or raw["errCode"] != 0:
        raise ValueError("猎聘未返回可核实的成功状态。")
    if name != "my-resume":
        return {"errCode": 0}
    value = raw.get("data", {}).get("result")
    if not isinstance(value, str) or not value.strip() or secret in value:
        raise ValueError("未从猎聘读到可核对的简历。")
    return value


def section(record):
    match = re.search(r"(?m)^#{1,4}\s*项目经[历验]\s*$", record)
    if not match:
        raise ValueError("未能在猎聘记录中定位项目经历。")
    tail = record[match.end():].lstrip()
    return re.split(r"(?m)^#{1,4}\s+[^#\n]", tail, maxsplit=1)[0].strip()


def canon(text):
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    text = re.sub(r"(20\d{2}|19\d{2})[年./-](\d{1,2})(?!\d)月?", lambda m: m[1] + m[2].zfill(2), text)
    return "".join(c for c in text if c.isalnum())


def find_project(projects, name):
    if projects.strip("。 .\n") in {"无", "暂无", "暂未填写", "暂无项目经历"}:
        return None
    if not projects.strip():
        raise ValueError("项目列表内容为空，无法核对。")
    blocks = [b for b in re.split(r"(?m)(?=^\s*\d+[）)]\s*[^\n]*?(?:[Ii][Dd]|编号)\s*[:：])", projects) if b.strip()]
    def named(block):
        titles = re.findall(r"(?m)^\s*[-*]?\s*项目名称\s*[:：]\s*(.+)$", block)
        if len(titles) > 1:
            raise ValueError("无法区分线上各项目记录。")
        return canon(titles[0]) == canon(name) if titles else canon(name) in canon(block)
    matched = [block for block in blocks if named(block)]
    if len(matched) > 1:
        raise ValueError("线上存在多个同名项目，请核对。")
    if matched and len(blocks) == 1 and len(re.findall(r"项目名称\s*[:：]", matched[0])) > 1:
        raise ValueError("无法区分线上各项目记录。")
    return matched[0] if matched else None


def matches(block, fields):
    if not block:
        return False
    text = canon(block)
    return all(canon(value) in text for name, value in fields.items() if name != "id")


def project_id(block):
    ids = re.findall(r"(?im)^\s*(?:\d+[）)]\s*)?(?:project(?:exp)?id|projid|id|项目经历\s*ID|项目\s*ID)\s*[:：]\s*(\d+)\s*$", block)
    return int(ids[0]) if len(ids) == 1 else None
