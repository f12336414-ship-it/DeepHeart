"""Discover installed service adapters and verify a grant against the service itself."""

from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import entry_points, version
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError, LoginError

from deepheart.capabilities.mailbox import MailboxQuery, read_inbox


class ConnectionUnavailable(ValueError):
    """A safe, user-facing discovery or authorization failure."""


@dataclass(frozen=True)
class ConnectionPlan:
    provider: str
    endpoint: str
    scope: str
    authorization_url: str = ""
    account_label: str = ""
    secret_label: str = "应用授权码"
    username_format: str = ""


@dataclass(frozen=True)
class VerifiedAccount:
    identity: str
    proof: str


class Connector(Protocol):
    """Adapters may publish operations as a mapping of method names to validated argument models.

    An operation receives (plan, account, secret, arguments) and returns an authenticated
    identity plus a result containing service evidence and a user-facing summary.
    """
    name: str

    def match(self, request: str) -> str | None: ...
    def discover(self, provider: str) -> ConnectionPlan: ...
    def verify(self, plan: ConnectionPlan, account: str, secret: str) -> VerifiedAccount: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _get(url: str, headers: dict[str, str] | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "DeepHeart/1", **(headers or {})})
    with urllib.request.build_opener(_NoRedirect()).open(request, timeout=10) as response:
        body = response.read(128 * 1024 + 1)
        if response.status != 200 or len(body) > 128 * 1024:
            raise ConnectionUnavailable("服务返回了无法验证的响应。")
        return body


_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.I)
_ADDRESS = re.compile(r"([a-z0-9.!#$%&'*+/=?^_\x60{|}~-]+)@(" + _DOMAIN.pattern + ")", re.I | re.ASCII)


def requested_email(request: str) -> str | None:
    match = _ADDRESS.search(request)
    return match[1] + "@" + match[2].lower() if match else None


_MAIL_ALIASES = {
    "qq": ("qq.com", "https://wx.mail.qq.com/account"),
    "foxmail": ("foxmail.com", "https://wx.mail.qq.com/account"),
    "163": ("163.com", "https://mail.163.com/"),
    "126": ("126.com", "https://mail.126.com/"),
    "gmail": ("gmail.com", "https://myaccount.google.com/"),
}

# NetEase requires RFC 2971 client identification before EXAMINE.
_NETEASE_IMAP_HOSTS = {"imap.163.com", "imap.126.com", "imap.yeah.net"}


