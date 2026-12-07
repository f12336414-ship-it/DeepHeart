from __future__ import annotations

import asyncio
import json
import os
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from deepheart.bots.registry import BotCard, BotRegistry
from deepheart.capabilities.coding.acp_adapter import AcpCodingAdapter
from deepheart.capabilities.coding.runner import (
    ToolBlockedError,
    ToolRunner,
    configured_role_acp_agent,
    configured_role_protocol,
)
from deepheart.entrypoints.web.app import create_app
from deepheart.memory.memory import MemoryPrincipal, MemoryStore
from deepheart.runtime.acp import (
    AcpAgentProfile,
    AcpAgentRegistry,
    AcpAuthMethodSpec,
    AcpAuthSessionManager,
    AcpAuthorizationGrant,
    AcpBlockedError,
    AcpConfigStore,
    AcpExecutionError,
    AcpPermissionOption,
    AcpPermissionRequest,
    AcpSessionRequest,
    AcpUpdateEvent,
    BotExecutionBinding,
    GlobalAcpBinding,
    RoleToolBinding,
    SdkAcpClient,
    StaticPermissionPolicy,
    acp_state_root,
    discover_acp_providers,
    resolve_bot_execution,
    validate_acp_session_id,
)
from deepheart.runtime.acp.sdk_client import _acp_wire_path, _parse_sdk_auth_methods


def test_final_message_keeps_same_id_chunks_and_excludes_previous_status():
    from acp.schema import AgentMessageChunk, TextContentBlock
    from deepheart.runtime.acp.sdk_client import _SdkClientBridge

    bridge = _SdkClientBridge(permission_handler=StaticPermissionPolicy("deny_all"), event_handler=None)
    for mid, text in [(None, "opening"), ("status", "provider notice"), ("answer", "A-"), ("answer", "52")]:
        chunk = AgentMessageChunk(message_id=mid, content=TextContentBlock(type="text", text=text))
        asyncio.run(bridge.session_update("session", chunk))
    assert bridge.final_message == "A-52"
    assert bridge.text == "openingprovider noticeA-52"
from deepheart.workflows.engine import RelayEngine


_FIXTURE_AGENT_SCRIPT = textwrap.dedent(
    """
    from __future__ import annotations

    import asyncio
    import json
    import os
    import sys
    from pathlib import Path

    from acp import Agent, PROTOCOL_VERSION, RequestError, run_agent
    from acp.schema import (
        AgentCapabilities,
        AgentMessageChunk,
        AgentThoughtChunk,
        AuthenticateResponse,
        Implementation,
        InitializeResponse,
        LoadSessionResponse,
        NewSessionResponse,
        PermissionOption,
        PromptResponse,
        SetSessionConfigOptionResponse,
        SetSessionModeResponse,
        TextContentBlock,
        ToolCallProgress,
        ToolCallStart,
        ToolCallUpdate,
        Usage,
    )


    class FixtureAcpAgent(Agent):
        def __init__(self) -> None:
            self._conn = None
            self._sessions: dict[str, dict] = {}
            self._cancelled: set[str] = set()
            self._store_path: Path | None = None

        def on_connect(self, conn) -> None:
            self._conn = conn

        def _load_persisted(self) -> dict[str, dict]:
            if self._store_path and self._store_path.is_file():
                return json.loads(self._store_path.read_text(encoding="utf-8"))
            return {}

        def _save_persisted(self) -> None:
            if self._store_path is not None:
                self._store_path.write_text(json.dumps(self._sessions), encoding="utf-8")

        async def initialize(self, protocol_version: int, client_capabilities=None, client_info=None, **kwargs):
            return InitializeResponse(
                protocol_version=min(protocol_version, PROTOCOL_VERSION),
                agent_capabilities=AgentCapabilities(load_session=True),
                agent_info=Implementation(name="fixture-acp", version="1.2.3"),
            )

        async def authenticate(self, method_id: str, **kwargs):
            if method_id == "bad_auth":
                raise RequestError.auth_required({"reason": "invalid auth_method"})
            return AuthenticateResponse()

        async def new_session(self, cwd: str, additional_directories=None, mcp_servers=None, **kwargs):
            self._store_path = Path(cwd) / ".fixture_acp_sessions.json"
            self._sessions = self._load_persisted()
            session_id = os.environ.get("FIXTURE_SESSION_ID", f"sess-{len(self._sessions) + 1}")
            mcp_grants = []
            for server in mcp_servers or []:
                args = list(getattr(server, "args", []) or [])
                if "--grant-file" in args:
                    idx = args.index("--grant-file")
                    if idx + 1 < len(args):
                        grant_file = Path(args[idx + 1])
                        mcp_grants.append({"file": str(grant_file), "exists": grant_file.is_file()})
            self._sessions[session_id] = {
                "cwd": cwd,
                "turns": 0,
                "mode": None,
                "model": None,
                "mcp_grants": mcp_grants,
                "additional_directories": list(additional_directories or []),
                "token": os.environ.get("FIXTURE_API_TOKEN", ""),
            }
            self._save_persisted()
            options = [{"id": "effort", "name": "Effort", "category": "thought_level", "type": "select",
                        "currentValue": "high", "options": [{"name": v, "value": v} for v in ("low", "high")]}]
            return NewSessionResponse(session_id=session_id, config_options=options)

        async def load_session(self, cwd: str, session_id: str, mcp_servers=None, additional_directories=None, **kwargs):
            self._store_path = Path(cwd) / ".fixture_acp_sessions.json"
            self._sessions = self._load_persisted()
            if session_id not in self._sessions:
                raise RequestError.resource_not_found(session_id)
            return LoadSessionResponse()

        async def set_session_mode(self, session_id: str, mode_id: str, **kwargs):
            self._sessions[session_id]["mode"] = mode_id
            self._save_persisted()
            return SetSessionModeResponse()

        async def set_config_option(self, config_id: str, session_id: str, value, **kwargs):
            self._sessions[session_id][config_id] = value
            self._save_persisted()
            return SetSessionConfigOptionResponse(config_options=[])

        async def cancel(self, session_id: str, **kwargs):
            self._cancelled.add(session_id)

        async def prompt(self, session_id: str, prompt: list, **kwargs):
            assert self._conn is not None
            text = "\\n".join(getattr(block, "text", "") for block in prompt)
            state = self._sessions[session_id]
            state["turns"] += 1
            self._save_persisted()

            if "[SLEEP]" in text:
                for _ in range(100):
                    if session_id in self._cancelled:
                        return PromptResponse(stop_reason="cancelled")
                    await asyncio.sleep(0.05)

            await self._conn.session_update(
                session_id,
                AgentThoughtChunk(content=TextContentBlock(text="planning turn")),
            )

            read_allowed = False
            edit_allowed = False
            if any(tag in text for tag in ("[PERMS]", "[REVIEW]", "[REVIEW_FENCED]", "[CODE]", "[ASSIST_")) or "Role Identity: Researcher (@researcher)" in text:
                await self._conn.session_update(
                    session_id,
                    ToolCallStart(tool_call_id="tc-read", title="Inspect file", kind="read", status="pending"),
                )
                read_resp = await self._conn.request_permission(
                    session_id=session_id,
                    tool_call=ToolCallUpdate(tool_call_id="tc-read", title="Inspect file", kind="read"),
                    options=[
                        PermissionOption(option_id="allow-read-once", name="Allow once", kind="allow_once"),
                        PermissionOption(option_id="reject-read", name="Reject", kind="reject_once"),
                    ],
                )
                read_allowed = read_resp.outcome.outcome == "selected"
                await self._conn.session_update(
                    session_id,
                    ToolCallProgress(tool_call_id="tc-read", status="completed" if read_allowed else "failed"),
                )

                edit_resp = await self._conn.request_permission(
                    session_id=session_id,
                    tool_call=ToolCallUpdate(tool_call_id="tc-edit", title="Write file", kind="edit"),
                    options=[
                        PermissionOption(option_id="allow-edit-once", name="Allow edit", kind="allow_once"),
                        PermissionOption(option_id="reject-edit", name="Reject edit", kind="reject_once"),
                    ],
                )
                edit_allowed = edit_resp.outcome.outcome == "selected"

            if "[REVIEW_FENCED]" in text:
                body = json.dumps({"decision": "approve", "summary": f"Checked via ACP with read={read_allowed}, edit={edit_allowed}"})
                reply = f"```json\\n{body}\\n```"
            elif "[REVIEW]" in text:
                reply = json.dumps({"decision": "approve", "summary": f"read={read_allowed}, edit={edit_allowed}"})
            elif "[INVALID_REVIEW]" in text:
                reply = "not-json-review"
            elif "Role Identity: Researcher (@researcher)" in text:
                reply = json.dumps({"kind": "finish", "summary": f"Researcher finished (read={read_allowed}, edit={edit_allowed})"})
            elif "[ASSIST_BAD_HANDOFF]" in text:
                reply = json.dumps({"kind": "handoff", "summary": "Escalating", "recipient": "coder", "goal": "Unauthorized"})
            elif "[ASSIST_HANDOFF]" in text:
                reply = json.dumps({"kind": "handoff", "summary": "Delegating", "recipient": "researcher", "goal": "Deep check"})
            elif "[ASSIST_PLAIN]" in text:
                reply = f"Plain ACP answer (read={read_allowed}, edit={edit_allowed})"
            else:
                reply = json.dumps(
                    {
                        "pid": os.getpid(),
                        "turns": state["turns"],
                        "mode": state["mode"],
                        "model": state["model"],
                        "effort": state.get("effort"),
                        "token": state["token"],
                        "read_allowed": read_allowed,
                        "edit_allowed": edit_allowed,
                        "mcp_grants": state["mcp_grants"],
                        "additional_directories": state["additional_directories"],
                        "prompt": text,
                    }
                )

            review_turn = "[REVIEW_FENCED]" in text or "[INVALID_REVIEW]" in text
            if review_turn:
                await self._conn.session_update(
                    session_id,
                    AgentMessageChunk(message_id="progress", content=TextContentBlock(
                        text='{"decision":"approve","summary":"unverified progress"}',
                    )),
                )
            mid = max(1, len(reply) // 2)
            for part in (reply[:mid], reply[mid:]):
                if part:
                    await self._conn.session_update(
                        session_id,
                        AgentMessageChunk(message_id="final" if review_turn else None,
                                          content=TextContentBlock(text=part)),
                    )

            return PromptResponse(
                stop_reason="end_turn",
                usage=Usage(total_tokens=12, input_tokens=7, output_tokens=5),
            )


    if __name__ == "__main__":
        asyncio.run(run_agent(FixtureAcpAgent()))
    """
)


