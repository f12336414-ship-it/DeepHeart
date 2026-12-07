"""Persistent @playwright/mcp stdio session adapter for Muse interactive browser tasks."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import queue as py_queue
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}$")
_SAFE_ENV_KEYS = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")
_LOGIN_PATH_RE = re.compile(r"/(login|signin|sign-in|i/flow/login|passport|auth)(/|$)", re.IGNORECASE)
_LOGIN_WORDS_RE = re.compile(
    r"(sign in to x|log in to x|join x today|create account|sign in|log in|"
    r"continue with (?:google|apple|phone)|email or username|phone, email, or username|"
    r"happening now|扫码登录|请先登录|登录后查看|立即登录|注册或登录|登录或注册)",
    re.IGNORECASE,
)
_SNAPSHOT_LINK_RE = re.compile(r"\[Snapshot\]\(([^)\r\n]+)\)")
_YAML_BLOCK_RE = re.compile(r"###\s+Snapshot[^\n]*\n+```yaml\s*\n(.*?)\n```", re.DOTALL)
_RESULT_BLOCK_RE = re.compile(r"###\s+Result\s*\n(.*?)(?=\n###\s+|\Z)", re.DOTALL)
_CLICK_RETRY_ERR_RE = re.compile(
    r"(intercepts pointer events|timeout|strict mode violation|not visible|outside of the viewport)",
    re.IGNORECASE,
)
_RUN_CODE_UNSAFE_RE = re.compile(
    r"(?:\brequire\s*\(|\bprocess\s*\.|\bglobalThis\s*\.\s*process\b|\bchild_process\b|"
    r"node:(?:fs|os|child_process|net|http|https)\b|\bimport\s*\(|\bnew\s+Function\s*\(|\beval\s*\()"
)
_INTERACTIVE_ARIA_ROLE_RE = re.compile(
    r"^\s*-\s+(?:button|link|textbox|searchbox|checkbox|radio|combobox|listbox|option|menuitem|tab|"
    r"switch|slider|spinbutton|heading|status|alert|dialog|progressbar|table|row|iframe)\b"
)
_EMPTY_WRAPPER_RE = re.compile(r"^\s*-\s+(?:generic|none|group|region|list|listitem|img)\s+(?:\[[^\]]+\]\s*)*:?\s*$")


def _prune_aria_snapshot(snapshot_yaml: str, *, max_chars: int = 5000) -> str:
    """Keep interactive controls, headings, status, and named text while dropping bare wrapper bloat."""
    text = str(snapshot_yaml or "").strip()
    if len(text) <= 1800:
        return text[:max_chars]
    lines = text.splitlines()
    if len(lines) <= 60:
        return text[:max_chars]
    kept: list[str] = []
    for line in lines:
        if _EMPTY_WRAPPER_RE.match(line):
            continue
        if _INTERACTIVE_ARIA_ROLE_RE.match(line) or '"' in line or "[ref=" in line or ": " in line:
            kept.append(line)
    pruned = "\n".join(kept).strip() or text
    return pruned[:max_chars]


def _normalize_eval_function(raw_fn: str) -> str:
    stripped = str(raw_fn or "").strip()
    if not stripped:
        return stripped
    if re.match(r"^(?:async\s+)?(?:\([^)]*\)\s*=>|[a-zA-Z_$][a-zA-Z0-9_$]*\s*=>|function\b)", stripped):
        return stripped
    if ";" in stripped or "\n" in stripped or stripped.startswith(("return ", "const ", "let ", "var ", "if ", "for ")):
        return f"() => {{\n{stripped}\n}}"
    return f"() => ({stripped})"


def _check_run_code_safety(code: str) -> str | None:
    if _RUN_CODE_UNSAFE_RE.search(str(code or "")):
        return "run_code 安全拦截：仅允许执行浏览器 page 交互代码，禁止访问 Node 宿主进程或文件系统。"
    return None


def _normalize_run_code(raw_code: str) -> str:
    stripped = str(raw_code or "").strip()
    if not stripped:
        return stripped
    if re.match(r"^(?:async\s+)?(?:\([^)]*\)\s*=>|page\s*=>|async\s+function\b|function\b)", stripped):
        return stripped
    return f"async (page) => {{\n{stripped}\n}}"
_URL_LINE_RE = re.compile(r"^- Page URL:\s*(.+)$", re.MULTILINE)
_TITLE_LINE_RE = re.compile(r"^- Page Title:\s*(.+)$", re.MULTILINE)
_REF_ELEMENT_RE = re.compile(r"^\s*-\s+([a-zA-Z0-9_-]+)(?:\s+\"([^\"]*)\")?[^\n]*\[ref=([a-zA-Z0-9_-]+)\]", re.MULTILINE)
_OPEN_TABS_RE = re.compile(r"###\s+Open tabs\s*\n(.*?)(?=\n###\s+|\Z)", re.DOTALL)


def _clean_mcp_env(state_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env.setdefault("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD", "1")
    env["DEEPHEART_BROWSER_PROFILES_DIR"] = str(Path(state_dir).resolve() / "muse-browser-profiles")
    return env


def resolve_playwright_mcp_cli() -> Path | None:
    """Return the path to installed @playwright/mcp/cli.js if available locally."""
    env_cli = os.getenv("DEEPHEART_PLAYWRIGHT_MCP_CLI", "").strip()
    candidates: list[Path] = []
    if env_cli:
        candidates.append(Path(env_cli))
    pw_dir_raw = os.getenv("DEEPHEART_PLAYWRIGHT_DIR", "").strip()
    if pw_dir_raw:
        pw_dir = Path(pw_dir_raw)
        candidates.append(pw_dir.parent / "playwright-mcp" / "node_modules" / "@playwright" / "mcp" / "cli.js")
        candidates.append(pw_dir / "node_modules" / "@playwright" / "mcp" / "cli.js")
    candidates.append(Path("/home/fdl/.local/share/deepheart/browser-runtime/playwright-mcp/node_modules/@playwright/mcp/cli.js"))
    for cand in candidates:
        try:
            if cand.is_file():
                return cand.resolve()
        except OSError:
            continue
    which_bin = shutil.which("playwright-mcp")
    if which_bin:
        return Path(which_bin).resolve()
    return None


def _safe_read_snapshot_file(ref_path: str, output_dir: Path | None) -> str:
    if output_dir is None:
        return ""
    raw = ref_path.strip()
    if not raw:
        return ""
    try:
        out_resolved = output_dir.resolve()
        # @playwright/mcp may render relative paths against cwd or output_dir.
        name = Path(raw).name
        candidates = [out_resolved / name, (Path.cwd() / raw).resolve(), Path(raw).resolve()]
        for cand in candidates:
            if cand.is_file() and not cand.is_symlink() and cand.resolve().is_relative_to(out_resolved):
                return cand.read_text(encoding="utf-8", errors="replace")[:7000]
    except (OSError, ValueError):
        return ""
    return ""


def _detect_login_from_snapshot(final_url: str, snapshot_yaml: str) -> bool:
    path = (urlparse(final_url).path or "").lower() if final_url else ""
    if _LOGIN_PATH_RE.search(path):
        return True
    lower = snapshot_yaml.lower()
    has_password = ("password" in lower and ("textbox" in lower or "input" in lower)) or "type=\"password\"" in lower
    if len(snapshot_yaml) < 2500 and (has_password or _LOGIN_WORDS_RE.search(snapshot_yaml)):
        return True
    return False


def _parse_mcp_tool_output(
    raw_text: str,
    *,
    output_dir: Path | None = None,
    is_error: bool = False,
) -> dict[str, Any]:
    """Normalize @playwright/mcp Markdown tool output into Muse browser_act observation fields."""
    text = str(raw_text or "").strip()
    url_match = _URL_LINE_RE.search(text)
    title_match = _TITLE_LINE_RE.search(text)
    final_url = url_match.group(1).strip() if url_match else ""
    title = title_match.group(1).strip() if title_match else ""

    snapshot_yaml = ""
    yaml_m = _YAML_BLOCK_RE.search(text)
    if yaml_m:
        snapshot_yaml = yaml_m.group(1).strip()
    else:
        link_m = _SNAPSHOT_LINK_RE.search(text)
        if link_m:
            snapshot_yaml = _safe_read_snapshot_file(link_m.group(1), output_dir)

    result_block = ""
    res_m = _RESULT_BLOCK_RE.search(text)
    if res_m:
        result_block = res_m.group(1).strip()

    tabs: list[dict[str, Any]] = []
    tabs_m = _OPEN_TABS_RE.search(text)
    if tabs_m:
        for line in tabs_m.group(1).splitlines():
            m = re.match(r"^\s*-\s+(\d+):\s*(\(current\)\s*)?\[([^\]]*)\]\(([^)]*)\)", line)
            if m:
                tabs.append({
                    "index": int(m.group(1)),
                    "active": bool(m.group(2)),
                    "title": m.group(3)[:100],
                    "url": m.group(4),
                })

    elements_preview: list[dict[str, Any]] = []
    for m in _REF_ELEMENT_RE.finditer(snapshot_yaml):
        if len(elements_preview) >= 40:
            break
        role, label, ref = m.group(1), m.group(2) or "", m.group(3)
        if role in {"generic", "none", "text", "paragraph"} and not label:
            continue
        item: dict[str, Any] = {"ref": ref, "role": role}
        if label:
            item["text"] = label[:100]
        elements_preview.append(item)

    capped_snapshot = _prune_aria_snapshot(snapshot_yaml, max_chars=5000)
    login_suspected = _detect_login_from_snapshot(final_url, capped_snapshot)

    parsed: dict[str, Any] = {
        "ok": not is_error,
        "status": "error" if is_error else ("login_required" if login_suspected else "completed"),
        "backend": "playwright_mcp",
        "final_url": final_url,
        "title": title,
        "snapshot": capped_snapshot,
        "text": (result_block or capped_snapshot or text)[:3500],
        "elements": elements_preview,
        "login_suspected": login_suspected,
    }
    if result_block:
        parsed["eval_result"] = result_block[:2500]
    if tabs:
        parsed["tabs"] = tabs[:8]
    if is_error:
        parsed["error"] = (result_block or text)[:600]
    return parsed


class PlaywrightMcpBrowserSession:
    """Keep a persistent @playwright/mcp stdio server alive across interactive browser_act steps."""

    backend = "playwright_mcp"

    def __init__(
        self,
        state_dir: Path,
        session_name: str,
        *,
        expected_auth_cookies: dict[str, Any] | None = None,
    ) -> None:
        self.state_dir = Path(state_dir).resolve()
        clean = re.sub(r"[^a-z0-9_-]+", "-", str(session_name or "").strip().lower()).strip("-_")[:48]
        self.session_name = clean if clean and _SAFE_NAME_RE.fullmatch(clean) else "default"
        self.expected_auth_cookies = expected_auth_cookies
        self.last_url: str = ""
        self.last_title: str = ""
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session: ClientSession | None = None
        self._stop_event: asyncio.Event | None = None
        self._worker_done: asyncio.Future[Any] | None = None
        self._tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._output_dir: Path | None = None
        self._closed = False

    def _build_stdio_params(self) -> StdioServerParameters:
        node = shutil.which("node")
        if not node:
            raise OSError("本机未找到 Node.js，无法启动 Playwright MCP。")
        cli_path = resolve_playwright_mcp_cli()
        if cli_path is None:
            raise OSError("未找到 @playwright/mcp CLI。")
        chromium_raw = os.getenv("DEEPHEART_CHROMIUM_BIN") or os.getenv("DEEPHEART_ATTENDED_BROWSER") or shutil.which("chromium") or ""
        chromium_bin = Path(chromium_raw)
        if not chromium_raw or not chromium_bin.is_file():
            raise OSError(f"Chromium 可执行文件不可用: {chromium_raw or '(未配置)'}")

        profiles_root = self.state_dir / "muse-browser-profiles"
        profiles_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        profile_dir = profiles_root / self.session_name
        profile_dir.mkdir(mode=0o700, exist_ok=True)

        self._tmp_dir = tempfile.TemporaryDirectory(prefix="muse-pw-mcp-")
        self._output_dir = Path(self._tmp_dir.name)
        args = [
            str(cli_path),
            "--headless",
            "--no-sandbox",
            "--executable-path",
            str(chromium_bin),
            "--user-data-dir",
            str(profile_dir),
            "--output-dir",
            str(self._output_dir),
            "--viewport-size",
            "1280x860",
            "--timeout-action",
            "3000",
            "--timeout-settle",
            "250",
            "--timeout-navigation",
            "30000",
            "--image-responses",
            "omit",
        ]
        env = _clean_mcp_env(self.state_dir)
        proxy = env.get("HTTPS_PROXY") or env.get("https_proxy") or env.get("HTTP_PROXY") or env.get("http_proxy") or ""
        if proxy:
            args.extend(["--proxy-server", proxy])
            bypass = env.get("NO_PROXY") or env.get("no_proxy") or ""
            if bypass:
                args.extend(["--proxy-bypass", bypass])
        return StdioServerParameters(command=node, args=args, env=env)

    def start(self, *, timeout: float = 30.0, cancel: Any = None) -> None:
        if self._session is not None and self._loop is not None and not self._closed:
            return
        params = self._build_stdio_params()
        ready_queue: py_queue.Queue[tuple[bool, str | None]] = py_queue.Queue()
        self._closed = False

        async def _session_lifecycle() -> None:
            self._stop_event = asyncio.Event()
            try:
                async with stdio_client(params) as (rx, tx):
                    async with ClientSession(rx, tx) as session:
                        await session.initialize()
                        self._session = session
                        ready_queue.put((True, None))
                        await self._stop_event.wait()
            except Exception as exc:  # noqa: BLE001
                ready_queue.put((False, f"{type(exc).__name__}: {exc}"))
            finally:
                self._session = None

        def _thread_main() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(_session_lifecycle())
            finally:
                loop.close()
                self._loop = None

        self._thread = threading.Thread(target=_thread_main, name=f"deepheart-pw-mcp-{self.session_name}", daemon=True)
        self._thread.start()

        deadline = time.monotonic() + max(1.0, float(timeout))
        while True:
            if cancel is not None and cancel.is_set():
                self.close()
                raise TimeoutError("Playwright MCP 会话启动已取消。")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise TimeoutError(f"Playwright MCP 会话启动超时（{int(timeout)}s）。")
            try:
                ok, err = ready_queue.get(timeout=min(0.25, remaining))
                if not ok:
                    self.close()
                    raise RuntimeError(err or "Playwright MCP 会话启动失败。")
                return
            except py_queue.Empty:
                continue

    def _call_mcp(self, tool_name: str, arguments: dict[str, Any], *, timeout: float, cancel: Any) -> dict[str, Any]:
        loop = self._loop
        session = self._session
        if loop is None or session is None or self._closed:
            return {"ok": False, "status": "error", "error": "Playwright MCP 会话未启动或已关闭。"}

        fut = asyncio.run_coroutine_threadsafe(session.call_tool(tool_name, arguments), loop)
        deadline = time.monotonic() + max(1.0, float(timeout))
        while not fut.done():
            if cancel is not None and cancel.is_set():
                fut.cancel()
                self.close()
                return {"ok": False, "status": "error", "error": "浏览器操作已取消。"}
            if time.monotonic() >= deadline:
                fut.cancel()
                self.close()
                return {"ok": False, "status": "error", "error": f"Playwright MCP 工具 `{tool_name}` 执行超时（{int(timeout)}s）。"}
            time.sleep(0.05)
        try:
            res = fut.result()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        raw_text = "\n".join(getattr(b, "text", str(b)) for b in (res.content or ())).strip()
        return _parse_mcp_tool_output(raw_text, output_dir=self._output_dir, is_error=bool(getattr(res, "isError", False)))

    def command(self, payload: dict[str, Any], *, timeout: float = 35.0, cancel: Any = None) -> dict[str, Any]:
        with self._lock:
            op = str(payload.get("op") or "snapshot").strip().lower()
            if op == "close":
                self._call_mcp("browser_close", {}, timeout=5.0, cancel=cancel)
                self.close()
                return {"ok": True, "status": "closed", "op": "close", "backend": self.backend}

            target_ref = str(payload.get("element_ref") or payload.get("selector") or "").strip()
            if not target_ref and payload.get("element_index") is not None:
                target_ref = f"e{payload['element_index']}"

            note = ""
            if op == "goto":
                url = str(payload.get("url") or "").strip()
                if not url:
                    return {"ok": False, "status": "error", "op": op, "error": "goto 缺少 url 参数。"}
                res = self._call_mcp("browser_navigate", {"url": url}, timeout=timeout, cancel=cancel)
                note = f"已打开 {url}"
            elif op == "click":
                if not target_ref:
                    return {"ok": False, "status": "error", "op": op, "error": "click 需要提供 element_ref（如 e14）或 selector。"}
                res = self._call_mcp("browser_click", {"target": target_ref}, timeout=timeout, cancel=cancel)
                note = f"已点击 {target_ref}"
                if not res.get("ok") and _CLICK_RETRY_ERR_RE.search(str(res.get("error") or "")):
                    if re.fullmatch(r"(?:f\d+)?e\d+", target_ref):
                        fb = self._call_mcp(
                            "browser_evaluate",
                            {"target": target_ref, "function": "(el) => { el.scrollIntoView({block:'center'}); el.click(); return true; }"},
                            timeout=10.0,
                            cancel=cancel,
                        )
                    else:
                        fb = self._call_mcp(
                            "browser_evaluate",
                            {"function": f"() => {{ const el = document.querySelector({json.dumps(target_ref)}); if (!el) throw new Error('selector not found'); el.scrollIntoView({{block:'center'}}); el.click(); return true; }}"},
                            timeout=10.0,
                            cancel=cancel,
                        )
                    if fb.get("ok"):
                        snap = self._call_mcp("browser_snapshot", {}, timeout=timeout, cancel=cancel)
                        res = snap if snap.get("ok") else fb
                        note = f"已强制点击 {target_ref}（自动绕过遮挡）"
            elif op == "fill":
                if not target_ref:
                    return {"ok": False, "status": "error", "op": op, "error": "fill 需要提供 element_ref（如 e14）或 selector。"}
                val = str(payload.get("value") or "")
                res = self._call_mcp(
                    "browser_type",
                    {"target": target_ref, "text": val, "submit": bool(payload.get("press_enter"))},
                    timeout=timeout,
                    cancel=cancel,
                )
                note = f"已在 {target_ref} 填入内容"
            elif op == "select":
                if not target_ref:
                    return {"ok": False, "status": "error", "op": op, "error": "select 需要提供 element_ref（如 e14）或 selector。"}
                val = str(payload.get("value") or "")
                res = self._call_mcp("browser_select_option", {"target": target_ref, "values": [val]}, timeout=timeout, cancel=cancel)
                note = f"已在 {target_ref} 选择 {val}"
            elif op == "press":
                key = str(payload.get("value") or "Enter").strip() or "Enter"
                res = self._call_mcp("browser_press_key", {"key": key}, timeout=timeout, cancel=cancel)
                note = f"已按键 {key}"
            elif op == "scroll":
                direction = -1 if str(payload.get("direction") or "down").lower() == "up" else 1
                steps_n = max(1, min(3, int(payload.get("scroll_steps") or 1)))
                self._call_mcp(
                    "browser_evaluate",
                    {"function": f"() => {{ window.scrollBy(0, {direction} * Math.floor(window.innerHeight * 0.8 * {steps_n})); return window.scrollY; }}"},
                    timeout=10.0,
                    cancel=cancel,
                )
                res = self._call_mcp("browser_snapshot", {}, timeout=timeout, cancel=cancel)
                note = f"已向{'上' if direction < 0 else '下'}滚动 {steps_n} 屏"
            elif op == "wait":
                val = str(payload.get("value") or "").strip()
                if val and not val.replace(".", "", 1).isdigit():
                    self._call_mcp("browser_wait_for", {"text": val, "time": 10}, timeout=timeout, cancel=cancel)
                    note = f"已等待文本 {val[:40]}"
                else:
                    wait_secs = 2.0
                    if val:
                        with contextlib.suppress(ValueError):
                            wait_secs = max(0.3, min(15.0, float(val)))
                    self._call_mcp("browser_wait_for", {"time": wait_secs}, timeout=timeout, cancel=cancel)
                    note = f"已等待 {wait_secs}s"
                res = self._call_mcp("browser_snapshot", {}, timeout=timeout, cancel=cancel)
            elif op == "back":
                res = self._call_mcp("browser_navigate_back", {}, timeout=timeout, cancel=cancel)
                note = "已返回上一页"
            elif op == "switch_tab":
                idx = int(payload.get("tab_index") or 0)
                res = self._call_mcp("browser_tabs", {"action": "select", "index": idx}, timeout=timeout, cancel=cancel)
                note = f"已切换到标签页 #{idx}"
            elif op == "eval":
                fn = _normalize_eval_function(str(payload.get("value") or ""))
                if not fn:
                    return {"ok": False, "status": "error", "op": op, "error": "eval 需要提供 input_value（JS 表达式或 () => ...）。"}
                args: dict[str, Any] = {"function": fn}
                if target_ref:
                    args["target"] = target_ref
                res = self._call_mcp("browser_evaluate", args, timeout=timeout, cancel=cancel)
                note = "已执行页面只读查询"
            elif op == "run_code":
                raw_code = str(payload.get("value") or "").strip()
                if not raw_code:
                    return {"ok": False, "status": "error", "op": op, "error": "run_code 需要提供 input_value（async (page) => { ... }）。"}
                unsafe_err = _check_run_code_safety(raw_code)
                if unsafe_err:
                    return {"ok": False, "status": "error", "op": op, "error": unsafe_err, "blocked": True}
                res = self._call_mcp("browser_run_code_unsafe", {"code": _normalize_run_code(raw_code)}, timeout=timeout, cancel=cancel)
                if res.get("ok") and not res.get("snapshot"):
                    snap = self._call_mcp("browser_snapshot", {}, timeout=timeout, cancel=cancel)
                    if snap.get("ok"):
                        eval_out = res.get("eval_result")
                        res = snap
                        if eval_out:
                            res["eval_result"] = eval_out
                note = "已执行热会话 Code Mode 脚本"
            elif op == "snapshot":
                res = self._call_mcp("browser_snapshot", {}, timeout=timeout, cancel=cancel)
                note = "已刷新页面快照"
            else:
                return {"ok": False, "status": "error", "op": op, "error": f"不支持的 browser_op: {op}"}

            res["op"] = op
            if note:
                res["action_note"] = note
            if res.get("final_url"):
                self.last_url = str(res["final_url"])
            if res.get("title"):
                self.last_title = str(res["title"])
            return res

    def close(self) -> None:
        self._closed = True
        loop = self._loop
        stop_ev = self._stop_event
        if loop is not None and stop_ev is not None and not loop.is_closed():
            with contextlib.suppress(Exception):
                loop.call_soon_threadsafe(stop_ev.set)
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        tmp_dir = self._tmp_dir
        self._tmp_dir = None
        self._output_dir = None
        if tmp_dir is not None:
            with contextlib.suppress(Exception):
                tmp_dir.cleanup()
