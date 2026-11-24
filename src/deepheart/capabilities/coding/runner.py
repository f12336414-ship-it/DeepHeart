"""External coding, review and test adapters for the fixed relay roles."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from deepheart.runtime.acp import (
    AcpAgentRegistry,
    AcpEventHandler,
    SdkAcpClient,
    parse_tool_spec,
    resolve_bot_execution,
)
from deepheart.runtime.models.gateway import _AgentName, _Endpoint, _LAST_CAPABILITY_DIAGNOSTICS, _model_capability
from deepheart.runtime.models.model_router import BudgetLimit, ModelRouter, ModelUnavailable
from deepheart.runtime.sandbox import LinuxSandbox, ToolBlockedError, ToolExecutionError

from .acp_adapter import AcpCodingAdapter
from .types import CodeResult, ReviewResult, TestResult

if TYPE_CHECKING:
    from deepheart.memory.memory import MemoryPrincipal, MemoryStore
    from deepheart.runtime.models.model_router import ModelRequest

RoleToolName = Literal["codex", "claude", "agy", "acp"]

__all__ = [
    "CodeResult",
    "ReviewResult",
    "RoleToolName",
    "TestResult",
    "ToolBlockedError",
    "ToolExecutionError",
    "ToolRunner",
    "configured_role_acp_agent",
    "configured_role_protocol",
    "role_tool_overridden_by_env",
]


_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"decision": {"type": "string", "enum": ["approve", "reject"]}, "summary": {"type": "string"}},
    "required": ["decision", "summary"],
    "additionalProperties": False,
}
_MODEL_PORT = 16841
_MCP_COMMAND = {"command": "/opt/deepheart/socat", "args": ["STDIO", "UNIX-CONNECT:/run/deepheart-memory.sock"]}

# Only this operation's private UDS is reachable from the sandbox. The CLI can
# use ordinary Responses HTTP without receiving the provider's API credential.
_START_MODEL_RELAY = """
import os
import socket
import subprocess
import sys
import time

port, agent, *command = sys.argv[1:]
relay = subprocess.Popen(['/opt/deepheart/socat',
                          'TCP4-LISTEN:' + port + ',bind=127.0.0.1,reuseaddr,fork,max-children=4',
                          'UNIX-CONNECT:/run/deepheart-model.sock'], stdin=subprocess.DEVNULL)
try:
    for _ in range(80):
        if relay.poll() is not None:
            sys.exit('model relay exited during startup')
        try:
            with socket.create_connection(('127.0.0.1', int(port)), timeout=0.1):
                break
        except OSError:
            time.sleep(0.025)
    else:
        sys.exit('model relay did not start')
    environment = os.environ.copy()
    gateway = 'http://127.0.0.1:' + port
    if agent == 'claude':
        environment.update(ANTHROPIC_BASE_URL=gateway, ANTHROPIC_API_KEY='deepheart-operation-capability',
                           CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', DISABLE_AUTOUPDATER='1',
                           CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS='1', ENABLE_TOOL_SEARCH='false')
    elif agent == 'agy':
        environment.update(GOOGLE_GEMINI_BASE_URL=gateway, GEMINI_API_KEY='deepheart-operation-capability')
    sys.exit(subprocess.call(command, env=environment))
finally:
    relay.terminate()
