"""Local/WSL2 auto-discovery for installed ACP agents without executing them."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .protocol import AcpPermissionPolicyName


DetectionMode = Literal["native", "wsl_interop", "npx", "missing"]


@dataclass(frozen=True, slots=True)
class DiscoveredAcpProvider:
    """Discovered external ACP agent capability summary for UI onboarding."""

    provider_id: str
    agent_id: str
    name: str
    description: str
    detected: bool
    detection_mode: DetectionMode
    recommended_command: tuple[str, ...]
    api_key_env: str | None
    auth_hint: str
    recommended_policy: AcpPermissionPolicyName
    install_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "agent_id": self.agent_id,
            "name": self.name,
            "description": self.description,
            "detected": self.detected,
            "detection_mode": self.detection_mode,
            "recommended_command": list(self.recommended_command),
            "api_key_env": self.api_key_env,
            "auth_hint": self.auth_hint,
            "recommended_policy": self.recommended_policy,
            "install_hint": self.install_hint,
        }


@dataclass(frozen=True, slots=True)
class _ProviderSpec:
    provider_id: str
    agent_id: str
    name: str
    description: str
    candidates: tuple[str, ...]
    subcommand: tuple[str, ...]
    fallback_command: tuple[str, ...]
    npx_package: str | None
    npx_args: tuple[str, ...]
    api_key_env: str | None
    auth_hint: str
    recommended_policy: AcpPermissionPolicyName
    install_hint: str


_PROVIDER_SPECS: tuple[_ProviderSpec, ...] = (
    _ProviderSpec(
        provider_id="agy",
        agent_id="agy",
        name="Antigravity / AGY ACP",
        description="Antigravity CLI 官方 ACP 服务（支持多模态与工程协同）",
        candidates=("agy", "agy.exe"),
        subcommand=("acp",),
        fallback_command=("agy", "acp"),
        npx_package=None,
        npx_args=(),
        api_key_env="GEMINI_API_KEY",
        auth_hint="通过官方 Google ACP OAuth 授权登录，无需手填 API Key，授权后自动注册凭证给全部 Bot",
        recommended_policy="allow_all",
        install_hint="安装 Antigravity Desktop / CLI（agy acp）",
    ),
    _ProviderSpec(
        provider_id="gemini",
        agent_id="gemini",
        name="Gemini CLI ACP",
        description="Google Gemini CLI 官方 ACP 服务",
        candidates=("gemini", "gemini.exe", "gemini.cmd"),
        subcommand=("--experimental-acp",),
        fallback_command=("gemini", "--experimental-acp"),
        npx_package="@google/gemini-cli",
        npx_args=("--experimental-acp",),
        api_key_env="GEMINI_API_KEY",
        auth_hint="通过官方 Google ACP OAuth 授权登录，无需手填 API Key，授权后自动注册凭证给全部 Bot",
        recommended_policy="allow_read",
        install_hint="npm i -g @google/gemini-cli",
    ),
    _ProviderSpec(
        provider_id="codex",
        agent_id="codex",
        name="Codex ACP",
        description="OpenAI Codex ACP 适配器（适合编码实现、重构与自测）",
        candidates=("codex-acp", "codex-acp.exe", "codex-acp.cmd"),
        subcommand=(),
        fallback_command=("codex-acp",),
        npx_package="@zed-industries/codex-acp",
        npx_args=(),
        api_key_env="OPENAI_API_KEY",
        auth_hint="复用本机 Codex 登录态或官方 ACP 授权，授权后自动注册凭证给全部 Bot",
        recommended_policy="allow_all",
        install_hint="npm i -g @zed-industries/codex-acp",
    ),
    _ProviderSpec(
        provider_id="claude",
        agent_id="claude",
        name="Claude Code ACP",
        description="Anthropic Claude Code ACP 适配器",
        candidates=("claude-agent-acp", "claude-agent-acp.exe", "claude-code-acp", "claude-code-acp.exe"),
        subcommand=(),
        fallback_command=("claude-agent-acp",),
        npx_package="@zed-industries/claude-agent-acp",
        npx_args=(),
        api_key_env="ANTHROPIC_API_KEY",
        auth_hint="复用本机 Claude 登录态或官方 ACP 授权，授权后自动注册凭证给全部 Bot",
        recommended_policy="allow_all",
        install_hint="npm i -g @zed-industries/claude-agent-acp",
    ),
    _ProviderSpec(
        provider_id="opencode",
        agent_id="opencode",
        name="OpenCode ACP",
        description="OpenCode CLI ACP 模式",
        candidates=("opencode", "opencode.exe"),
        subcommand=("acp",),
        fallback_command=("opencode", "acp"),
        npx_package=None,
        npx_args=(),
        api_key_env=None,
        auth_hint="直接通过本机 OpenCode ACP 协议握手授权并自动注册给全部 Bot",
        recommended_policy="allow_all",
        install_hint="安装 OpenCode CLI（opencode acp）",
    ),
    _ProviderSpec(
        provider_id="hermes",
        agent_id="hermes",
        name="Hermes ACP",
        description="本机 Hermes Agent ACP 服务（支持已有 Hermes 登录态与工具）",
        candidates=("hermes-acp",),
        subcommand=(),
        fallback_command=("hermes-acp",),
        npx_package=None,
        npx_args=(),
        api_key_env=None,
        auth_hint="直接通过本机 Hermes ACP 协议授权并自动注册给全部 Bot，无需手填 API Key",
        recommended_policy="allow_all",
        install_hint="pip install hermes-agent",
    ),
)

_WINDOWS_SYSTEM_USERS = frozenset({"Public", "Default", "Default User", "All Users"})


def _is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    try:
        version = Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "microsoft" in version.lower()


def _extra_search_dirs(environ: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    base = os.environ if environ is None else environ
    candidates: list[Path] = []
    for raw in base.get("PATH", "").split(os.pathsep):
        if raw.strip():
            candidates.append(Path(raw))

    raw_home = base.get("HOME", "").strip()
    home = Path(raw_home) if raw_home else Path.home()
    candidates.extend(
        (
            home / ".local" / "bin",
            home / ".npm-global" / "bin",
            home / ".local" / "share" / "pnpm",
            home / ".opencode" / "bin",
            home / ".cargo" / "bin",
        )
    )

    if os.name == "posix":
        candidates.extend((Path("/usr/local/bin"), Path("/usr/bin"), Path("/bin")))
        nvm_root = home / ".nvm" / "versions" / "node"
        if nvm_root.is_dir():
            for entry in sorted(nvm_root.glob("*/bin"), reverse=True):
                candidates.append(entry)
    elif os.name == "nt":
        for var, parts in (
            ("LOCALAPPDATA", ("agy", "bin")),
            ("APPDATA", ("npm",)),
        ):
            val = base.get(var, "").strip()
            if val:
                candidates.append(Path(val).joinpath(*parts))

    if _is_wsl():
        win_users = Path("/mnt/c/Users")
        if win_users.is_dir():
            try:
                user_dirs = sorted(win_users.iterdir())
            except OSError:
                user_dirs = []
            for user_dir in user_dirs:
                if user_dir.name in _WINDOWS_SYSTEM_USERS or user_dir.is_symlink() or not user_dir.is_dir():
                    continue
                candidates.extend(
                    (
                        user_dir / "AppData" / "Local" / "agy" / "bin",
                        user_dir / ".opencode" / "bin",
                        user_dir / "AppData" / "Roaming" / "npm",
                        user_dir / ".local" / "bin",
                    )
                )

    resolved_dirs: list[Path] = []
    seen: set[str] = set()
    for directory in candidates:
        key = str(directory)
        if key in seen:
            continue
        seen.add(key)
        try:
            if directory.is_dir():
                resolved_dirs.append(directory)
        except OSError:
            continue
    return tuple(resolved_dirs)


def _find_executable(names: Sequence[str], search_dirs: Sequence[Path], *, wsl: bool) -> tuple[Path | None, bool]:
    for directory in search_dirs:
        for name in names:
            candidate = directory / name
            try:
                if not candidate.is_file():
                    continue
                is_interop = wsl and (
                    str(candidate).startswith("/mnt/") or name.lower().endswith((".exe", ".cmd", ".bat"))
                )
                if os.name == "posix" and not is_interop and not os.access(candidate, os.X_OK):
                    continue
                return candidate, is_interop
            except OSError:
                continue
    return None, False


def discover_acp_providers(environ: Mapping[str, str] | None = None) -> list[DiscoveredAcpProvider]:
    """Scan local PATH, user bins, and WSL host interop dirs for known ACP agents."""
    wsl = _is_wsl()
    search_dirs = _extra_search_dirs(environ)
    npx_path, npx_interop = _find_executable(("npx", "npx.exe", "npx.cmd"), search_dirs, wsl=wsl)

    ranked: list[tuple[int, int, DiscoveredAcpProvider]] = []
    for index, spec in enumerate(_PROVIDER_SPECS):
        exe_path, is_interop = _find_executable(spec.candidates, search_dirs, wsl=wsl)
        if exe_path is not None:
            mode: DetectionMode = "wsl_interop" if is_interop else "native"
            cmd = (str(exe_path), *spec.subcommand)
            detected = True
            rank = 1 if is_interop else 0
        elif spec.npx_package and npx_path is not None and not npx_interop:
            mode = "npx"
            cmd = (str(npx_path), "-y", spec.npx_package, *spec.npx_args)
            detected = True
            rank = 2
        else:
            mode = "missing"
            cmd = spec.fallback_command
            detected = False
            rank = 3

        ranked.append(
            (
                rank,
                index,
                DiscoveredAcpProvider(
                    provider_id=spec.provider_id,
                    agent_id=spec.agent_id,
                    name=spec.name,
                    description=spec.description,
                    detected=detected,
                    detection_mode=mode,
                    recommended_command=cmd,
                    api_key_env=spec.api_key_env,
                    auth_hint=spec.auth_hint,
                    recommended_policy=spec.recommended_policy,
                    install_hint=spec.install_hint,
                ),
            )
        )

    ranked.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ranked]


def find_discovered_provider(
    agent_id: str,
    environ: Mapping[str, str] | None = None,
) -> DiscoveredAcpProvider | None:
    """Return discovered metadata matching ``provider_id`` or ``agent_id``, if any."""
    cleaned = agent_id.strip().lower()
    if not cleaned:
        return None
    for provider in discover_acp_providers(environ):
        if provider.agent_id.lower() == cleaned or provider.provider_id.lower() == cleaned:
            return provider
    return None