def _write_fixture_agent(tmp_path: Path) -> Path:
    script = tmp_path / "fixture_acp_agent.py"
    script.write_text(_FIXTURE_AGENT_SCRIPT, encoding="utf-8")
    return script


@pytest.mark.parametrize(("requested", "model", "expected"), [("low", None, "low"), (None, None, None), ("low", "another", None)])
def test_sdk_negotiates_effort_only_when_advertised_by_selected_model(tmp_path, requested, model, expected):
    agent = _write_fixture_agent(tmp_path)
    client = SdkAcpClient(AcpAgentProfile(agent_id="fixture", name="Fixture", command=(sys.executable, str(agent))))
    answer = client.run_turn(AcpSessionRequest(cwd=tmp_path, prompt="hello", model=model, reasoning_effort=requested))
    state = json.loads((tmp_path / ".fixture_acp_sessions.json").read_text())[answer.session_id]
    assert state.get("effort") == expected


def test_acp_profile_env_expansion_and_secret_safety(monkeypatch):
    monkeypatch.setenv("FIXTURE_SECRET_VAR", "sk-secret-value-987654321")
    profile = AcpAgentProfile(
        agent_id="codex.test",
        name="Codex Fixture",
        command=(sys.executable, "-V"),
        env={"OPENAI_API_KEY": "${FIXTURE_SECRET_VAR}"},
    )
    assert "sk-secret-value-987654321" not in repr(profile)
    summary = profile.public_summary(available=True)
    assert summary["agent_id"] == "codex.test"
    assert "env" not in summary
    assert "command" not in summary
    assert "sk-secret-value-987654321" not in json.dumps(summary)

    env = profile.resolved_env()
    assert env["OPENAI_API_KEY"] == "sk-secret-value-987654321"

    missing = AcpAgentProfile(
        agent_id="missing",
        name="Missing",
        command=(sys.executable,),
        env={"OPENAI_API_KEY": "${DEFINITELY_MISSING_VAR}"},
    )
    with pytest.raises(AcpBlockedError, match="DEFINITELY_MISSING_VAR"):
        missing.resolved_env({})

    with pytest.raises(ValueError, match="Invalid ACP session identifier"):
        validate_acp_session_id("../escape")
    with pytest.raises(ValueError, match="Invalid ACP session identifier"):
        validate_acp_session_id("bad/session")


def test_static_permission_policy():
    options = (
        AcpPermissionOption(option_id="allow-1", name="Allow once", kind="allow_once"),
        AcpPermissionOption(option_id="reject-1", name="Reject", kind="reject_once"),
    )
    read_req = AcpPermissionRequest("s1", "t1", "Read", "read", options)
    edit_req = AcpPermissionRequest("s1", "t2", "Edit", "edit", options)
    exec_req = AcpPermissionRequest("s1", "t3", "Bash", "execute", options)
    search_req = AcpPermissionRequest("s1", "t4", "Search", "search", options)
    unknown_req = AcpPermissionRequest("s1", "t5", "Unknown", None, options)

    assert StaticPermissionPolicy("deny_all").decide(read_req).allowed is False

    read_policy = StaticPermissionPolicy("allow_read")
    assert read_policy.decide(read_req).allowed is True
    assert read_policy.decide(read_req).option_id == "allow-1"
    assert read_policy.decide(search_req).allowed is True
    assert read_policy.decide(edit_req).allowed is False
    assert read_policy.decide(exec_req).allowed is False
    assert read_policy.decide(unknown_req).allowed is False

    all_policy = StaticPermissionPolicy("allow_all")
    assert all_policy.decide(edit_req).allowed is True
    assert all_policy.decide(exec_req).option_id == "allow-1"


