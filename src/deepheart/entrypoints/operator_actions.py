"""Attended operator tools. No browser session or posting authority is supplied to workers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit

from deepheart.runtime.state import private_state_directory


_SITES = {
    "qq-mail": ("https://mail.qq.com/", ("mail.qq.com",)),
    "csdn": ("https://editor.csdn.net/md/", ("editor.csdn.net", "blog.csdn.net", "mp.csdn.net")),
    "xiaohongshu": ("https://www.xiaohongshu.com/explore", ("www.xiaohongshu.com",)),
    "liepin": ("https://c.liepin.com/resume/edit", ("c.liepin.com", "www.liepin.com", "passport.liepin.com")),
}


def configure(parser: argparse.ArgumentParser) -> None:
    services = parser.add_subparsers(dest="service", required=True)
    pairing = services.add_parser("liepin-attachment", help="pair an existing Liepin attachment with a pending review")
    pairing.add_argument("--task", required=True)
    pairing.add_argument("--pause-version", type=int, required=True)
    pairing.add_argument("--section", choices=("projects", "profile"), default="projects")
    pairing.add_argument("--estimate-months", action="store_true", help="suggest labelled dates for the owner's review")
    pairing.add_argument("--pair-only", action="store_true", help="bind this window while leaving the conversation at review")
    browser = services.add_parser("web", help="use a separate attended browser for an account")
    browser.add_argument("site", choices=_SITES)
    actions = browser.add_subparsers(dest="action", required=True)
    for name in ("open", "attach", "close", "reload", "snapshot", "tab-list"):
        actions.add_parser(name)
    for name in ("attachment-controls", "attachment-menu"):
        actions.add_parser(name, help="work with the attachment on the user's open Liepin resume tab")
    for name, fields in {
        "goto": ("url",), "find": ("text",), "click": ("ref",), "fill": ("ref", "text"),
        "type": ("text",), "press": ("key",), "tab-select": ("index",),
    }.items():
        action = actions.add_parser(name)
        for field in fields:
            action.add_argument(field)
    mail = services.add_parser("mail-self-check", help="send one numbered mail to the same account and read it back")
    mail.add_argument("--bot", required=True)
    mail.add_argument("--provider", choices=["qq.com"], required=True)
    mail.add_argument("--marker", required=True)
    mail.add_argument("--authorize-smtp-once", action="store_true",
                      help="allow this mailbox's saved authorization code for one SMTP delivery to itself")
    x = services.add_parser("x", help="use the official xurl user context")
    actions = x.add_subparsers(dest="action", required=True)
    for name in ("status", "login", "whoami", "timeline"):
        actions.add_parser(name)
    actions.add_parser("post").add_argument("text")
    actions.add_parser("read").add_argument("id")
    reply = actions.add_parser("reply")
    reply.add_argument("id")
    reply.add_argument("text")


def _command(package: str, entry: str) -> list[str]:
    configured = os.getenv("DEEPHEART_OPERATOR_TOOLS")
    if configured:
        modules = Path(configured)
    elif os.name == "nt":
        modules = Path(os.environ["LOCALAPPDATA"]) / "DeepHeart/operator-tools/node_modules"
    else:
        modules = Path.home() / ".local/share/deepheart/operator-tools/node_modules"
    script = modules / package / entry
    node = shutil.which("node")
    if not script.is_file() or not node:
        raise ValueError(f"Install {package} in {modules.parent} and put Node.js on PATH.")
    return [node, str(script)]


def run(args, state_dir: Path) -> int:
    if args.service == "liepin-attachment":
        if args.section == "projects":
            from deepheart.workflows.liepin_projects import stage_projects
            task = stage_projects(state_dir, args.task, args.pause_version, estimate=args.estimate_months, pair_only=args.pair_only)
        else:
            from deepheart.workflows.liepin_import import pair_desktop
            task = pair_desktop(state_dir, args.task, args.pause_version)
        print(json.dumps({"task_id":task.task_id, "status":task.status, "pause_version":task.pause_version}))
        return 0
    if args.service == "mail-self-check":
        from deepheart.workflows.mail_delivery import self_delivery

        result = self_delivery(state_dir, args.bot, args.provider, args.marker, args.authorize_smtp_once)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] == "verified" else 1
    action = args.action
    if args.service == "x":
        command = _command("@xdevplatform/xurl", "cli.js")
        if action in {"status", "login"}:
            command += ["auth", "status" if action == "status" else "oauth2"]
        else:
            command += [action]
            if action == "timeline":
                command += ["-n", "5"]
            if action in {"read", "reply"}:
                if not re.fullmatch(r"[0-9]{1,20}", args.id):
                    raise ValueError("Enter the numeric X post ID.")
                command.append(args.id)
            if action in {"post", "reply"}:
                if not args.text.strip() or args.text.startswith("-"):
                    raise ValueError("Enter post text.")
                command.append(args.text)
        return subprocess.run(command, check=False).returncode

    start, hosts = _SITES[args.site]
    if action in {"attachment-controls", "attachment-menu"}:
        if args.site != "liepin" or os.name != "nt":
            raise ValueError("请在已打开猎聘简历的 Windows 电脑上运行。")
        script = Path(__file__).parents[1] / "capabilities" / "browser" / "liepin_record.ps1"
        return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
                               "-File", str(script), "-Action", action], check=False).returncode
    private_state_directory(state_dir)
    working = state_dir / "operator-browser" / args.site
    working.mkdir(mode=0o700, parents=True, exist_ok=True)
    session = hashlib.sha256(str(working.resolve()).encode()).hexdigest()[:16]
    command = _command("@playwright/cli", "playwright-cli.js") + [f"-s=dh-{session}", action]
    if action == "open":
        command += [start, "--headed", "--browser=chrome"]
    elif action == "attach":
        command.append("--extension=chrome")
    elif action == "goto":
        url = urlsplit(args.url)
        if url.scheme != "https" or url.hostname not in hosts or url.username or url.password or url.port not in (None, 443):
            raise ValueError("Use an HTTPS page on the selected service.")
        command.append(args.url)
    elif action == "tab-select":
        if not re.fullmatch(r"[0-9]+", args.index):
            raise ValueError("Enter a tab index from tab-list.")
        command.append(args.index)
    else:
        if action in {"click", "fill"}:
            if not re.fullmatch(r"(?:f[0-9]+)?e[0-9]+", args.ref):
                raise ValueError("Enter an element reference from the current snapshot.")
            command.append(args.ref)
        if action in {"fill", "type", "find", "press"}:
            value = args.key if action == "press" else args.text
            if value.startswith("-"):
                raise ValueError("A browser argument cannot start with a command option.")
            command.append(value)
    return subprocess.run(command, cwd=working, check=False).returncode