class ImapConnector:
    name = "imap"
    identification_label = "邮箱地址"
    operations = {"read_inbox": MailboxQuery}
    requested_account = staticmethod(requested_email)

    def search_scope(self, mailbox, request):
        if not mailbox:
            return None, None
        if _ADDRESS.fullmatch(mailbox) and any(
                m.group().casefold() == mailbox.casefold() for m in _ADDRESS.finditer(request)):
            address = requested_email(mailbox)
            return self.identify(address), address
        domain = mailbox.lower()
        if _DOMAIN.fullmatch(domain) and (domain in request.lower() or any(
                provider == domain and re.search(r"(?<![a-z0-9])" + alias + r"(?![a-z0-9])", request.lower())
                for alias, (provider, _) in _MAIL_ALIASES.items())):
            return domain, None
        raise ConnectionUnavailable("请明确要搜索的邮箱账号或服务。")

    def identify(self, account: str) -> str:
        local, separator, domain = account.strip().rpartition("@")
        if not separator or not local or "@" in local or not _DOMAIN.fullmatch(domain):
            raise ConnectionUnavailable("请填写完整邮箱地址。")
        return domain.lower()

    def match(self, request: str) -> str | None:
        text = request.lower()
        if not re.search(r"邮箱|邮件|收件箱|mail\b|mailbox|\binbox\b|\bimap\b|@", text):
            return None
        address = requested_email(request)
        if address:
            return address.rpartition("@")[2]
        domain = _DOMAIN.search(text)
        if domain:
            return domain.group().lower()
        for alias, (provider, _) in _MAIL_ALIASES.items():
            if re.search(r"(?<![a-z0-9])" + alias + r"(?![a-z0-9])", text):
                return provider
        return ""

    def discover(self, provider: str) -> ConnectionPlan:
        if not provider:
            raise ConnectionUnavailable("需要邮箱域名才能发现服务，例如将邮箱地址放入接入请求。")
        if not _DOMAIN.fullmatch(provider):
            raise ConnectionUnavailable("无法识别邮箱域名。")
        try:
            xml = ET.fromstring(_get("https://autoconfig.thunderbird.net/v1.1/" + provider))
        except (OSError, ET.ParseError) as exc:
            raise ConnectionUnavailable("邮件配置目录暂时无法提供该域名的设置，可重试发现。") from exc
        for entry in xml.findall("emailProvider"):
            if provider not in [str(d.text).lower() for d in entry.findall("domain")]:
                continue
            for server in entry.findall("incomingServer[@type='imap']"):
                host = (server.findtext("hostname") or "").lower()
                user = server.findtext("username")
                auth = {node.text for node in server.findall("authentication")}
                if (server.findtext("socketType") == "SSL" and server.findtext("port") == "993"
                        and _DOMAIN.fullmatch(host) and user in {"%EMAILADDRESS%", "%EMAILLOCALPART%"}
                        and auth & {"password-cleartext", "plain"}):
                    url = next((url for domain, url in _MAIL_ALIASES.values() if domain == provider), "")
                    return ConnectionPlan(provider, host, "只读访问收件箱和邮件", url, "邮箱地址", username_format=user)
        raise ConnectionUnavailable("已查询配置目录，当前适配器没有找到可用的 TLS IMAP 应用授权方式。")

    @contextmanager
    def _inbox(self, plan: ConnectionPlan, account: str, secret: str):
        address = account.strip()
        local, sep, domain = address.rpartition("@")
        if not sep or not local or "@" in local or domain.lower() != plan.provider or not address.isascii():
            raise ConnectionUnavailable("请填写属于本次授权服务的完整邮箱地址。")
        if any(ord(c) < 33 or ord(c) == 127 for c in address) or not secret.isascii():
            raise ConnectionUnavailable("邮箱地址或应用授权码格式无效。")
        username = local if plan.username_format == "%EMAILLOCALPART%" else address
        failure = "无法与邮箱服务器建立 IMAP 连接，请稍后重试。"
        try:
            with IMAPClient(plan.endpoint, port=993, ssl=True, ssl_context=ssl.create_default_context(), timeout=12) as client:
                failure = "邮箱登录未完成，请检查 IMAP 服务和应用授权码。"
                client.login(username, secret)
                if plan.endpoint in _NETEASE_IMAP_HOSTS:
                    failure = "已登录，但未能向网易确认客户端身份。"
                    if client.has_capability("ID"):
                        client.id_({"name": "DeepHeart", "version": version("deepheart")})
                failure = "邮箱已登录，但服务器拒绝只读打开收件箱（INBOX）。"
                folder = client.select_folder("INBOX", readonly=True)
                if not folder.get(b"UIDVALIDITY") or b"READ-WRITE" in folder:
                    raise ConnectionUnavailable("服务器已认证，但未允许只读打开 INBOX。")
                verified = VerifiedAccount(local + "@" + domain.lower(), "IMAP 登录成功，EXAMINE INBOX 返回 OK")
                failure = "已打开收件箱，但读取邮件时 IMAP 连接失败，请重试。"
                yield verified, client, folder
        except IMAPClientError as exc:
            if "unsafe login" in str(exc).lower():
                raise ConnectionUnavailable("邮箱安全策略阻止了此次访问（Unsafe Login），请在邮箱网页版查看安全提醒。") from None
            if isinstance(exc, LoginError):
                raise ConnectionUnavailable("邮箱服务未接受本次授权，请确认 IMAP 已开启且使用的是应用授权码。") from None
            raise ConnectionUnavailable(failure) from None
        except ssl.SSLCertVerificationError:
            raise ConnectionUnavailable("邮箱服务器的 TLS 证书验证失败，请检查系统时间和证书配置。") from None
        except TimeoutError:
            raise ConnectionUnavailable("等待邮箱服务器响应超时，请稍后重试。") from None
        except (OSError, EOFError):
            raise ConnectionUnavailable("与邮箱服务器的网络连接失败或中断，请稍后重试。") from None

    def verify(self, plan: ConnectionPlan, account: str, secret: str) -> VerifiedAccount:
        with self._inbox(plan, account, secret) as (verified, _, _):
            return verified

    def read_inbox(self, plan: ConnectionPlan, account: str, secret: str, query: MailboxQuery):
        with self._inbox(plan, account, secret) as (verified, client, folder):
            result = read_inbox(client, folder, query)
            proof = "IMAPClient UID SEARCH" + (" / JMESPath" if query.where else "")
            if result["messages"]:
                proof += " / BODY.PEEK"
            return verified, {**result, "proof": proof}