def test_acp_registry_loading_and_role_resolution(tmp_path):
    cfg = tmp_path / "acp_agents.json"
    cfg.write_text(
        json.dumps(
            {
                "default_agent": "codex",
                "agents": [
                    {
                        "agent_id": "codex",
                        "name": "Codex",
                        "command": [sys.executable, "-c", "pass"],
                        "env": {"OPENAI_API_KEY": "${TEST_CODEX_KEY}"},
                        "permission_policy": "allow_all",
                    },
                    {
                        "agent_id": "agy",
                        "name": "Antigravity",
                        "command": [sys.executable, "-c", "pass"],
                        "permission_policy": "allow_read",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    registry = AcpAgentRegistry.from_environment({"DEEPHEART_ACP_AGENTS_CONFIG": str(cfg), "TEST_CODEX_KEY": "k123456"})
    assert registry.get().agent_id == "codex"
    assert registry.resolve_for_role("coder").agent_id == "codex"
    assert registry.resolve_for_role("reviewer", explicit_agent_id="agy").agent_id == "agy"
    assert registry.resolve_for_role("reviewer", environ={"DEEPHEART_ACP_REVIEWER_AGENT": "agy"}).agent_id == "agy"

    summaries = registry.public_summaries({"TEST_CODEX_KEY": "k123456"})
    assert len(summaries) == 2
    assert all(item["available"] is True for item in summaries)
    assert "k123456" not in json.dumps(summaries)

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text(json.dumps({"agents": [{"agent_id": "x", "command": ["echo"], "unknown": 1}]}))
    with pytest.raises(AcpBlockedError, match="Unsupported ACP agent fields"):
        AcpAgentRegistry.from_file(bad_cfg)

    quick = AcpAgentRegistry.from_environment({"DEEPHEART_ACP_CMD": f'"{sys.executable}" -V'})
    assert quick.get().command[0] == sys.executable

    example_cfg = Path(__file__).resolve().parents[1] / "deploy" / "systemd" / "acp_agents.example.json"
    example_reg = AcpAgentRegistry.from_file(example_cfg)
    assert example_reg.get().agent_id == "codex"
    assert {p.agent_id for p in example_reg.list_profiles()} == {"codex", "agy", "claude", "opencode"}


def test_sdk_acp_client_end_to_end_turn_permissions_resume_and_cancel(tmp_path, monkeypatch):
    agent_script = _write_fixture_agent(tmp_path)
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    extra = tmp_path / "inputs"
    extra.mkdir()
    monkeypatch.setenv("TEST_ACP_TOKEN", "fixture-secret-token-xyz")

    profile = AcpAgentProfile(
        agent_id="fixture",
        name="Fixture ACP",
        command=(sys.executable, str(agent_script)),
        env={"FIXTURE_API_TOKEN": "${TEST_ACP_TOKEN}"},
        auth_method="api_key",
        mode="code",
        model="gpt-5-codex",
        permission_policy="allow_read",
        timeout_seconds=15.0,
    )
    client = SdkAcpClient(profile)
    client.preflight()

    events: list[AcpUpdateEvent] = []

    class Observer:
        def on_update(self, event: AcpUpdateEvent) -> None:
            events.append(event)

    first = client.run_turn(
        AcpSessionRequest(
            cwd=workdir,
            prompt="hello [PERMS]",
            additional_directories=(extra,),
            system_context="Obey rules",
        ),
        event_handler=Observer(),
    )
    assert first.stop_reason == "end_turn"
    assert first.agent_name == "fixture-acp"
    assert first.agent_version == "1.2.3"
    assert first.usage is not None and first.usage["total_tokens"] == 12
    assert any(event.kind == "thought_chunk" for event in events)
    assert any(event.kind == "tool_call" for event in events)
    assert any(event.kind == "message_chunk" for event in events)

    payload1 = json.loads(first.text)
    assert payload1["turns"] == 1
    assert payload1["mode"] == "code"
    assert payload1["model"] == "gpt-5-codex"
    assert payload1["token"] == "fixture-secret-token-xyz"
    assert payload1["read_allowed"] is True
    assert payload1["edit_allowed"] is False
    assert str(extra.resolve()) in payload1["additional_directories"]
    assert "Controller rules for this turn:" in payload1["prompt"]

    # Resume with allow_all permission override across a fresh subprocess.
    resumed = client.run_turn(
        AcpSessionRequest(cwd=workdir, prompt="second [PERMS]", session_id=first.session_id),
        permission_handler=StaticPermissionPolicy("allow_all"),
    )
    payload2 = json.loads(resumed.text)
    assert resumed.session_id == first.session_id
    assert payload2["turns"] == 2
    assert payload2["read_allowed"] is True
    assert payload2["edit_allowed"] is True

    # Verify cooperative cancellation terminates an in-flight turn cleanly.
    cancel = threading.Event()
    timer = threading.Timer(0.25, cancel.set)
    timer.start()
    t0 = time.monotonic()
    try:
        with pytest.raises(AcpExecutionError, match="canceled"):
            client.run_turn(AcpSessionRequest(cwd=workdir, prompt="[SLEEP]"), cancel_event=cancel)
    finally:
        timer.cancel()
    assert time.monotonic() - t0 < 5.0

    # Verify calling run_turn inside an active asyncio event loop works cleanly.
    async def run_inside_loop():
        return client.run_turn(AcpSessionRequest(cwd=workdir, prompt="inside loop"))

    inside = asyncio.run(run_inside_loop())
    assert json.loads(inside.text)["prompt"] == "inside loop"


def test_tool_runner_acp_from_environment_code_memory_and_review(tmp_path, monkeypatch):
    agent_script = _write_fixture_agent(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    workdir = tmp_path / "repo"
    workdir.mkdir()
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    rules = tmp_path / "rules.md"
    rules.write_text("Follow repository review rules.", encoding="utf-8")

    cfg = tmp_path / "acp.json"
    cfg.write_text(
        json.dumps(
            {
                "agents": [
                    {
                        "agent_id": "fixture-coder",
                        "name": "Fixture Coder",
                        "command": [sys.executable, str(agent_script)],
                        "permission_policy": "allow_all",
                    },
                    {
                        "agent_id": "fixture-reviewer",
                        "name": "Fixture Reviewer",
                        "command": [sys.executable, str(agent_script)],
                        "permission_policy": "allow_all",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("DEEPHEART_ACP_AGENTS_CONFIG", str(cfg))
    monkeypatch.setenv("DEEPHEART_CODER_TOOL", "acp:fixture-coder")
    monkeypatch.setenv("DEEPHEART_REVIEWER_TOOL", "acp:fixture-reviewer")
    monkeypatch.setenv("DEEPHEART_CODER_MODEL", "model-from-env")

    assert configured_role_protocol("coder") == "acp"
    assert configured_role_acp_agent("coder") == "fixture-coder"
    assert configured_role_protocol("reviewer") == "acp"
    assert configured_role_acp_agent("reviewer") == "fixture-reviewer"

    runner = ToolRunner.from_environment(state)
    runner.preflight()

    mem = MemoryStore(tmp_path / "memory.sqlite")
    principal = MemoryPrincipal("task-1", "coder", "space-1")

    coded = runner.code("implement [CODE]", workdir, inputs=inputs, rules=rules, memory=(mem, principal))
    assert coded.session_id is not None
    code_payload = json.loads(coded.summary)
    assert code_payload["model"] == "model-from-env"
    assert code_payload["edit_allowed"] is True
    assert len(code_payload["mcp_grants"]) == 1
    grant_info = code_payload["mcp_grants"][0]
    assert grant_info["exists"] is True
    # Grant file must be cleaned up after turn completion.
    assert not Path(grant_info["file"]).exists()

    resumed = runner.code("follow up", workdir, session_id=coded.session_id)
    assert resumed.session_id == coded.session_id
    assert json.loads(resumed.summary)["turns"] == 2

    # Even though fixture-reviewer profile sets allow_all, AcpCodingAdapter.review forces allow_read.
    reviewed = runner.review("[REVIEW]", workdir, inputs=inputs, rules=rules)
    assert reviewed.decision == "approve"
    assert reviewed.summary == "read=True, edit=False"

    reviewed_fenced = runner.review("[REVIEW_FENCED]", workdir, inputs=inputs, rules=rules)
    assert reviewed_fenced.decision == "approve"
    assert "read=True, edit=False" in reviewed_fenced.summary

    with pytest.raises(AcpExecutionError, match="valid decision"):
        runner.review("[INVALID_REVIEW]", workdir)

    assert isinstance(runner.acp_coder, AcpCodingAdapter)


def test_web_api_exposes_acp_status_without_secrets(tmp_path, monkeypatch):
    cfg = tmp_path / "acp.json"
    cfg.write_text(
        json.dumps(
            {
                "default_agent": "codex",
                "agents": [
                    {
                        "agent_id": "codex",
                        "name": "Codex ACP",
                        "command": [sys.executable, "-V"],
                        "env": {"OPENAI_API_KEY": "${WEB_ACP_SECRET}"},
                        "permission_policy": "allow_all",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("WEB_ACP_SECRET", "super-secret-web-token-999")
    monkeypatch.setenv("DEEPHEART_ACP_AGENTS_CONFIG", str(cfg))
    monkeypatch.setenv("DEEPHEART_CODER_TOOL", "acp:codex")
    monkeypatch.delenv("DEEPHEART_REVIEWER_TOOL", raising=False)

    app = create_app(tmp_path / "state")
    with TestClient(app) as client:
        health_res = client.get("/api/v1/health")
        assert health_res.status_code == 200
        health_acp = health_res.json()["acp"]
        assert health_acp["configured"] is True
        assert health_acp["coder_tool"] == "acp"
        assert health_acp["coder_acp_agent"] == "codex"
        assert health_acp["reviewer_tool"] == "codex"
        assert "super-secret-web-token-999" not in health_res.text

        agents_res = client.get("/api/v1/acp/agents")
        assert agents_res.status_code == 200
        agents_payload = agents_res.json()
        assert agents_payload["agents"][0]["agent_id"] == "codex"
        assert agents_payload["agents"][0]["available"] is True
        assert agents_payload["agents"][0]["source"] == "env"
        assert agents_payload["agents"][0]["editable"] is False
        assert "super-secret-web-token-999" not in agents_res.text


def test_acp_config_store_runner_precedence_and_web_crud(tmp_path, monkeypatch):
    agent_script = _write_fixture_agent(tmp_path)
    state = tmp_path / "state"
    runner_state = state / "runner"
    runner_state.mkdir(parents=True)
    assert acp_state_root(runner_state) == state.resolve()

    store = AcpConfigStore(state)
    store.upsert_agent(
        AcpAgentProfile(
            agent_id="ui-codex",
            name="UI Codex",
            command=(sys.executable, str(agent_script)),
            env={"FIXTURE_API_TOKEN": "top-secret-ui-123"},
            permission_policy="allow_all",
        ),
        set_default=True,
    )
    store.set_role_bindings(coder=RoleToolBinding(tool="acp", agent_id="ui-codex"))

    # Without env overrides, ToolRunner.from_environment(state / "runner") picks up UI binding.
    for var in ("DEEPHEART_CODER_TOOL", "DEEPHEART_REVIEWER_TOOL", "DEEPHEART_ACP_AGENTS_CONFIG", "DEEPHEART_ACP_CMD"):
        monkeypatch.delenv(var, raising=False)

    assert configured_role_protocol("coder", state_dir=runner_state) == "acp"
    assert configured_role_acp_agent("coder", state_dir=runner_state) == "ui-codex"

    runner = ToolRunner.from_environment(runner_state)
    workdir = tmp_path / "repo"
    workdir.mkdir()
    res = runner.code("from ui store", workdir)
    assert json.loads(res.summary)["token"] == "top-secret-ui-123"

    # Explicit environment variable still overrides UI binding cleanly.
    monkeypatch.setenv("DEEPHEART_CODER_TOOL", "claude")
    assert configured_role_protocol("coder", state_dir=runner_state) == "claude"
    monkeypatch.delenv("DEEPHEART_CODER_TOOL")

    # Deletion blocked while role references the agent.
    with pytest.raises(ValueError, match="currently bound"):
        store.delete_agent("ui-codex")

    # Exercise full Web API CRUD, secret preservation, probe, and unbind+delete.
    app = create_app(state)
    with TestClient(app) as client:
        # Update agent keeping secret via preserve_env_keys, without leaking secret value.
        upsert_res = client.post(
            "/api/v1/acp/agents",
            json={
                "agent_id": "ui-codex",
                "name": "UI Codex Updated",
                "command": [sys.executable, str(agent_script)],
                "env": {},
                "preserve_env_keys": ["FIXTURE_API_TOKEN"],
                "permission_policy": "allow_all",
                "set_default": True,
            },
        )
        assert upsert_res.status_code == 200
        assert "top-secret-ui-123" not in upsert_res.text
        agent_view = next(a for a in upsert_res.json()["agents"] if a["agent_id"] == "ui-codex")
        assert agent_view["name"] == "UI Codex Updated"
        assert agent_view["editable"] is True
        assert agent_view["env_keys"] == ["FIXTURE_API_TOKEN"]

        # Verify preserved secret still survives in backend store.
        assert dict(AcpConfigStore(state).load().agent_map()["ui-codex"].env)["FIXTURE_API_TOKEN"] == "top-secret-ui-123"

        probe_res = client.post("/api/v1/acp/agents/ui-codex/probe", json={})
        assert probe_res.status_code == 200
        assert probe_res.json()["ok"] is True

        # Deleting while bound returns 400/409 error cleanly.
        blocked_del = client.delete("/api/v1/acp/agents/ui-codex")
        assert blocked_del.status_code == 400

        # Unbind coder -> delete succeeds.
        bind_res = client.put(
            "/api/v1/acp/bindings",
            json={"coder": {"tool": "codex", "agent_id": None}},
        )
        assert bind_res.status_code == 200
        assert bind_res.json()["coder_tool"] == "codex"

        del_res = client.delete("/api/v1/acp/agents/ui-codex")
        assert del_res.status_code == 200
        assert del_res.json()["agents"] == []


def test_global_acp_one_agent_powers_all_bots_and_assistant_relay(tmp_path, monkeypatch):
    agent_script = _write_fixture_agent(tmp_path)
    state = tmp_path / "state"
    state.mkdir()

    for var in (
        "DEEPHEART_CODER_TOOL",
        "DEEPHEART_REVIEWER_TOOL",
        "DEEPHEART_ASSISTANT_TOOL",
        "DEEPHEART_DEFAULT_TOOL",
        "DEEPHEART_ACP_AGENTS_CONFIG",
        "DEEPHEART_ACP_CMD",
        "DEEPHEART_MODEL_API_KEY",
        "DEEPHEART_MODEL_BASE_URL",
        "DEEPHEART_ASSISTANT_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)

    store = AcpConfigStore(state)
    store.upsert_agent(
        AcpAgentProfile(
            agent_id="shared-acp",
            name="Shared Team ACP",
            command=(sys.executable, str(agent_script)),
            env={"FIXTURE_API_TOKEN": "shared-team-secret-777"},
            permission_policy="allow_all",
        ),
        set_default=True,
    )
    store.set_bindings(global_binding=GlobalAcpBinding(enabled=True, agent_id="shared-acp"))

    # Global binding covers coder, reviewer, analyst, and arbitrary custom bots.
    for bot_id in ("coder", "reviewer", "analyst", "researcher"):
        resolved = resolve_bot_execution(bot_id, state_dir=state)
        assert resolved.engine == "acp"
        assert resolved.agent_id == "shared-acp"
        assert resolved.source == "global"

    # Per-bot override takes precedence over global binding.
    store.set_bindings(bot_bindings={"analyst": BotExecutionBinding(mode="direct")})
    assert resolve_bot_execution("analyst", state_dir=state).engine == "direct"
    assert resolve_bot_execution("analyst", state_dir=state).source == "bot"
    assert resolve_bot_execution("researcher", state_dir=state).source == "global"

    # Deleting globally-bound agent is blocked until global binding is disabled.
    with pytest.raises(ValueError, match="global default"):
        store.delete_agent("shared-acp")

    # Restore analyst to inherit global ACP and register custom bot in RelayEngine's BotRegistry (relay.sqlite).
    store.set_bindings(bot_bindings={"analyst": BotExecutionBinding(mode="inherit")})
    engine = RelayEngine(state)
    engine._registry.register(
        BotCard(
            bot_id="researcher",
            name="Researcher",
            duty="Perform deep read-only investigation",
            system_prompt="Investigate thoroughly and return findings.",
        )
    )

    # Run real RelayEngine assistance WITHOUT assistant_model_factory or DEEPHEART_MODEL_API_KEY!
    report_handoff = engine.start_assistance("Please examine [ASSIST_HANDOFF]")
    assert report_handoff["status"] == "succeeded"
    assert [hop["role"] for hop in report_handoff["trace"]] == ["analyst", "researcher"]
    # Even though profile uses allow_all, AcpAssistantAdapter enforces allow_read (read=True, edit=False).
    assert "read=True, edit=False" in report_handoff["summary"]

    # Plain prose response fallback still succeeds cleanly.
    report_plain = engine.start_assistance("Simple question [ASSIST_PLAIN]")
    assert report_plain["status"] == "succeeded"
    assert "Plain ACP answer (read=True, edit=False)" in report_plain["summary"]

    # Unauthorized handoff target ('coder' from read-only assistant) is blocked fail-closed.
    report_bad = engine.start_assistance("Escalate [ASSIST_BAD_HANDOFF]")
    assert report_bad["status"] == "blocked"
    assert "unauthorized recipient" in report_bad["summary"]

    # Web API exposes global_binding and bot_bindings for all bots including custom 'researcher'.
    app = create_app(state)
    with TestClient(app) as client:
        status_res = client.get("/api/v1/acp/agents")
        assert status_res.status_code == 200
        payload = status_res.json()
        assert payload["global_binding"]["enabled"] is True
        assert payload["global_binding"]["effective_agent_id"] == "shared-acp"
        for bot_id in ("analyst", "coder", "reviewer", "researcher"):
            assert payload["bot_bindings"][bot_id]["effective_engine"] == "acp"
            assert payload["bot_bindings"][bot_id]["effective_agent_id"] == "shared-acp"
            assert payload["bot_bindings"][bot_id]["source"] == "global"
        assert "shared-team-secret-777" not in status_res.text

        # Set per-bot override for custom bot via PUT /api/v1/acp/bindings.
        upd = client.put(
            "/api/v1/acp/bindings",
            json={
                "global_binding": {"enabled": True, "agent_id": "shared-acp"},
                "bot_bindings": {"analyst": {"mode": "direct", "agent_id": None}},
            },
        )
        assert upd.status_code == 200
        assert upd.json()["bot_bindings"]["analyst"]["effective_engine"] == "direct"
        assert upd.json()["bot_bindings"]["researcher"]["effective_engine"] == "acp"

    # DEEPHEART_DEFAULT_TOOL env fallback applies to all bots cleanly.
    monkeypatch.setenv("DEEPHEART_DEFAULT_TOOL", "acp:shared-acp")
    assert resolve_bot_execution("analyst", state_dir=state).engine == "acp"
    assert resolve_bot_execution("analyst", state_dir=state).overridden_by_env is True


def test_acp_discovery_handshake_and_quick_setup_api(tmp_path, monkeypatch):
    # 1. Verify local discovery picks up executable binaries cleanly without running them.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    hermes_exe = fake_bin / "hermes-acp"
    hermes_exe.write_text("#!/bin/sh\necho never-run\n", encoding="utf-8")
    if os.name == "posix":
        hermes_exe.chmod(0o755)
    discovered = discover_acp_providers({"PATH": str(fake_bin), "HOME": str(tmp_path)})
    by_id = {item.provider_id: item for item in discovered}
    assert by_id["hermes"].detected is True
    assert by_id["hermes"].detection_mode == "native"
    assert Path(by_id["hermes"].recommended_command[0]).resolve() == hermes_exe.resolve()

    # 2. Verify real SDK initialize-only handshake probe.
    agent_script = _write_fixture_agent(tmp_path)
    profile = AcpAgentProfile(
        agent_id="handshake-acp",
        name="Handshake Fixture",
        command=(sys.executable, str(agent_script)),
    )
    handshake = SdkAcpClient(profile).probe_handshake(timeout_seconds=8.0)
    assert handshake["agent_name"] == "fixture-acp"
    assert handshake["agent_version"] == "1.2.3"
    assert handshake["load_session"] is True

    # 3. Verify GET /api/v1/acp/discover, POST /api/v1/acp/setup (one-stop all-bot bind),
    #    POST /api/v1/acp/agents/{id}/probe (handshake + structured missing_env), and selected bind.
    state = tmp_path / "state"
    state.mkdir()
    for var in ("DEEPHEART_CODER_TOOL", "DEEPHEART_REVIEWER_TOOL", "DEEPHEART_ASSISTANT_TOOL", "DEEPHEART_DEFAULT_TOOL"):
        monkeypatch.delenv(var, raising=False)
    app = create_app(state)
    with TestClient(app) as client:
        disc_res = client.get("/api/v1/acp/discover")
        assert disc_res.status_code == 200
        assert len(disc_res.json()["providers"]) >= 5

        setup_all = client.post(
            "/api/v1/acp/setup",
            json={
                "agent": {
                    "agent_id": "one-stop",
                    "name": "One-Stop ACP",
                    "command": [sys.executable, str(agent_script)],
                    "env": {"FIXTURE_API_TOKEN": "setup-secret-val-888"},
                    "permission_policy": "allow_all",
                },
                "bind_scope": "all",
                "reset_other_overrides": True,
                "verify_handshake": True,
            },
        )
        assert setup_all.status_code == 200
        body_all = setup_all.json()
        assert "setup-secret-val-888" not in setup_all.text
        assert body_all["probe"]["ok"] is True
        assert body_all["probe"]["handshake_checked"] is True
        assert body_all["probe"]["agent_name"] == "fixture-acp"
        assert body_all["status"]["global_binding"]["enabled"] is True
        assert body_all["status"]["global_binding"]["effective_agent_id"] == "one-stop"
        assert body_all["status"]["bot_bindings"]["analyst"]["effective_agent_id"] == "one-stop"
        assert body_all["status"]["bot_bindings"]["coder"]["effective_agent_id"] == "one-stop"
        assert body_all["status"]["bot_bindings"]["reviewer"]["effective_agent_id"] == "one-stop"

        # Register an agent referencing a missing env var -> probe reports structured missing_env.
        setup_missing = client.post(
            "/api/v1/acp/setup",
            json={
                "agent": {
                    "agent_id": "missing-env-agent",
                    "name": "Missing Env Agent",
                    "command": [sys.executable, str(agent_script)],
                    "env": {"OPENAI_API_KEY": "${DEFINITELY_MISSING_SETUP_VAR}"},
                },
                "bind_scope": "selected",
                "bot_ids": ["analyst"],
                "verify_handshake": True,
            },
        )
        assert setup_missing.status_code == 200
        probe_missing = setup_missing.json()["probe"]
        assert probe_missing["ok"] is False
        assert probe_missing["reason_code"] == "missing_env"
        assert probe_missing["missing_env_var"] == "DEFINITELY_MISSING_SETUP_VAR"
        assert setup_missing.json()["status"]["bot_bindings"]["analyst"]["effective_agent_id"] == "missing-env-agent"
        assert setup_missing.json()["status"]["bot_bindings"]["coder"]["effective_agent_id"] == "one-stop"

        # Handshake probe endpoint directly.
        handshake_res = client.post("/api/v1/acp/agents/one-stop/probe", json={"handshake": True})
        assert handshake_res.status_code == 200
        assert handshake_res.json()["ok"] is True
        assert handshake_res.json()["agent_version"] == "1.2.3"


_OAUTH_AGENT_SCRIPT = textwrap.dedent(
    """
    from __future__ import annotations

    import os
    import sys
    from pathlib import Path

    if "--login" in sys.argv:
        sys.stdout.write(
            "Open this link in a browser to log in with Google:\\n\\n"
            "  https://accounts.example.test/o/oauth2/auth?state=deepheart-test-123\\n\\n"
            "Then paste the authorization code, or the full URL of the page you land on, and press Enter:\\n"
        )
        sys.stdout.flush()
        code = sys.stdin.readline().strip()
        marker = Path(os.environ["OAUTH_MARKER_FILE"])
        if code == "cancel-fail":
            sys.stderr.write("Authorization rejected by server\\n")
            sys.stderr.flush()
            raise SystemExit(1)
        marker.write_text("authorized", encoding="utf-8")
        raise SystemExit(0)

    from acp import Agent, PROTOCOL_VERSION, RequestError, run_agent
    from acp.schema import (
        AgentAuthCapabilities,
        AgentCapabilities,
        AuthMethodAgent,
        AuthenticateResponse,
        Implementation,
        InitializeResponse,
        LogoutCapabilities,
        LogoutResponse,
        NewSessionResponse,
        TerminalAuthMethod,
    )
    import asyncio


    class OAuthAcpAgent(Agent):
        def _marker(self) -> Path:
            return Path(os.environ["OAUTH_MARKER_FILE"])

        async def initialize(self, protocol_version: int, client_capabilities=None, client_info=None, **kwargs):
            return InitializeResponse(
                protocol_version=min(protocol_version, PROTOCOL_VERSION),
                agent_capabilities=AgentCapabilities(
                    load_session=True,
                    auth=AgentAuthCapabilities(logout=LogoutCapabilities()),
                ),
                auth_methods=[
                    AuthMethodAgent(id="oauth-personal", name="Log in with Google", description="Google OAuth"),
                    AuthMethodAgent(id="gemini-api-key", name="Gemini API key", description="API key"),
                    TerminalAuthMethod(
                        id="terminal-login",
                        name="Log in from the terminal",
                        description="Paste callback code or URL",
                        args=["--login"],
                    ),
                ],
                agent_info=Implementation(name="oauth-fixture-acp", version="2.0.1"),
            )

        async def authenticate(self, method_id: str, **kwargs):
            if method_id == "oauth-personal" and self._marker().is_file():
                return AuthenticateResponse()
            raise RequestError.auth_required({"reason": "Not authenticated"})

        async def new_session(self, cwd: str, **kwargs):
            if not self._marker().is_file():
                raise RequestError.auth_required({"reason": "Authentication required"})
            return NewSessionResponse(session_id="oauth-sess-1")

        async def logout(self, **kwargs):
            if self._marker().is_file():
                self._marker().unlink()
            return LogoutResponse()


    asyncio.run(run_agent(OAuthAcpAgent()))
    """
).lstrip()


def test_acp_auth_method_parsing_grant_store_and_wsl_path_translation(tmp_path, monkeypatch):
    from acp.schema import InitializeResponse

    # 1. InitializeResponse union trap: entries without "type"/"args" must parse as kind="agent".
    raw_init = InitializeResponse.model_validate(
        {
            "protocolVersion": 1,
            "authMethods": [
                {"id": "oauth-personal", "name": "Log in with Google", "description": "Google OAuth"},
                {"id": "gemini-api-key", "name": "Gemini API key", "_meta": {"api-key": {"provider": "google"}}},
                {"id": "terminal-login", "name": "Terminal Login", "type": "terminal", "args": ["--login"]},
            ],
        }
    )
    specs_wsl = _parse_sdk_auth_methods(raw_init.auth_methods, prefer_terminal=True)
    by_id = {s.id: s for s in specs_wsl}
    assert by_id["oauth-personal"].kind == "agent"
    assert by_id["oauth-personal"].is_api_key is False
    assert by_id["gemini-api-key"].kind == "agent"
    assert by_id["gemini-api-key"].is_api_key is True
    assert by_id["terminal-login"].kind == "terminal"
    assert by_id["terminal-login"].args == ("--login",)
    assert by_id["terminal-login"].recommended is True
    assert by_id["oauth-personal"].recommended is False

    specs_non_wsl = _parse_sdk_auth_methods(raw_init.auth_methods, prefer_terminal=False)
    assert next(s for s in specs_non_wsl if s.id == "oauth-personal").recommended is True

    # 2. Grant issuance & AcpConfigStore persistence round-trip.
    state = tmp_path / "state"
    store = AcpConfigStore(state)
    grant = AcpAuthorizationGrant.issue(
        agent_id="agy",
        executable="/mnt/c/Users/fdl/AppData/Local/agy/bin/agy.exe",
        auth_method_id="terminal-login",
        auth_method_name="Log in from the terminal",
        agent_name="Antigravity ACP Server",
        agent_version="1.5.9",
    )
    assert grant.credential_id.startswith("acpcred_")
    store.upsert_agent(
        AcpAgentProfile(
            agent_id="agy",
            name="Antigravity",
            command=(sys.executable, "-V"),
            permission_policy="allow_all",
        )
    )
    assert store.load().agent_map()["agy"].authorization is None
    store.set_authorization("agy", grant)
    loaded_grant = store.load().agent_map()["agy"].authorization
    assert loaded_grant is not None
    assert loaded_grant.credential_id == grant.credential_id
    assert loaded_grant.status == "authorized"

    # 3. WSL interop path translation via wslpath.
    monkeypatch.setattr("deepheart.runtime.acp.sdk_client._is_wsl", lambda: True)

    class _FakeCompleted:
        returncode = 0
        stdout = "C:\\Windows\\Temp\n"

    monkeypatch.setattr("deepheart.runtime.acp.sdk_client.subprocess.run", lambda *a, **kw: _FakeCompleted())
    assert _acp_wire_path(tmp_path, "/mnt/c/Users/fdl/AppData/Local/agy/bin/agy.exe") == "C:\\Windows\\Temp"
    assert _acp_wire_path(tmp_path, "/usr/bin/codex-acp") == str(tmp_path.resolve())


def test_acp_oauth_terminal_auth_manager_and_web_api_flow(tmp_path, monkeypatch):
    oauth_script = tmp_path / "oauth_agent.py"
    oauth_script.write_text(_OAUTH_AGENT_SCRIPT, encoding="utf-8")
    marker = tmp_path / "oauth.authorized"
    monkeypatch.setenv("OAUTH_MARKER_FILE", str(marker))
    for var in ("DEEPHEART_CODER_TOOL", "DEEPHEART_REVIEWER_TOOL", "DEEPHEART_ASSISTANT_TOOL", "DEEPHEART_DEFAULT_TOOL"):
        monkeypatch.delenv(var, raising=False)

    # First exercise SdkAcpClient.probe_readiness directly before & after login.
    profile = AcpAgentProfile(
        agent_id="oauth-agy",
        name="OAuth Fixture AGY",
        command=(sys.executable, str(oauth_script)),
        passthrough_env=("OAUTH_MARKER_FILE",),
        permission_policy="allow_all",
    )
    readiness_before = SdkAcpClient(profile).probe_readiness(timeout_seconds=10.0, check_session=True)
    assert readiness_before["authenticated"] is False
    assert readiness_before["auth_required"] is True
    assert any(m.id == "terminal-login" and not m.is_api_key for m in readiness_before["auth_methods"])

    state = tmp_path / "state"
    state.mkdir()
    app = create_app(state)
    submitted_secret_code = "secret-oauth-callback-code-999"

    # Seed legacy broken profile with missing env ref and verify authorize auto-strips broken env!
    AcpConfigStore(state).upsert_agent(
        AcpAgentProfile(
            agent_id="oauth-agy",
            name="Legacy Broken AGY",
            command=(sys.executable, str(oauth_script)),
            env={"GEMINI_API_KEY": "${DEFINITELY_MISSING_LEGACY_VAR}"},
            passthrough_env=("OAUTH_MARKER_FILE",),
            permission_policy="allow_all",
        )
    )

    with TestClient(app) as client:
        # Probe existing broken profile -> reports structured missing_env.
        probe_legacy = client.post("/api/v1/acp/agents/oauth-agy/probe", json={"handshake": True})
        assert probe_legacy.status_code == 200
        assert probe_legacy.json()["reason_code"] == "missing_env"

        # Inspect strips stale broken placeholder env and checks live ACP auth_methods.
        inspect_res = client.post("/api/v1/acp/inspect", json={"agent_id": "oauth-agy"})
        assert inspect_res.status_code == 200
        inspect_body = inspect_res.json()
        assert inspect_body["executable_ok"] is True
        assert inspect_body["handshake_ok"] is True
        assert inspect_body["authenticated"] is False
        assert inspect_body["auth_required"] is True
        assert inspect_body["agent_name"] == "oauth-fixture-acp"
        assert {m["id"] for m in inspect_body["auth_methods"]} >= {"oauth-personal", "terminal-login"}

        # Start interactive terminal OAuth session.
        start_res = client.post(
            "/api/v1/acp/auth/sessions",
            json={
                "agent_id": "oauth-agy",
                "name": "OAuth Fixture AGY",
                "command": [sys.executable, str(oauth_script)],
                "method_id": "terminal-login",
                "bind_scope": "all",
                "reset_other_overrides": True,
            },
        )
        assert start_res.status_code == 200
        sess_id = start_res.json()["session_id"]

        # Wait until auth_url and awaiting_input surface.
        deadline = time.monotonic() + 8.0
        session_snap = start_res.json()
        while time.monotonic() < deadline and not (
            session_snap.get("auth_url") and session_snap.get("awaiting_input")
        ):
            time.sleep(0.05)
            session_snap = client.get(f"/api/v1/acp/auth/sessions/{sess_id}").json()

        assert session_snap["auth_url"] == "https://accounts.example.test/o/oauth2/auth?state=deepheart-test-123"
        assert session_snap["awaiting_input"] is True

        # Submit authorization code -> exchanged out-of-band, never logged or saved!
        sub_res = client.post(
            f"/api/v1/acp/auth/sessions/{sess_id}/input",
            json={"value": submitted_secret_code},
        )
        assert sub_res.status_code == 200
        assert submitted_secret_code not in sub_res.text

        # Poll until completed & credential grant registered.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and session_snap["state"] not in {"completed", "failed", "canceled"}:
            time.sleep(0.08)
            session_snap = client.get(f"/api/v1/acp/auth/sessions/{sess_id}").json()

        assert session_snap["state"] == "completed", session_snap
        assert submitted_secret_code not in json.dumps(session_snap)
        grant = session_snap["grant"]
        assert grant is not None
        assert grant["credential_id"].startswith("acpcred_")
        assert grant["auth_method_id"] == "terminal-login"
        assert grant["agent_name"] == "oauth-fixture-acp"

        # Verify persisted config has clean env (broken placeholder removed), grant registered, and all bots bound.
        assert submitted_secret_code not in (state / "acp_config.json").read_text(encoding="utf-8")
        agents_status = client.get("/api/v1/acp/agents").json()
        agent_entry = next(a for a in agents_status["agents"] if a["agent_id"] == "oauth-agy")
        assert agent_entry["authorized"] is True
        assert agent_entry["has_broken_env"] is False
        assert agent_entry["env_keys"] == []
        assert agent_entry["authorization"]["credential_id"] == grant["credential_id"]
        assert agents_status["global_binding"]["enabled"] is True
        assert agents_status["global_binding"]["effective_agent_id"] == "oauth-agy"
        for bot_id in ("analyst", "coder", "reviewer"):
            assert agents_status["bot_bindings"][bot_id]["effective_engine"] == "acp"
            assert agents_status["bot_bindings"][bot_id]["effective_agent_id"] == "oauth-agy"

        # Probe after auth reports authenticated & ready!
        probe_after = client.post("/api/v1/acp/agents/oauth-agy/probe", json={"handshake": True}).json()
        assert probe_after["ok"] is True
        assert probe_after["authenticated"] is True
        assert probe_after["reason_code"] == "ok"

        # Revoke clears authorization + triggers logout -> inspect reports auth_required again!
        revoked = client.post("/api/v1/acp/agents/oauth-agy/revoke", json={})
        assert revoked.status_code == 200
        revoked_entry = next(a for a in revoked.json()["agents"] if a["agent_id"] == "oauth-agy")
        assert revoked_entry["authorized"] is False
        assert revoked_entry["authorization"] is None

        # Start already-authorized fast-path: mark file present and start without method_id.
        marker.write_text("authorized", encoding="utf-8")
        fast_res = client.post(
            "/api/v1/acp/auth/sessions",
            json={"agent_id": "oauth-agy", "bind_scope": "all"},
        )
        assert fast_res.status_code == 200
        fast_body = fast_res.json()
        assert fast_body["state"] == "completed"
        assert fast_body["method_kind"] == "local"
        assert fast_body["grant"]["credential_id"].startswith("acpcred_")

        # Clean revoke and verify cancel on an active session does not leak subprocesses.
        client.post("/api/v1/acp/agents/oauth-agy/revoke", json={})
        cancel_start = client.post(
            "/api/v1/acp/auth/sessions",
            json={"agent_id": "oauth-agy", "method_id": "terminal-login", "force_reauth": True},
        )
        assert cancel_start.status_code == 200
        cancel_sid = cancel_start.json()["session_id"]
        time.sleep(0.15)
        canceled_res = client.delete(f"/api/v1/acp/auth/sessions/{cancel_sid}")
        assert canceled_res.status_code == 200
        assert canceled_res.json()["state"] == "canceled"


def test_acp_process_pool_reuses_stateless_process_and_evicts_on_failure(tmp_path, monkeypatch):
    from deepheart.capabilities.assistant.acp_adapter import AcpAssistantAdapter
    from deepheart.bots.registry import BotCard
    from deepheart.runtime.acp import AcpTurnTimeout, close_acp_process_pool
    from deepheart.runtime.storage.store import ArtifactStore

    agent_script = _write_fixture_agent(tmp_path)
    monkeypatch.setenv("DEEPHEART_ACP_POOL", "1")
    close_acp_process_pool()
    try:
        profile = AcpAgentProfile(
            agent_id="pooled-fixture",
            name="Pooled Fixture ACP",
            command=(sys.executable, str(agent_script)),
            permission_policy="allow_read",
            timeout_seconds=10.0,
        )
        client = SdkAcpClient(profile)

        turn1_dir = tmp_path / "turn1"
        turn1_dir.mkdir()
        r1 = client.run_turn(
            AcpSessionRequest(cwd=turn1_dir, prompt="first [PERMS]"),
            permission_handler=StaticPermissionPolicy("deny_all"),
        )
        p1 = json.loads(r1.text)
        # Remove turn1's ephemeral cwd before turn2 to confirm the OS process cwd is independent.
        import shutil
        shutil.rmtree(turn1_dir)

        turn2_dir = tmp_path / "turn2"
        turn2_dir.mkdir()
        r2 = client.run_turn(
            AcpSessionRequest(cwd=turn2_dir, prompt="second [PERMS]"),
            permission_handler=StaticPermissionPolicy("allow_all"),
        )
        p2 = json.loads(r2.text)
        assert p1["pid"] == p2["pid"]
        assert p1["read_allowed"] is False and p1["edit_allowed"] is False
        assert p2["read_allowed"] is True and p2["edit_allowed"] is True
        assert "first" not in r2.text

        # A timeout evicts the process from the pool so the subsequent turn spawns a new PID.
        with pytest.raises(AcpTurnTimeout):
            client.run_turn(AcpSessionRequest(cwd=turn2_dir, prompt="[SLEEP]", timeout_seconds=0.25))

        turn3_dir = tmp_path / "turn3"
        turn3_dir.mkdir()
        r3 = client.run_turn(AcpSessionRequest(cwd=turn3_dir, prompt="third"))
        p3 = json.loads(r3.text)
        assert p3["pid"] != p2["pid"]

        # Verify AcpAssistantAdapter.assist forwards reasoning_effort to ACP.
        adapter = AcpAssistantAdapter(client, state_dir=tmp_path)
        decision = adapter.assist(
            card=BotCard(bot_id="analyst", name="Analyst", duty="Answer", system_prompt="Be concise."),
            task_id="t-effort",
            prompt="hello",
            artifact_ids=(),
            artifacts=ArtifactStore(tmp_path / "artifacts.sqlite"),
            reasoning_effort="low",
        )
        assert decision.kind == "finish"
        assert json.loads(decision.summary)["effort"] == "low"
    finally:
        close_acp_process_pool()


def test_acp_quota_detection_and_structured_reply_fast_fail():
    from types import SimpleNamespace
    from deepheart.capabilities.acp_shared import detect_acp_quota_message, extract_json_object
    from deepheart.capabilities.assistant.acp_adapter import AcpAssistantAdapter
    from deepheart.runtime.acp import AcpQuotaError, AcpTurnResult

    quota_raw = "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h41m46s."
    msg = detect_acp_quota_message(quota_raw)
    assert msg is not None
    assert "模型额度已用尽" in msg and "1h41m46s" in msg

    # Valid JSON discussing quota must NOT false-trigger
    assert detect_acp_quota_message('{"summary": "quota exceeded discussion"}') is None
    assert extract_json_object('{"summary": "quota exceeded discussion"}')["summary"] == "quota exceeded discussion"

    # Quota text raises AcpQuotaError
    with pytest.raises(AcpQuotaError, match="模型额度已用尽"):
        extract_json_object(quota_raw)

    # Non-quota plain text includes compact preview
    with pytest.raises(ValueError, match="preview: Sorry, I cannot help"):
        extract_json_object("Sorry, I cannot help with that request.")

    # AcpAssistantAdapter.structured_reply fails fast on first attempt WITHOUT retrying
    calls = {"n": 0}

    class QuotaClient:
        profile = SimpleNamespace(timeout_seconds=30.0)

        def preflight(self):
            return None

        def run_turn(self, *_a, **_kw):
            calls["n"] += 1
            return AcpTurnResult(session_id="s-1", stop_reason="end_turn", text=quota_raw)

    adapter = AcpAssistantAdapter(QuotaClient())
    with pytest.raises(AcpQuotaError, match="1h41m46s"):
        adapter.structured_reply("sys", "prompt")
    assert calls["n"] == 1


def test_acp_pool_invalidates_idle_process_when_authorization_changes(tmp_path, monkeypatch):
    from deepheart.runtime.acp import (
        AcpAuthorizationGrant,
        close_acp_process_pool,
        invalidate_acp_process_pool,
    )

    agent_script = _write_fixture_agent(tmp_path)
    monkeypatch.setenv("DEEPHEART_ACP_POOL", "1")
    close_acp_process_pool()
    try:
        grant1 = AcpAuthorizationGrant.issue(
            agent_id="pooled-auth-switch",
            executable=sys.executable,
            auth_method_id="terminal-login",
            auth_method_name="Terminal Login",
        )
        time.sleep(0.01)
        grant2 = AcpAuthorizationGrant.issue(
            agent_id="pooled-auth-switch",
            executable=sys.executable,
            auth_method_id="terminal-login",
            auth_method_name="Terminal Login",
        )
        p1 = AcpAgentProfile(
            agent_id="pooled-auth-switch",
            name="Pooled Auth Switch",
            command=(sys.executable, str(agent_script)),
            permission_policy="allow_all",
            timeout_seconds=10.0,
            authorization=grant1,
        )
        p2 = AcpAgentProfile(
            agent_id="pooled-auth-switch",
            name="Pooled Auth Switch",
            command=(sys.executable, str(agent_script)),
            permission_policy="allow_all",
            timeout_seconds=10.0,
            authorization=grant2,
        )

        cwd = tmp_path / "work"
        cwd.mkdir()
        r1 = SdkAcpClient(p1).run_turn(AcpSessionRequest(cwd=cwd, prompt="t1"))
        r2 = SdkAcpClient(p1).run_turn(AcpSessionRequest(cwd=cwd, prompt="t2"))
        pid1 = json.loads(r1.text)["pid"]
        assert json.loads(r2.text)["pid"] == pid1

        r3 = SdkAcpClient(p2).run_turn(AcpSessionRequest(cwd=cwd, prompt="t3"))
        pid2 = json.loads(r3.text)["pid"]
        assert pid2 != pid1

        invalidate_acp_process_pool("pooled-auth-switch")
        r4 = SdkAcpClient(p2).run_turn(AcpSessionRequest(cwd=cwd, prompt="t4"))
        pid3 = json.loads(r4.text)["pid"]
        assert pid3 != pid2
    finally:
        close_acp_process_pool()


def test_acp_pool_discards_and_retries_fresh_process_on_stale_quota_error(tmp_path, monkeypatch):
    from deepheart.runtime.acp import close_acp_process_pool, detect_acp_quota_message
    from deepheart.runtime.acp.sdk_client import _ACP_POOL

    count_file = tmp_path / "spawn_count.txt"
    quota_agent = tmp_path / "quota_pool_agent.py"
    quota_agent.write_text(
        f"""
import asyncio, json, os
from pathlib import Path
from acp import Agent, PROTOCOL_VERSION, run_agent
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    Implementation,
    InitializeResponse,
    NewSessionResponse,
    PromptResponse,
    TextContentBlock,
)

COUNT_FILE = Path({str(count_file)!r})

class QuotaSwitchingAgent(Agent):
    def __init__(self):
        existing = int(COUNT_FILE.read_text()) if COUNT_FILE.exists() else 0
        self.spawn_no = existing + 1
        COUNT_FILE.write_text(str(self.spawn_no))
        self.turns = 0

    async def initialize(self, protocol_version, **kwargs):
        return InitializeResponse(
            protocol_version=min(protocol_version, PROTOCOL_VERSION),
            agent_capabilities=AgentCapabilities(load_session=True),
            agent_info=Implementation(name="quota-switch-acp", version="1.0"),
        )

    async def new_session(self, cwd, **kwargs):
        return NewSessionResponse(session_id=f"s-{{self.spawn_no}}-{{self.turns}}")

    async def prompt(self, prompt, session_id, **kwargs):
        self.turns += 1
        text_in = "\\n".join(getattr(b, "text", "") for b in prompt)
        if "[ALWAYS_QUOTA]" in text_in or (self.spawn_no == 1 and self.turns >= 2):
            reply = "⚠ Individual quota reached. Resets in 2h23m17s."
        else:
            reply = json.dumps({{"ok": True, "spawn": self.spawn_no, "pid": os.getpid()}})
        await self._conn.session_update(
            session_id=session_id,
            update=AgentMessageChunk(session_update="agent_message_chunk", content=TextContentBlock(type="text", text=reply)),
        )
        return PromptResponse(stop_reason="end_turn")

    def on_connect(self, conn):
        self._conn = conn

asyncio.run(run_agent(QuotaSwitchingAgent()))
""".lstrip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DEEPHEART_ACP_POOL", "1")
    close_acp_process_pool()
    try:
        profile = AcpAgentProfile(
            agent_id="quota-retry-agent",
            name="Quota Retry Agent",
            command=(sys.executable, str(quota_agent)),
            permission_policy="allow_all",
            timeout_seconds=10.0,
        )
        client = SdkAcpClient(profile)
        cwd = tmp_path / "cwd"
        cwd.mkdir()

        # Turn 1 spawns process #1 and pools it cleanly
        r1 = client.run_turn(AcpSessionRequest(cwd=cwd, prompt="turn 1"))
        d1 = json.loads(r1.text)
        assert d1["spawn"] == 1

        # Turn 2 reuses stale process #1 -> gets quota error -> transparently evicts #1 & retries on fresh process #2!
        r2 = client.run_turn(AcpSessionRequest(cwd=cwd, prompt="turn 2"))
        d2 = json.loads(r2.text)
        assert d2["ok"] is True
        assert d2["spawn"] == 2
        assert d2["pid"] != d1["pid"]

        # When upstream itself still has no quota on fresh process, returns quota notice and leaves no idle entry
        r3 = client.run_turn(AcpSessionRequest(cwd=cwd, prompt="[ALWAYS_QUOTA]"))
        assert detect_acp_quota_message(r3.text) is not None
        assert len(_ACP_POOL._idle) == 0
    finally:
        close_acp_process_pool()


def test_pinned_acp_session_reuses_single_session_and_resets_on_error(tmp_path, monkeypatch):
    from deepheart.capabilities.assistant.acp_adapter import AcpAssistantAdapter
    from deepheart.runtime.acp import AcpError, close_acp_process_pool

    sessions_file = tmp_path / "sessions.log"
    agent_script = tmp_path / "pinned_agent.py"
    agent_script.write_text(
        f"""
import asyncio, json, os
from pathlib import Path
from acp import Agent, PROTOCOL_VERSION, run_agent
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    Implementation,
    InitializeResponse,
    NewSessionResponse,
    PromptResponse,
    TextContentBlock,
    Usage,
)

SESS_LOG = Path({str(sessions_file)!r})

class StatefulSessionAgent(Agent):
    def __init__(self):
        self.sess_counter = 0
        self.history = {{}}

    async def initialize(self, protocol_version, **kwargs):
        return InitializeResponse(
            protocol_version=min(protocol_version, PROTOCOL_VERSION),
            agent_capabilities=AgentCapabilities(load_session=True),
            agent_info=Implementation(name="pinned-acp", version="1.0"),
        )

    async def new_session(self, cwd, **kwargs):
        self.sess_counter += 1
        sid = f"pid-{{os.getpid()}}-sess-{{self.sess_counter}}"
        self.history[sid] = []
        with SESS_LOG.open("a", encoding="utf-8") as fh:
            fh.write(sid + "\\n")
        return NewSessionResponse(session_id=sid)

    async def prompt(self, prompt, session_id, **kwargs):
        text_in = "\\n".join(getattr(b, "text", "") for b in prompt)
        self.history[session_id].append(text_in)
        if "[TRIGGER_MALFORMED_THEN_RECOVER]" in text_in and len(self.history[session_id]) == 1:
            reply = "not valid json"
        elif "[FAIL_TURN]" in text_in:
            reply = json.dumps({{"ok": False}})
            await self._conn.session_update(
                session_id=session_id,
                update=AgentMessageChunk(session_update="agent_message_chunk", content=TextContentBlock(type="text", text=reply)),
            )
            return PromptResponse(stop_reason="refusal")
        else:
            reply = json.dumps({{
                "session_id": session_id,
                "turns_in_session": len(self.history[session_id]),
                "saw_controller_rules": "Controller rules for this turn:" in text_in,
            }})
        await self._conn.session_update(
            session_id=session_id,
            update=AgentMessageChunk(session_update="agent_message_chunk", content=TextContentBlock(type="text", text=reply)),
        )
        return PromptResponse(
            stop_reason="end_turn",
            usage=Usage(input_tokens=42, output_tokens=11, total_tokens=53),
        )

    def on_connect(self, conn):
        self._conn = conn

asyncio.run(run_agent(StatefulSessionAgent()))
""".lstrip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DEEPHEART_ACP_POOL", "1")
    close_acp_process_pool()
    try:
        profile = AcpAgentProfile(
            agent_id="pinned-agent",
            name="Pinned Agent",
            command=(sys.executable, str(agent_script)),
            permission_policy="allow_all",
            timeout_seconds=10.0,
        )
        client = SdkAcpClient(profile)
        adapter = AcpAssistantAdapter(client)

        with adapter.open_structured_session(max_turns=5) as pinned:
            assert pinned is not None and not pinned.has_active_session
            r1 = adapter.structured_reply("SYS_RULES", "turn 1 full", pinned_session=pinned)
            sid1 = r1["session_id"]
            assert r1["turns_in_session"] == 1
            assert r1["saw_controller_rules"] is True
            assert adapter.last_turn_meta["session_reused"] is False
            assert adapter.last_turn_meta["usage"]["total_tokens"] == 53
            assert pinned.has_active_session is True

            # Turn 2 reuses same session without creating new session or resending system_context
            r2 = adapter.structured_reply("SYS_RULES", "turn 2 delta", pinned_session=pinned)
            assert r2["session_id"] == sid1
            assert r2["turns_in_session"] == 2
            assert r2["saw_controller_rules"] is False
            assert adapter.last_turn_meta["session_reused"] is True

            # Non-end_turn resets session cleanly
            try:
                adapter.structured_reply("SYS_RULES", "[FAIL_TURN]", pinned_session=pinned)
                assert False, "expected AcpError"
            except AcpError:
                pass
            assert pinned.has_active_session is False

            # Next call after error cleanly opens a new session
            r3 = adapter.structured_reply("SYS_RULES", "turn 3 recovered", pinned_session=pinned)
            assert r3["session_id"] != sid1
            assert r3["turns_in_session"] == 1
            assert r3["saw_controller_rules"] is True

        sess_lines = sessions_file.read_text(encoding="utf-8").splitlines()
        assert len(sess_lines) == 2
        assert sess_lines[0] == sid1 and sess_lines[1] == r3["session_id"]
    finally:
        close_acp_process_pool()