"""


def coder_session_root(state: Path, worktree: Path, protocol: _AgentName) -> Path:
    key = hashlib.sha256(os.fsencode(worktree.resolve())).hexdigest()
    return state / (key if protocol == "codex" else f"{protocol}-{key}")


def review_session_root(state: Path, task_id: str) -> Path:
    return state / ("review-task-" + hashlib.sha256(task_id.encode("utf-8")).hexdigest())


class ToolRunner:
    def __init__(
        self,
        state_dir: Path,
        sandbox: LinuxSandbox,
        codex: Path,
        coder_model: str,
        reviewer_model: str,
        *,
        agent_timeout: float = 600,
        test_timeout: float = 120,
        coder_tool: RoleToolName = "codex",
        reviewer_tool: RoleToolName = "codex",
        claude: Path = Path("/usr/local/bin/claude"),
        agy: Path = Path("/usr/local/bin/agy"),
        acp_coder: AcpCodingAdapter | None = None,
        acp_reviewer: AcpCodingAdapter | None = None,
        acp_event_handler: AcpEventHandler | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.sandbox = sandbox
        self.executables = {"codex": codex, "claude": claude, "agy": agy}
        self.coder_tool = coder_tool
        self.reviewer_tool = reviewer_tool
        self.acp_coder = acp_coder
        self.acp_reviewer = acp_reviewer
        self.acp_event_handler = acp_event_handler
        self._claude_restricted = False
        if "claude" in (coder_tool, reviewer_tool):
            restricted = os.getenv("DEEPHEART_CLAUDE_RESTRICTED", "0")
            if restricted not in {"0", "1"}:
                raise ToolBlockedError("DEEPHEART_CLAUDE_RESTRICTED must be 0 or 1")
            self._claude_restricted = restricted == "1"
        self.coder_model = coder_model
        self.reviewer_model = reviewer_model
        self.agent_timeout = agent_timeout
        self.test_timeout = test_timeout
        self._model_router: Callable[[], ModelRouter | None] | None = None

    @classmethod
    def from_environment(cls, state_dir: Path) -> ToolRunner:
        coder = configured_role_protocol("coder", state_dir=state_dir)
        reviewer = configured_role_protocol("reviewer", state_dir=state_dir)
        acp_coder = None
        acp_reviewer = None
        if "acp" in (coder, reviewer):
            registry = AcpAgentRegistry.from_environment(state_dir=state_dir)
            if coder == "acp":
                coder_profile = registry.resolve_for_role(
                    "coder", explicit_agent_id=configured_role_acp_agent("coder", state_dir=state_dir)
                )
                acp_coder = AcpCodingAdapter(SdkAcpClient(coder_profile), state_dir=state_dir)
            if reviewer == "acp":
                reviewer_profile = registry.resolve_for_role(
                    "reviewer", explicit_agent_id=configured_role_acp_agent("reviewer", state_dir=state_dir)
                )
                acp_reviewer = AcpCodingAdapter(SdkAcpClient(reviewer_profile), state_dir=state_dir)
        return cls(
            state_dir,
            LinuxSandbox(bwrap=Path(os.getenv("DEEPHEART_BWRAP_BIN", "/usr/bin/bwrap")),
                         socat=Path(os.getenv("DEEPHEART_SOCAT_BIN", "/usr/bin/socat"))),
            Path(os.getenv("DEEPHEART_CODEX_BIN", "/usr/local/bin/codex")),
            os.getenv("DEEPHEART_CODER_MODEL", os.getenv(f"DEEPHEART_{coder.upper()}_MODEL", "")),
            os.getenv("DEEPHEART_REVIEWER_MODEL", os.getenv(f"DEEPHEART_{reviewer.upper()}_MODEL", "")),
            coder_tool=coder, reviewer_tool=reviewer,
            claude=Path(os.getenv("DEEPHEART_CLAUDE_BIN", "/usr/local/bin/claude")),
            agy=Path(os.getenv("DEEPHEART_AGY_BIN", "/usr/local/bin/agy")),
            acp_coder=acp_coder,
            acp_reviewer=acp_reviewer,
        )

    def _preflight_roles(self, roles: Sequence[Literal["coder", "reviewer"]]) -> None:
        selected = [
            (self.coder_tool, self.coder_model) if role == "coder" else (self.reviewer_tool, self.reviewer_model)
            for role in roles
        ]
        native_roles = [(name, model) for name, model in selected if name != "acp"]
        if native_roles:
            self.sandbox.preflight(model_capability=True)
            routed = (self._model_router() is not None if self._model_router is not None
                      else bool(os.getenv("DEEPHEART_MODEL_ROUTER_CONFIG")))
            for name, model in set(native_roles):
                executable = self.sandbox._executable(self.executables[name])
                variable = f"DEEPHEART_{name.upper()}_BIN"
                try:
                    with executable.open("rb") as binary:
                        if binary.read(4) != b"\x7fELF":
                            raise ToolBlockedError(f"{variable} must point to the native Linux {name} executable")
                except OSError as exc:
                    raise ToolBlockedError(f"could not read {variable}") from exc
                if not routed:
                    _check_wire_model(name, model)
                _Endpoint.from_environment(name)
        if "coder" in roles and self.coder_tool == "acp":
            if self.acp_coder is None:
                raise ToolBlockedError("coder tool is configured as acp without an ACP adapter")
            self.acp_coder.preflight()
        if "reviewer" in roles and self.reviewer_tool == "acp":
            if self.acp_reviewer is None:
                raise ToolBlockedError("reviewer tool is configured as acp without an ACP adapter")
            self.acp_reviewer.preflight()
        self._prepare_state()

    def preflight(self) -> None:
        self._preflight_roles(("coder", "reviewer"))

    def set_cancel_event(self, event: threading.Event) -> None:
        self.sandbox.cancel_event = event

    def set_model_router(self, router: ModelRouter | None) -> None:
        self._model_router = lambda: router

    def _prepare_state(self) -> Path:
        try:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            metadata = self.state_dir.lstat()
        except OSError as exc:
            raise ToolBlockedError("could not create private DeepHeart session directory") from exc
        if self.state_dir.is_symlink() or (
            hasattr(os, "getuid") and (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077)
        ):
            raise ToolBlockedError("DeepHeart session directory requires controller ownership and mode 0700")
        return self.state_dir.resolve()

    def _resolve_acp_model(self, routing: ModelRequest | None, fallback_model: str) -> str | None:
        fallback = fallback_model.strip() or None
        if routing is None:
            return fallback
        try:
            router = (self._model_router() if self._model_router is not None
                      else ModelRouter.from_environment(self.state_dir.parent / "models.sqlite"))
            if router is not None:
                try:
                    return router.prepare(routing, protocol="acp").spec.name
                except ModelUnavailable:
                    if routing.explicit_model is not None:
                        raise
                    return fallback
            if routing.explicit_model is not None:
                raise ModelUnavailable("The task's explicit model requires DEEPHEART_MODEL_ROUTER_CONFIG")
        except (ValueError, ModelUnavailable, BudgetLimit) as exc:
            raise ToolBlockedError(str(exc)) from exc
        return fallback

    def code(
        self, prompt: str, worktree: Path, inputs: Path | None = None, session_id: str | None = None,
        *, rules: Path | None = None, memory: tuple[MemoryStore, MemoryPrincipal] | None = None,
        routing: ModelRequest | None = None,
    ) -> CodeResult:
        if self.coder_tool == "acp":
            if self.acp_coder is None:
                raise ToolBlockedError("coder tool is configured as acp without an ACP adapter")
            self._preflight_roles(("coder",))
            model = self._resolve_acp_model(routing, self.coder_model)
            return self.acp_coder.code(
                prompt,
                worktree,
                inputs=inputs,
                session_id=session_id,
                rules=rules,
                memory=memory,
                model=model,
                cancel_event=self.sandbox.cancel_event,
                event_handler=self.acp_event_handler,
            )
        self.preflight()
        workspace_state = coder_session_root(self._prepare_state(), worktree, self.coder_tool)
        workspace_state.mkdir(mode=0o700, exist_ok=True)
        if session_id is not None:
            try:
                if str(uuid.UUID(session_id)) != session_id:
                    raise ValueError
            except ValueError:
                raise ToolBlockedError("invalid persisted coder session identifier") from None
            home = workspace_state / session_id
            if home.is_symlink() or not home.is_dir():
                raise ToolBlockedError("coder session is not present for this workspace")
            summary, reported = self._invoke(prompt, worktree, inputs, home, self.coder_model, session_id=session_id,
                                             rules=rules, memory=memory, routing=routing)
            if reported != session_id:
                raise ToolExecutionError("the coding agent resumed a different session than requested")
            return CodeResult(summary, reported)
        temporary = Path(tempfile.mkdtemp(prefix="new-", dir=workspace_state))
        try:
            summary, reported = self._invoke(prompt, worktree, inputs, temporary, self.coder_model,
                                             rules=rules, memory=memory, routing=routing)
            destination = workspace_state / reported
            if destination.exists():
                raise ToolExecutionError("the coding agent reported a duplicate session identifier")
            try:
                temporary.rename(destination)
            except OSError as exc:
                raise ToolExecutionError("the coding agent completed but its session could not be persisted") from exc
            return CodeResult(summary, reported)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary, ignore_errors=True)

    def review(
        self, prompt: str, worktree: Path, inputs: Path | None = None,
        *, rules: Path | None = None, memory: tuple[MemoryStore, MemoryPrincipal] | None = None,
        routing: ModelRequest | None = None,
    ) -> ReviewResult:
        if self.reviewer_tool == "acp":
            if self.acp_reviewer is None:
                raise ToolBlockedError("reviewer tool is configured as acp without an ACP adapter")
            self._preflight_roles(("reviewer",))
            model = self._resolve_acp_model(routing, self.reviewer_model)
            return self.acp_reviewer.review(
                prompt,
                worktree,
                inputs=inputs,
                rules=rules,
                memory=memory,
                model=model,
                cancel_event=self.sandbox.cancel_event,
                event_handler=self.acp_event_handler,
            )
        self.preflight()
        prefix = ("Review the candidate in the read-only /workspace against the task and any patch in /inputs. "
                  "Inspect the actual changes and test evidence. Approve only if requirements are satisfied. "
                  "Reject with concrete findings and actionable corrections when changes are needed. "
                  'Return a JSON object with only the keys "decision" ("approve" or "reject") and "summary" (text).\n\n')
        state = self._prepare_state()
        if memory is not None:
            state = review_session_root(state, memory[1].task_id)
            if state.is_symlink() or state.is_junction():
                raise ToolBlockedError("Reviewer session scope must be a private directory")
            state.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="review-", dir=state) as directory:
            summary, _ = self._invoke(prefix + prompt, worktree, inputs, Path(directory), self.reviewer_model,
                                      review=True, rules=rules, memory=memory, routing=routing)
        try:
            report = json.loads(summary)
            if (not isinstance(report, dict) or set(report) != {"decision", "summary"}
                    or report["decision"] not in ("approve", "reject")
                    or not isinstance(report["summary"], str) or not report["summary"].strip()):
                raise ValueError
        except (ValueError, TypeError):
            raise ToolExecutionError("the review agent did not return a valid decision and summary") from None
        return ReviewResult(report["decision"], report["summary"].strip()[:8000])

    def test(self, worktree: Path, test_command: Sequence[str], inputs: Path | None = None) -> TestResult:
        """Run the configured command on a disposable candidate checkout."""
        result = self.sandbox.run(test_command, worktree, inputs=inputs, writable=True, timeout=self.test_timeout)
        summary = result.output.strip()[-4000:] or f"Test command exited with status {result.returncode}."
        return TestResult(result.returncode, summary)

    def _invoke(
        self, prompt: str, worktree: Path, inputs: Path | None, home: Path, model: str,
        *, session_id: str | None = None, review: bool = False, rules: Path | None = None,
        memory: tuple[MemoryStore, MemoryPrincipal] | None = None, routing: ModelRequest | None = None,
    ) -> tuple[str, str]:
        name = self.reviewer_tool if review else self.coder_tool
        claude_restricted = name == "claude" and self._claude_restricted
        endpoint = _Endpoint.from_environment(name)
        spend = None
        if routing is not None:
            try:
                router = (self._model_router() if self._model_router is not None
                          else ModelRouter.from_environment(self.state_dir.parent / "models.sqlite"))
                if router is not None:
                    spend = router.prepare(routing, protocol=name)
                    model = spend.spec.name
                elif routing.explicit_model is not None:
                    raise ModelUnavailable("The task's explicit model requires DEEPHEART_MODEL_ROUTER_CONFIG")
            except (ValueError, ModelUnavailable, BudgetLimit) as exc:
                raise ToolBlockedError(str(exc)) from exc
        _check_wire_model(name, model)
        _LAST_CAPABILITY_DIAGNOSTICS.value = None
        capability = (_model_capability(endpoint, model, self.agent_timeout, spend=spend) if spend is not None
                      else _model_capability(endpoint, model, self.agent_timeout))
        with capability as (socket_path, directory):
            schema = None
            if review and name in {"codex", "agy"}:
                schema = directory / "review.json"
                schema.write_text(json.dumps(_REVIEW_SCHEMA), encoding="utf-8")
            if memory and not claude_restricted:
                from deepheart.memory.memory_mcp import memory_stdio_socket

                transport = memory_stdio_socket(*memory, directory, timeout=self.agent_timeout)
            else:
                transport = nullcontext()
            with transport as memory_socket:
                memory_enabled = memory_socket is not None
                memory_config = None
                if name == "codex":
                    agent_command = self._codex_command(model, session_id, review, memory=memory_enabled)
                elif name == "claude":
                    agent_command = _claude_command(model, session_id, review, rules=rules is not None,
                                                    memory=memory_enabled, restricted=claude_restricted)
                else:
                    agent_command, prompt = _agy_command(model, session_id, review, prompt, rules=rules)
                    if memory_enabled:
                        memory_config = directory / "agy-mcp.json"
                        memory_config.write_text(json.dumps({"mcpServers": {"deepheart_memory": _MCP_COMMAND}}),
                                                 encoding="utf-8")
                command = ["/usr/bin/python3", "-I", "-c", _START_MODEL_RELAY, str(_MODEL_PORT), name, *agent_command]
                result = self.sandbox.run(command, worktree, inputs=inputs, writable=not review, session=home,
                                          agent=self.executables[name], agent_name=name, capability=socket_path, output_schema=schema,
                                          rules=rules, memory=memory_socket, memory_config=memory_config,
                                          prompt=prompt, timeout=self.agent_timeout)
        diag = getattr(_LAST_CAPABILITY_DIAGNOSTICS, "value", None)
        if result.returncode:
            if isinstance(diag, dict) and diag.get("successful_responses", 0) == 0 and (
                diag.get("upstream_rate_limited") or (diag.get("dispatched_requests", 0) == 0 and not diag.get("unresolved"))
            ):
                raise ToolBlockedError(
                    f"{name} exited with status {result.returncode} before completing an admitted model request"
                )
            raise ToolExecutionError(f"{name} exited with status {result.returncode}; no successful turn was recorded")
        parse = {"codex": _codex_result, "claude": _claude_result, "agy": _agy_result}[name]
        return parse(result.output)

    @staticmethod
    def _codex_command(model: str, session_id: str | None, review: bool, *, memory: bool) -> list[str]:
        command = ["/opt/deepheart/codex", "exec"]
        if session_id is not None:
            command.append("resume")
        command.extend(("--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
                        "--dangerously-bypass-approvals-and-sandbox", "--model", model))
        config = {
            "model_provider": "deepheart",
            "model_providers.deepheart.name": "DeepHeart scoped model gateway",
            "model_providers.deepheart.base_url": f"http://127.0.0.1:{_MODEL_PORT}/v1",
            "model_providers.deepheart.wire_api": "responses",
            "model_providers.deepheart.request_max_retries": 0,
            "model_providers.deepheart.stream_max_retries": 0,
            "model_providers.deepheart.supports_websockets": False,
            "check_for_update_on_startup": False,
            "web_search": "disabled",
        }
        if memory:
            config.update({f"mcp_servers.deepheart_memory.{key}": value for key, value in _MCP_COMMAND.items()})
            config["mcp_servers.deepheart_memory.required"] = True
        for key, value in config.items():
            command.extend(("-c", f"{key}={json.dumps(value)}"))
        for feature in ("apps", "goals", "hooks", "multi_agent", "plugins", "plugin_discovery_prefetch",
                        "remote_plugin", "skill_search", "skill_mcp_dependency_install"):
            command.extend(("--disable", feature))
        if review:
            command.extend(("--ephemeral", "--output-schema", "/run/deepheart-output-schema.json"))
        if session_id is not None:
            command.append(session_id)
        command.append("-")
        return command


def _parse_role_tool(value: str) -> tuple[RoleToolName, str | None]:
    engine, agent_id = parse_tool_spec(value, allowed_engines=("codex", "claude", "agy", "acp"))
    return engine, agent_id  # type: ignore[return-value]


def role_tool_overridden_by_env(role: Literal["coder", "reviewer"]) -> bool:
    return resolve_bot_execution(role).overridden_by_env


def configured_role_protocol(role: Literal["coder", "reviewer"], *, state_dir: Path | None = None) -> RoleToolName:
    return resolve_bot_execution(role, state_dir=state_dir).engine  # type: ignore[return-value]


def configured_role_acp_agent(role: Literal["coder", "reviewer"], *, state_dir: Path | None = None) -> str | None:
    resolved = resolve_bot_execution(role, state_dir=state_dir)
    if resolved.engine != "acp":
        return None
    if resolved.source == "env":
        raw = os.getenv(f"DEEPHEART_{role.upper()}_TOOL", "").strip()
        if raw:
            _, inline = _parse_role_tool(raw)
            if inline is not None:
                return inline
        default_raw = os.getenv("DEEPHEART_DEFAULT_TOOL", "").strip()
        if not raw and default_raw:
            _, default_inline = parse_tool_spec(default_raw, allowed_engines=("acp",))
            if default_inline is not None:
                return default_inline
        env_agent = os.getenv(f"DEEPHEART_ACP_{role.upper()}_AGENT", "").strip()
        return parse_tool_spec(f"acp:{env_agent}", allowed_engines=("acp",))[1] if env_agent else None
    if resolved.source == "bot":
        return resolved.explicit_agent_id
    return resolved.agent_id


def _check_wire_model(name: _AgentName, model: str) -> None:
    if not model.strip() or (name == "agy" and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", model)):
        raise ToolBlockedError(f"configure a valid {name} model name in the model catalog or role settings")


def _agent_name(value: str) -> RoleToolName:
    return _parse_role_tool(value)[0]


def _claude_command(
    model: str, session_id: str | None, review: bool, *, rules: bool, memory: bool, restricted: bool = False,
) -> list[str]:
    command = ["/opt/deepheart/claude", "--print", "--bare", "--output-format", "json", "--model", model]
    if restricted:
        tools = "Read,Glob,Grep" if review else "Read,Edit,Write,Glob,Grep"
        command.extend(("--restricted", "--tools", tools, "--permission-mode", "dontAsk" if review else "acceptEdits",
                        "--add-dir", "/inputs", "--disallowedTools", "mcp__*", "--disable-slash-commands"))
    else:
        tools = "Read,Glob,Grep" if review else "Bash,Edit,Write,Read,Glob,Grep"
        command.extend(("--tools", tools, "--permission-mode", "bypassPermissions"))
    command.extend(("--strict-mcp-config", "--no-chrome"))
    if session_id:
        command.extend(("--resume", session_id))
    if review:
        command.append("--no-session-persistence")
    if rules:
        command.extend(("--append-system-prompt-file", "/run/deepheart-rules.md", "--system-prompt-snapshot", "off"))
    if memory and not restricted:
        command.extend(("--mcp-config", json.dumps({"mcpServers": {"deepheart_memory": _MCP_COMMAND}})))
    return command


def _agy_command(
    model: str, session_id: str | None, review: bool, prompt: str, *, rules: Path | None,
) -> tuple[list[str], str]:
    settings = {"modelProvider": "gemini"}
    command = ["/opt/deepheart/agy", "--input-format", "stream-json", "--output-format", "stream-json",
               "--model", model, "--disable-slash-commands", "--dangerously-skip-permissions",
               "--settings", json.dumps(settings)]
    if session_id is not None:
        command.extend(("--conversation", session_id))
    if review:
        command.extend(("--json-schema", "/run/deepheart-output-schema.json"))
    if rules:
        prompt = f"Controller rules for this turn:\n{rules.read_text(encoding='utf-8')}\n\nTask instructions:\n{prompt}"
    return command, json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def _parse_events(output: str) -> Iterator[dict]:
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            continue
        if isinstance(event, dict):
            yield event


def _finished_result(agent: str, summary: object, thread: object) -> tuple[str, str]:
    try:
        if (not isinstance(thread, str) or str(uuid.UUID(thread)) != thread
                or not isinstance(summary, str) or not summary.strip()):
            raise ValueError
    except ValueError:
        raise ToolExecutionError(f"{agent} did not report a completed turn with a valid session and result") from None
    if len(summary) > 32_000:
        raise ToolExecutionError(f"{agent} result exceeded its configured size")
    return summary.strip(), thread


def _codex_result(output: str) -> tuple[str, str]:
    thread = None
    summary = ""
    completed = False
    for event in _parse_events(output):
        match event.get("type"):
            case "thread.started":
                thread = event.get("thread_id")
            case "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    summary = item["text"].strip()
            case "turn.completed":
                completed = True
            case "turn.failed":
                raise ToolExecutionError("Codex reported a failed turn")
    return _finished_result("Codex", summary if completed else None, thread)


def _claude_result(output: str) -> tuple[str, str]:
    for event in _parse_events(output):
        if event.get("type") != "result":
            continue
        if event.get("subtype") != "success" or event.get("is_error") is not False:
            break
        return _finished_result("Claude Code", event.get("result"), event.get("session_id"))
    raise ToolExecutionError("Claude Code did not report a successful result")


def _agy_result(output: str) -> tuple[str, str]:
    for event in _parse_events(output):
        result = event.get("result")
        if event.get("event") != "result" or not isinstance(result, dict):
            continue
        if result.get("status") != "SUCCESS":
            break
        structured = result.get("structured_output")
        response = json.dumps(structured) if isinstance(structured, dict) else result.get("response")
        return _finished_result("Antigravity", response, result.get("conversation_id"))
    raise ToolExecutionError("Antigravity did not report a successful result")
