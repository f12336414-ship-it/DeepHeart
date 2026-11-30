"""Use the user's existing authenticated Liepin tab and its native attachment import action."""

import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile


def _windows_script(program, script):
    def convert(flag, value):
        return subprocess.run(["wslpath", flag, str(value)], capture_output=True, text=True, check=True, timeout=5).stdout.strip()

    location = convert("-w", script)
    if not location.startswith("\\\\"):
        return location
    # Serve the installed package from the desktop user's local application directory. Windows
    # treats the WSL distribution's UNC share as a remote script location.
    result = subprocess.run([program, "-NoProfile", "-NonInteractive", "-Command",
                             "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
                             "[Environment]::GetFolderPath('LocalApplicationData')"], capture_output=True, check=True, timeout=10)
    local = result.stdout.decode("utf-8-sig").strip()
    if not re.match(r"^[A-Za-z]:\\", local):
        raise ValueError("未找到当前 Windows 用户的应用目录。")
    assets = {name: script.with_name(name).read_bytes() for name in ("liepin_record.ps1", "liepin_preview.ps1", "liepin_project_view.ps1")}
    revision = hashlib.sha256(b"\0".join(assets.values())).hexdigest()
    folder = Path(convert("-u", local)) / "DeepHeart" / "operator-tools" / "liepin" / revision
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in assets.items():
        target = folder / name
        if not target.exists():
            with NamedTemporaryFile(dir=folder, delete=False) as temp:
                temp.write(data)
            os.replace(temp.name, target)
        if target.is_symlink() or target.read_bytes() != data:
            raise ValueError("桌面操作组件与已安装版本不同。")
    return convert("-w", folder / script.name)


def desktop(action, *, fingerprint=None, baseline=None, dialog=None):
    from deepheart.capabilities.mcp_accounts import check_live_access
    check_live_access()
    if action not in {"attachment-controls", "attachment-menu", "attachment-source", "project-audit", "project-refresh", "sync", "confirm", "result"}:
        raise ValueError("未知附件操作。")
    script = Path(__file__).with_name("liepin_record.ps1").resolve()
    if os.name == "nt":
        program = shutil.which("powershell.exe")
        location = str(script)
    elif "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower():
        program = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        location = _windows_script(program, script)
    else:
        raise ValueError("该操作需要已配对的 Windows 猎聘简历窗口。")
    if not program:
        raise ValueError("Windows 桌面服务不可用。")
    args = [program, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", "-File", location, "-Action", action]
    for option, value in (("-Expected", fingerprint), ("-Baseline", baseline), ("-Dialog", dialog)):
        if value is not None:
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError("待核验的附件指纹无效。")
            args.extend([option, value])
    response = subprocess.run(args, capture_output=True, timeout=120 if action == "attachment-source" else 45)
    if response.returncode:
        raise ValueError("未能核对猎聘简历窗口、附件或当前确认框。")
    result = json.loads(response.stdout.decode("utf-8-sig"))
    if result.get("site") != "c.liepin.com" or result.get("operation") != action:
        raise ValueError("猎聘桌面响应无效。")
    return result