class IssueQuery(BaseModel):
    """Find actual GitHub issues, excluding pull requests. Supply an owner/repo explicitly named by the user, or assigned_to_me for the authenticated user's issues."""
    model_config = ConfigDict(strict=True, extra="forbid")
    repository: str = Field(default="", pattern=r"^(?:[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)?$", max_length=160)
    assigned_to_me: bool = False
    state: Literal["open", "closed", "all"] = "open"
    sort: Literal["created", "updated", "comments"] = "created"
    order: Literal["asc", "desc"] = "desc"
    count: int = Field(default=3, ge=1, le=10)

    @field_validator("repository")
    @classmethod
    def repository_in_request(cls, repo: str, info: ValidationInfo) -> str:
        # Never apply a private grant to a repository invented by the planner.
        if repo and info.context:
            pattern = r"(?<![A-Za-z0-9_.-])" + re.escape(repo) + r"(?![A-Za-z0-9_.-])"
            if not re.search(pattern, info.context["request"], re.I):
                raise ValueError("请在请求中指定 GitHub 仓库的 owner/repo。")
        return repo


class IssueLookupError(ValueError):
    """A safe failure to read GitHub issues."""


def _github_rejection(error: urllib.error.HTTPError) -> str:
    headers = error.headers or {}
    retry = headers.get("Retry-After", "").strip()
    reset = headers.get("X-RateLimit-Reset", "").strip()
    exhausted = headers.get("X-RateLimit-Remaining") == "0"
    seconds = int(retry) if re.fullmatch(r"[0-9]{1,10}", retry) else None
    limited = error.code == 429 or exhausted or seconds is not None
    if seconds is None and exhausted and re.fullmatch(r"[0-9]{1,11}", reset):
        seconds = int(reset) - int(time.time())
    if not limited:
        try:
            body = json.loads(error.read(4096))
        except (OSError, ValueError):
            body = {}
        message = body.get("message") if isinstance(body, dict) else None
        limited = isinstance(message, str) and any(
            phrase in message.lower() for phrase in ("secondary rate limit", "api rate limit exceeded")
        )
    if limited:
        wait = f"请在 {seconds} 秒后重试。" if seconds and seconds > 0 else "请稍后重试。"
        return f"GitHub 已对 issue 查询限流（HTTP {error.code}）。{wait}"
    return f"GitHub 拒绝了这次 issue 查询（HTTP {error.code}）。"


