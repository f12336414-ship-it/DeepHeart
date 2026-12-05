"""Pydantic request schemas for the local DeepHeart Web API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DiscoverCapabilityRequest(_StrictModel):
    service: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,47}$")
    requires: Literal["guidance", "read", "write"]


class CapabilityStateRequest(_StrictModel):
    version: str = Field(min_length=1, max_length=128)
    generation: int = Field(ge=0, strict=True)
    status: Literal["registered", "disabled"]


class CapabilityGrantRequest(_StrictModel):
    version: str = Field(min_length=1, max_length=128)
    generation: int = Field(ge=0, strict=True)
    bot_id: str = Field(min_length=1, max_length=64)
    binding: str = Field(min_length=1, max_length=128)
    enabled: bool = Field(strict=True)


class UiProfilePatch(_StrictModel):
    shape: str | None = None
    color: str | None = None
    primary: bool | None = None


class CreateBotRequest(_StrictModel):
    bot_id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    duty: str = Field(min_length=1, max_length=500)
    system_prompt: str | None = Field(default=None, max_length=20_000)
    tools: list[str] = Field(default_factory=list)
    permissions: list[str] = Field(default_factory=list)
    model_tier: Literal["fast", "workhorse", "reasoning", "vision"] | None = None
    shape: str | None = None
    color: str | None = None
    primary: bool = False


class ProposeVersionRequest(_StrictModel):
    system_prompt: str = Field(min_length=1, max_length=20_000)
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    duty: str | None = Field(default=None, min_length=1, max_length=500)
    model_tier: Literal["fast", "workhorse", "reasoning", "vision"] | None = None
    promote_immediately: bool = False
    evidence: str = ""


class VersionActionRequest(_StrictModel):
    expected_version: int = Field(ge=1)
    evidence: str = Field(min_length=1, max_length=500)


class ImportRecipeRequest(_StrictModel):
    recipe: dict[str, Any]
    bot_id: str | None = None


class CommunityPackageRequest(_StrictModel):
    bot_id: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1)
    public_prompt: str = Field(min_length=1, max_length=20_000)
    skills: list[str] = Field(default_factory=list, max_length=20)
    dependencies: dict[str, str] = Field(default_factory=dict, max_length=32)


class CommunityFileRequest(_StrictModel):
    package: dict[str, Any]


class CommunityTicketRequest(_StrictModel):
    ticket: str = Field(min_length=1, max_length=2048)


class CommunityInstallRequest(CommunityTicketRequest):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ApproveImportRequest(_StrictModel):
    sha256: str = Field(min_length=64, max_length=64)
    reviewer: str = Field(min_length=1, max_length=160)
    evidence: str = Field(min_length=1, max_length=500)


class SubmitReadonlyRequest(_StrictModel):
    conversation_id: str | None = Field(default=None, pattern=r"^[a-f0-9-]{36}$")
    request: str = Field(min_length=1, max_length=20_000)
    bot_id: str | None = Field(default=None, min_length=1, max_length=64)
    inputs: list[str] = Field(default_factory=list)
    documents: str | None = None
    memory_repo: str | None = None
    task_id: str | None = None
    max_hops: int = Field(default=6, ge=1, le=24)
    priority: int = Field(default=1, ge=0, le=3)
    model_overrides: dict[str, str] | None = None


class SubmitCodingRequest(_StrictModel):
    repo: str = Field(min_length=1)
    request: str = Field(min_length=1, max_length=20_000)
    test_command: list[str] = Field(min_length=1)
    task_id: str | None = None
    max_hops: int = Field(default=6, ge=1, le=24)
    priority: int = Field(default=1, ge=0, le=3)
    follow_up: str | None = None
    publish_remote: str | None = None
    publish_branch: str | None = None
    require_publish_approval: bool = False
    model_overrides: dict[str, str] | None = None


class SubmitBrowserRequest(_StrictModel):
    request: str = Field(min_length=1, max_length=20_000)
    url: str | None = None
    attended: bool = False
    login_only: bool = False
    chat_check: bool = False
    allow_loopback: bool = False
    task_id: str | None = None
    max_hops: int = Field(default=6, ge=1, le=24)
    priority: int = Field(default=1, ge=0, le=3)
    model_overrides: dict[str, str] | None = None


class SteerTaskRequest(_StrictModel):
    instruction: str = Field(min_length=1, max_length=8000)
    operation_id: str | None = None
    expected_version: int | None = None


class CancelTaskRequest(_StrictModel):
    operation_id: str | None = None
    expected_version: int | None = None


class ResumeTaskRequest(_StrictModel):
    pause_version: int | None = Field(default=None, ge=0)
    clarification: str | None = Field(default=None, min_length=1, max_length=2000)


class ApproveTaskRequest(_StrictModel):
    pause_version: int = Field(ge=0)
    action_sha256: str = Field(min_length=64, max_length=64)
    use_once: bool = Field(default=False, strict=True)


class BrowserContinueRequest(_StrictModel):
    pause_version: int = Field(ge=0)
    browser_version: int = Field(ge=0)
    fields: dict[str, str] | None = None
    skip_interaction: bool = False


class PublishTaskRequest(_StrictModel):
    remote: str = Field(min_length=1, max_length=2000)
    branch: str = Field(min_length=1, max_length=256)


class CreateRuleRequest(_StrictModel):
    key: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=8000)
    verifier: str = Field(min_length=1, max_length=160)
    source_ref: str = Field(min_length=1, max_length=500)
    scope: Literal["global", "space", "bot"] = "global"
    repo: str | None = None
    bot_id: str | None = None
    supersedes: int | None = None


class ConfirmCandidateRequest(_StrictModel):
    verifier: str = Field(min_length=1, max_length=160)
    evidence: str = Field(min_length=1, max_length=500)
    supersedes: int | None = None


class RejectCandidateRequest(_StrictModel):
    reviewer: str = Field(min_length=1, max_length=160)
    reason: str = Field(default="", max_length=500)


class GcRequest(_StrictModel):
    retention_seconds: float = Field(default=30 * 86400, ge=0)


class UpsertAcpAgentRequest(_StrictModel):
    agent_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    command: list[str] = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    preserve_env_keys: list[str] = Field(default_factory=list)
    passthrough_env: list[str] = Field(default_factory=list)
    auth_method: str | None = None
    mode: str | None = None
    model: str | None = None
    permission_policy: Literal["deny_all", "allow_read", "allow_all"] = "allow_read"
    timeout_seconds: float = Field(default=600.0, gt=0, le=7200)
    set_default: bool = False


class GlobalAcpBindingPatch(_StrictModel):
    enabled: bool
    agent_id: str | None = None


class BotBindingPatch(_StrictModel):
    mode: Literal["inherit", "acp", "codex", "claude", "agy", "direct"]
    agent_id: str | None = None


class RoleBindingPatch(_StrictModel):
    tool: Literal["codex", "claude", "agy", "acp"]
    agent_id: str | None = None


class UpdateAcpBindingsRequest(_StrictModel):
    global_binding: GlobalAcpBindingPatch | None = None
    bot_bindings: dict[str, BotBindingPatch] | None = None
    coder: RoleBindingPatch | None = None
    reviewer: RoleBindingPatch | None = None
    default_agent: str | None = None
    update_default: bool = False


class ProbeAcpAgentRequest(_StrictModel):
    handshake: bool = False
    timeout_seconds: float = Field(default=8.0, gt=0, le=30.0)


class QuickSetupAcpRequest(_StrictModel):
    agent: UpsertAcpAgentRequest
    bind_scope: Literal["all", "selected", "none"] = "all"
    bot_ids: list[str] = Field(default_factory=list)
    reset_other_overrides: bool = False
    verify_handshake: bool = False


class InspectAcpRequest(_StrictModel):
    agent_id: str | None = Field(default=None, max_length=64)
    command: list[str] | None = None
    timeout_seconds: float = Field(default=12.0, gt=0, le=30.0)


class StartAcpAuthRequest(_StrictModel):
    agent_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=120)
    command: list[str] | None = None
    method_id: str | None = Field(default=None, max_length=120)
    permission_policy: Literal["deny_all", "allow_read", "allow_all"] = "allow_all"
    model: str | None = None
    mode: str | None = None
    timeout_seconds: float = Field(default=600.0, gt=0, le=7200)
    bind_scope: Literal["all", "selected", "none"] = "all"
    bot_ids: list[str] = Field(default_factory=list)
    reset_other_overrides: bool = True
    force_reauth: bool = False


class SubmitAcpAuthInputRequest(_StrictModel):
    value: str = Field(min_length=1, max_length=4096)


class UpsertChannelProbeRequest(_StrictModel):
    probe_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}$")
    name: str = Field(min_length=1, max_length=120)
    channel: str = Field(min_length=1, max_length=48)
    kind: Literal["http_feed", "webhook", "script"]
    target_bot_id: str = Field(min_length=1, max_length=64)
    coordinator_bot_id: str | None = Field(default="dafeiyu", max_length=64)
    enabled: bool = True
    interval_seconds: int = Field(default=300, ge=30, le=86400)
    max_wakes_per_hour: int = Field(default=6, ge=1, le=60)
    config: dict[str, Any] = Field(default_factory=dict)
    webhook_token: str | None = Field(default=None, max_length=256)


class ToggleProbeRequest(_StrictModel):
    enabled: bool = Field(strict=True)


class RunProbeRequest(_StrictModel):
    force_emit_first: bool = False


class IngestWebhookRequest(_StrictModel):
    event_id: str | None = Field(default=None, max_length=120)
    title: str = Field(default="", max_length=200)
    summary: str = Field(default="", max_length=1200)
    url: str = Field(default="", max_length=2048)
    event_kind: str = Field(default="webhook", max_length=48)
    data: dict[str, Any] = Field(default_factory=dict)
    token: str | None = Field(default=None, max_length=256)


class DispatchDelegationRequest(_StrictModel):
    from_bot_id: str = Field(default="dafeiyu", min_length=1, max_length=64)
    to_bot_id: str = Field(min_length=1, max_length=64)
    channel: str = Field(default="", max_length=48)
    goal: str = Field(min_length=1, max_length=1200)


class OfficeHealthCheckRequest(_StrictModel):
    bot_id: str | None = Field(default=None, max_length=64)


class OfficeHealthRepairRequest(_StrictModel):
    bot_id: str = Field(min_length=1, max_length=64)
    incident_key: str = Field(min_length=1, max_length=200)
    mode: Literal["window", "cookies", "token", "imap", "retry_probe"]
    cookies: str = Field(default="", max_length=50_000)
    token: str = Field(default="", max_length=2048)
    account: str = Field(default="", max_length=320)
    secret: str = Field(default="", max_length=2048)
    provider: str = Field(default="", max_length=120)


class UpdatePlaybookRequest(_StrictModel):
    content: str = Field(min_length=1, max_length=4000)
    reason: str = Field(default="网页控制台更新运营手册与语气", max_length=300)


class RollbackPlaybookRequest(_StrictModel):
    target_version: int | None = Field(default=None, ge=1)


class UpdateOfficeScheduleRequest(_StrictModel):
    active_start_hour: int = Field(ge=0, le=23)
    active_end_hour: int = Field(ge=1, le=24)
    interval_minutes: int | None = Field(default=None, ge=1, le=1440)
    enabled: bool | None = None