class GitHubConnector:
    name = "github"
    default_provider = "github.com"
    operations = {"list_issues": IssueQuery}
    public_operation = "list_issues"

    def match(self, request: str) -> str | None:
        return "github.com" if re.search(r"(?<![a-z0-9])github(?![a-z0-9])", request, re.I) else None

    def discover(self, provider: str) -> ConnectionPlan:
        if provider != "github.com":
            raise ConnectionUnavailable("未知 GitHub 服务。")
        return ConnectionPlan(provider, "api.github.com", "只读查询账号和有权访问的 issue",
                              "https://github.com/settings/personal-access-tokens/new", secret_label="只读访问令牌")

    def verify(self, plan: ConnectionPlan, account: str, secret: str) -> VerifiedAccount:
        try:
            user = json.loads(_get("https://api.github.com/user", {"Authorization": "Bearer " + secret}))
        except (OSError, ValueError):
            raise ConnectionUnavailable("GitHub 身份验证未通过，请检查授权后重试。") from None
        if not isinstance(user, dict) or type(user.get("id")) is not int or not user.get("login"):
            raise ConnectionUnavailable("GitHub 没有返回当前授权账号的身份。")
        return VerifiedAccount(str(user["id"]), "GitHub /user 返回已认证用户 ID")


    def list_issues(self, plan: ConnectionPlan, account: str, secret: str, query: IssueQuery):
        if not query.repository and not query.assigned_to_me:
            raise IssueLookupError("请指定要查询的 GitHub 仓库，或查询指派给自己的 issue。")
        if query.assigned_to_me and not secret:
            raise ConnectionUnavailable("查询指派给你的 issue 需要先授权 GitHub。")
        verified = self.verify(plan, account, secret) if secret else VerifiedAccount("", "GitHub 公开仓库查询")
        filters = ["is:issue"]
        if query.repository:
            filters.append("repo:" + query.repository)
        if query.assigned_to_me:
            filters.append("assignee:@me")
        if query.state != "all":
            filters.append("is:" + query.state)
        params = urllib.parse.urlencode({"q": " ".join(filters), "sort": query.sort, "order": query.order, "per_page": query.count})
        headers = {"Accept": "application/vnd.github+json"}
        if secret:
            headers["Authorization"] = "Bearer " + secret
        try:
            data = json.loads(_get("https://api.github.com/search/issues?" + params, headers))
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                with exc:
                    raise IssueLookupError(_github_rejection(exc)) from None
            if exc.code in (401, 404, 422) and not secret:
                raise ConnectionUnavailable("GitHub 未允许公开查询该目标，请检查仓库名称或授权访问。") from None
            raise IssueLookupError(f"GitHub 查询失败（HTTP {exc.code}）。") from None
        except (OSError, ValueError):
            raise IssueLookupError("未收到可验证的 GitHub 搜索结果。") from None
        if (not isinstance(data, dict) or data.get("incomplete_results") is not False
                or not isinstance(data.get("items"), list) or type(data.get("total_count")) is not int
                or len(data["items"]) != min(data["total_count"], query.count)):
            raise IssueLookupError("GitHub 没有返回完整的 issue 查询结果。")
        issues = []
        for item in data["items"]:
            if not isinstance(item, dict) or "pull_request" in item or type(item.get("number")) is not int:
                raise IssueLookupError("GitHub 的返回记录不是有效的 issue。")
            number, title, url = item["number"], item.get("title"), item.get("html_url")
            if (not isinstance(title, str) or not title.strip() or not isinstance(url, str)
                    or not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/issues/" + str(number), url)
                    or (query.repository and url.split("/issues/")[0][len("https://github.com/"):].lower() != query.repository.lower())):
                raise IssueLookupError("GitHub 返回的 issue 与查询目标不符。")
            issues.append({"number": number, "title": title, "url": url})
        summary = (query.repository or "指派给我的 issue") + f"：找到 {data['total_count']} 条符合条件的 issue。"
        summary += "".join(f"\n#{issue['number']} {issue['title']}  {issue['url']}" for issue in issues)
        return verified, {"issues": issues, "proof": "GitHub Search Issues HTTP 200", "summary": summary}


def installed_connectors() -> dict[str, Connector]:
    adapters = [ImapConnector(), GitHubConnector()]
    adapters.extend(entry.load()() for entry in entry_points(group="deepheart.connectors"))
    result = {}
    for adapter in adapters:
        if adapter.name in result or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", adapter.name):
            raise ConnectionUnavailable("已安装的连接器名称重复或无效。")
        result[adapter.name] = adapter
    return result
