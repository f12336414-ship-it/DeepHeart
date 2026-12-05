import type {
  AcpAuthSessionSnapshot,
  AcpInspectResult,
  AcpPermissionPolicy,
  AcpProbeResult,
  AcpStatusInfo,
  BotBindingMode,
  BotDetail,
  BotSummary,
  CapabilityAccess,
  CapabilityGrant,
  CapabilityInventory,
  CommunityRecipe,
  CommunitySource,
  DeleteBotResponse,
  DiscoveredAcpProvider,
  GcReport,
  HealthInfo,
  MemoryCandidate,
  MemoryEntry,
  ModelTier,
  OfficeLiveSnapshot,
  OfficePlaybookResponse,
  RoleToolName,
  TaskDetail,
  TaskEvent,
  TaskSummary,
  UiProfile,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly payload?: Record<string, unknown>;

  constructor(message: string, status: number, payload?: Record<string, unknown>) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = typeof payload?.code === "string" ? payload.code : undefined;
    this.payload = payload;
  }
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const formTask = new URLSearchParams(window.location.search).get("authorize");
  const formToken = new URLSearchParams(window.location.hash.slice(1)).get("grant");
  const formUrl = formTask && "/api/v1/tasks/" + encodeURIComponent(formTask);
  const isForm = formUrl && [
    formUrl,
    formUrl + "/connection/identify",
    formUrl + "/connection/authorize",
    formUrl + "/browser-login",
  ].includes(url);
  const response = await fetch(url, {
    ...init,
    headers: {
      ...(isForm && formToken ? { "X-DeepHeart-Form": formToken } : {}),
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...init?.headers,
    },
  });
  const text = await response.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = { error: text };
    }
  }
  if (!response.ok) {
    const obj = typeof parsed === "object" && parsed !== null ? (parsed as Record<string, unknown>) : undefined;
    const message =
      (typeof obj?.error === "string" && obj.error) ||
      `HTTP ${response.status} ${response.statusText}`.trim();
    throw new ApiError(message, response.status, obj);
  }
  return parsed as T;
}

export const api = {
  getHealth: () => requestJson<HealthInfo>("/api/v1/health"),
  getOfficeLive: (signal?: AbortSignal) => requestJson<OfficeLiveSnapshot>("/api/v1/office/live", { signal }),
  officeApproveTask: (
    taskId: string,
    body: { pause_version: number; action_sha256: string; use_once?: boolean },
  ) =>
    requestJson<OfficeLiveSnapshot>(`/api/v1/office/tasks/${encodeURIComponent(taskId)}/approve`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  officeCancelTask: (taskId: string) =>
    requestJson<OfficeLiveSnapshot>(`/api/v1/office/tasks/${encodeURIComponent(taskId)}/cancel`, {
      method: "POST",
      body: "{}",
    }),
  officeResumeTask: (taskId: string, body: { pause_version?: number | null; clarification?: string }) =>
    requestJson<OfficeLiveSnapshot>(`/api/v1/office/tasks/${encodeURIComponent(taskId)}/resume`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  officeWakeBot: (botId: string) =>
    requestJson<OfficeLiveSnapshot>(`/api/v1/office/bots/${encodeURIComponent(botId)}/wake`, {
      method: "POST",
      body: "{}",
    }),
  updateOfficeSchedule: (
    botId: string,
    body: {
      active_start_hour: number;
      active_end_hour: number;
      interval_minutes?: number;
      enabled?: boolean;
    },
  ) =>
    requestJson<OfficeLiveSnapshot>(`/api/v1/office/bots/${encodeURIComponent(botId)}/schedule`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  upsertOfficeProbe: (body: {
    probe_id: string;
    name: string;
    channel: string;
    kind: "http_feed" | "webhook" | "script";
    target_bot_id: string;
    coordinator_bot_id?: string | null;
    enabled?: boolean;
    interval_seconds?: number;
    max_wakes_per_hour?: number;
    config?: Record<string, unknown>;
    webhook_token?: string | null;
  }) =>
    requestJson<OfficeLiveSnapshot>("/api/v1/office/probes", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  toggleOfficeProbe: (probeId: string, enabled: boolean) =>
    requestJson<OfficeLiveSnapshot>(`/api/v1/office/probes/${encodeURIComponent(probeId)}/toggle`, {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),
  runOfficeProbe: (probeId: string, forceEmitFirst = false) =>
    requestJson<OfficeLiveSnapshot & { probe_run?: Record<string, unknown> }>(
      `/api/v1/office/probes/${encodeURIComponent(probeId)}/run`,
      {
        method: "POST",
        body: JSON.stringify({ force_emit_first: forceEmitFirst }),
      },
    ),
  deleteOfficeProbe: (probeId: string) =>
    requestJson<OfficeLiveSnapshot>(`/api/v1/office/probes/${encodeURIComponent(probeId)}`, {
      method: "DELETE",
    }),
  dispatchOfficeDelegation: (body: {
    from_bot_id?: string;
    to_bot_id: string;
    channel?: string;
    goal: string;
  }) =>
    requestJson<OfficeLiveSnapshot>("/api/v1/office/delegations", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  checkOfficeHealth: (botId?: string | null) =>
    requestJson<{ report: Record<string, unknown>; office: OfficeLiveSnapshot }>("/api/v1/office/health/check", {
      method: "POST",
      body: JSON.stringify({ bot_id: botId ?? null }),
    }),
  resolveOfficeHealthIncident: (incidentKey: string) =>
    requestJson<OfficeLiveSnapshot>(
      `/api/v1/office/health/incidents/${incidentKey.split("/").map(encodeURIComponent).join("/")}/resolve`,
      {
        method: "POST",
        body: "{}",
      },
    ),
  repairOfficeHealth: (body: {
    bot_id: string;
    incident_key: string;
    mode: "window" | "cookies" | "token" | "imap" | "retry_probe";
    cookies?: string;
    token?: string;
    account?: string;
    secret?: string;
    provider?: string;
  }) =>
    requestJson<{ result: { started: boolean; mode: string; message: string }; office: OfficeLiveSnapshot }>(
      "/api/v1/office/health/repair",
      {
        method: "POST",
        body: JSON.stringify(body),
      },
    ),
  ingestOfficeWebhook: (
    probeId: string,
    body: {
      event_id?: string | null;
      title?: string;
      summary?: string;
      url?: string;
      event_kind?: string;
      data?: Record<string, unknown>;
      token?: string | null;
    },
  ) =>
    requestJson<OfficeLiveSnapshot & { ingest_result?: Record<string, unknown> }>(
      `/api/v1/office/probes/${encodeURIComponent(probeId)}/ingest`,
      {
        method: "POST",
        body: JSON.stringify(body),
      },
    ),

  packageCommunityBot: (body: { bot_id: string; version: number; public_prompt: string; skills: string[]; dependencies: Record<string,string> }) =>
    requestJson<{issuer: string; package: Record<string, unknown>}>("/api/v1/community/package", {method: "POST", body: JSON.stringify(body)}),
  verifyCommunityFile: (file: Record<string, unknown>) =>
    requestJson<{url: string}>("/api/v1/community/file", {method: "POST", body: JSON.stringify({package: file})}),
  previewCommunityInstall: (ticket: string) =>
    requestJson<{source: CommunitySource; recipe: CommunityRecipe; installer: string; issuer: string}>("/api/v1/community/preview", {method: "POST", body: JSON.stringify({ticket})}),
  installCommunityBot: (ticket: string, sha256: string) =>
    requestJson<{bot_id: string; recorded: boolean; first_sharer: string | null; receipt_error: string | null}>("/api/v1/community/install", {method: "POST", body: JSON.stringify({ticket, sha256})}),

  listCapabilities: (signal?: AbortSignal) => requestJson<CapabilityInventory>("/api/v1/capabilities", { signal }),

  discoverCapabilities: (service: string, requires: CapabilityAccess) =>
    requestJson<CapabilityInventory>("/api/v1/capabilities/discover", {
      method: "POST", body: JSON.stringify({ service, requires }),
    }),

  setCapabilityState: (id: string, version: string, generation: number, status: "registered" | "disabled") =>
    requestJson<CapabilityInventory>(`/api/v1/capabilities/${encodeURIComponent(id)}/state`, {
      method: "POST", body: JSON.stringify({ version, generation, status }),
    }),

  setCapabilityGrant: (id: string, version: string, generation: number, grant: CapabilityGrant, enabled: boolean) =>
    requestJson<CapabilityInventory>(`/api/v1/capabilities/${encodeURIComponent(id)}/grants`, {
      method: "POST", body: JSON.stringify({ version, generation, bot_id: grant.bot_id, binding: grant.binding, enabled }),
    }),

  listBots: () => requestJson<BotSummary[]>("/api/v1/bots"),
  getBot: (botId: string) => requestJson<BotDetail>(`/api/v1/bots/${encodeURIComponent(botId)}`),
  createBot: (body: {
    bot_id?: string | null;
    name: string;
    duty: string;
    system_prompt?: string | null;
    tools?: string[];
    permissions?: string[];
    model_tier?: ModelTier | null;
    shape?: string | null;
    color?: string | null;
    primary?: boolean;
  }) => requestJson<BotDetail>("/api/v1/bots", { method: "POST", body: JSON.stringify(body) }),

  updateBotProfile: (botId: string, body: Partial<UiProfile>) =>
    requestJson<{ bot_id: string; ui_profile: UiProfile }>(
      `/api/v1/bots/${encodeURIComponent(botId)}/profile`,
      { method: "PATCH", body: JSON.stringify(body) },
    ),

  proposeBotVersion: (
    botId: string,
    body: {
      expected_version: number;
      system_prompt: string;
      name?: string;
      duty?: string;
      model_tier?: ModelTier | null;
      promote_immediately?: boolean;
      evidence?: string;
    },
  ) =>
    requestJson<BotDetail>(`/api/v1/bots/${encodeURIComponent(botId)}/versions`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  promoteBotVersion: (botId: string, version: number, body: { expected_version: number; evidence: string }) =>
    requestJson<BotDetail>(`/api/v1/bots/${encodeURIComponent(botId)}/versions/${version}/promote`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  rollbackBotVersion: (botId: string, version: number, body: { expected_version: number; evidence: string }) =>
    requestJson<BotDetail>(`/api/v1/bots/${encodeURIComponent(botId)}/versions/${version}/rollback`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  archiveBot: (botId: string) =>
    requestJson<BotDetail>(`/api/v1/bots/${encodeURIComponent(botId)}/archive`, { method: "POST", body: "{}" }),

  reviveBot: (botId: string) =>
    requestJson<BotDetail>(`/api/v1/bots/${encodeURIComponent(botId)}/revive`, { method: "POST", body: "{}" }),

  deleteBot: (botId: string) =>
    requestJson<DeleteBotResponse>(`/api/v1/bots/${encodeURIComponent(botId)}`, { method: "DELETE" }),

  exportBotRecipe: (botId: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/bots/${encodeURIComponent(botId)}/export`),

  importBotRecipe: (body: { recipe: Record<string, unknown>; bot_id?: string | null }) =>
    requestJson<BotDetail>("/api/v1/bots/import", { method: "POST", body: JSON.stringify(body) }),

  approveBotImport: (botId: string, body: { sha256: string; reviewer: string; evidence: string }) =>
    requestJson<BotDetail>(`/api/v1/bots/${encodeURIComponent(botId)}/approve-import`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  listTasks: (params?: { status?: string; pool?: string; bot_id?: string; dialog_id?: string; ids?: string[]; before?: string; limit?: number }) => {
    const query = new URLSearchParams();
    if (params?.status) query.set("status", params.status);
    if (params?.pool) query.set("pool", params.pool);
    if (params?.bot_id) query.set("bot_id", params.bot_id);
    if (params?.dialog_id) query.set("dialog_id", params.dialog_id);
    if (params?.before) query.set("before", params.before);
    if (params?.limit) query.set("limit", String(params.limit));
    params?.ids?.forEach(id => query.append("id", id));
    const qs = query.toString();
    return requestJson<TaskSummary[]>(`/api/v1/tasks${qs ? `?${qs}` : ""}`);
  },

  getTask: (taskId: string) => requestJson<TaskDetail>(`/api/v1/tasks/${encodeURIComponent(taskId)}`),

  submitReadonly: (body: {
    request: string;
    conversation_id?: string;
    bot_id?: string;
    inputs?: string[];
    documents?: string | null;
    memory_repo?: string | null;
    task_id?: string | null;
    max_hops?: number;
    priority?: number;
    model_overrides?: Record<string, string> | null;
  }, dispatch = false) => requestJson<TaskDetail>(dispatch ? "/api/v1/tasks/dispatch" : "/api/v1/tasks/readonly",
    { method: "POST", body: JSON.stringify(body) }),

  authorizeConnection: (taskId: string, pause_version: number, account: string, secret: string) =>
    requestJson<TaskSummary>(`/api/v1/tasks/${encodeURIComponent(taskId)}/connection/authorize`,
      { method: "POST", body: JSON.stringify({ pause_version, account, secret }) }),

  identifyConnection: (taskId: string, pause_version: number, account: string) =>
    requestJson<TaskSummary>(`/api/v1/tasks/${encodeURIComponent(taskId)}/connection/identify`,
      { method: "POST", body: JSON.stringify({ pause_version, account }) }),

  submitBrowserLogin: (
    taskId: string,
    body: {
      pause_version: number;
      mode: "cookies" | "credentials" | "window";
      username?: string;
      password?: string;
      cookies?: string;
    },
  ) =>
    requestJson<TaskSummary>(`/api/v1/tasks/${encodeURIComponent(taskId)}/browser-login`,
      { method: "POST", body: JSON.stringify(body) }),

  submitCoding: (body: {
    repo: string;
    request: string;
    test_command: string[];
    task_id?: string | null;
    max_hops?: number;
    priority?: number;
    follow_up?: string | null;
    publish_remote?: string | null;
    publish_branch?: string | null;
    require_publish_approval?: boolean;
    model_overrides?: Record<string, string> | null;
  }) => requestJson<TaskDetail>("/api/v1/tasks/coding", { method: "POST", body: JSON.stringify(body) }),

  submitBrowser: (body: {
    request: string;
    url?: string | null;
    attended?: boolean;
    login_only?: boolean;
    chat_check?: boolean;
    allow_loopback?: boolean;
    task_id?: string | null;
    max_hops?: number;
    priority?: number;
    model_overrides?: Record<string, string> | null;
  }) => requestJson<TaskDetail>("/api/v1/tasks/browser", { method: "POST", body: JSON.stringify(body) }),

  steerTask: (taskId: string, body: { instruction: string; expected_version?: number | null }) =>
    requestJson<{ task: TaskDetail; control: Record<string, unknown> }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/steer`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  cancelTask: (taskId: string) =>
    requestJson<TaskDetail>(`/api/v1/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST", body: "{}" }),

  requestNotificationLink: (taskId: string) =>
    requestJson<{ command: string }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/notification-access`, { method: "POST" }),

  notificationStatus: (taskId: string, revoke = false) =>
    requestJson<{ summary: string; notification_access: { linked: boolean } }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/notification-access`, { method: revoke ? "DELETE" : "GET" }),

  resumeTask: (taskId: string, pauseVersion?: number | null, clarification?: string) =>
    requestJson<TaskDetail>(`/api/v1/tasks/${encodeURIComponent(taskId)}/resume`, {
      method: "POST",
      body: JSON.stringify({ pause_version: pauseVersion ?? undefined, clarification }),
    }),

  approveTask: (taskId: string, body: { pause_version: number; action_sha256: string; use_once?: boolean }) =>
    requestJson<TaskDetail>(`/api/v1/tasks/${encodeURIComponent(taskId)}/approve`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  continueBrowser: (
    taskId: string,
    body: {
      pause_version: number;
      browser_version: number;
      fields?: Record<string, string> | null;
      skip_interaction?: boolean;
    },
  ) =>
    requestJson<TaskDetail>(`/api/v1/tasks/${encodeURIComponent(taskId)}/browser-continue`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  getTaskPatch: (taskId: string) =>
    requestJson<{ task_id: string; patch: string; size_bytes: number }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/patch`,
    ),

  getTaskArtifact: (taskId: string, artifactId: string) =>
    requestJson<{
      task_id: string;
      scope: string;
      artifact_id: string;
      filename: string;
      size_bytes: number;
      is_binary: boolean;
      text: string;
    }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifactId)}`),

  publishTask: (taskId: string, body: { remote: string; branch: string }) =>
    requestJson<Record<string, unknown>>(`/api/v1/tasks/${encodeURIComponent(taskId)}/publish`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  listEvents: (params?: { after?: number; task_id?: string; limit?: number; recent?: boolean }) => {
    const query = new URLSearchParams();
    if (params?.after != null) query.set("after", String(params.after));
    if (params?.recent) query.set("recent", "1");
    if (params?.task_id) query.set("task_id", params.task_id);
    if (params?.limit != null) query.set("limit", String(params.limit));
    const qs = query.toString();
    return requestJson<{ events: TaskEvent[]; next_cursor: number }>(`/api/v1/events${qs ? `?${qs}` : ""}`);
  },

  listMemoryRules: (params?: { scope?: string; space_id?: string; bot_id?: string }) => {
    const query = new URLSearchParams();
    if (params?.scope) query.set("scope", params.scope);
    if (params?.space_id) query.set("space_id", params.space_id);
    if (params?.bot_id) query.set("bot_id", params.bot_id);
    const qs = query.toString();
    return requestJson<{ rules: MemoryEntry[]; spaces: string[] }>(`/api/v1/memory/rules${qs ? `?${qs}` : ""}`);
  },

  createMemoryRule: (body: {
    key: string;
    text: string;
    verifier: string;
    source_ref: string;
    scope: "global" | "space" | "bot";
    repo?: string | null;
    bot_id?: string | null;
    supersedes?: number | null;
  }) => requestJson<MemoryEntry>("/api/v1/memory/rules", { method: "POST", body: JSON.stringify(body) }),

  searchMemory: (params?: { query?: string; scope?: string; space_id?: string; bot_id?: string }) => {
    const query = new URLSearchParams();
    if (params?.query) query.set("query", params.query);
    if (params?.scope) query.set("scope", params.scope);
    if (params?.space_id) query.set("space_id", params.space_id);
    if (params?.bot_id) query.set("bot_id", params.bot_id);
    const qs = query.toString();
    return requestJson<{ entries: MemoryEntry[]; spaces: string[] }>(`/api/v1/memory/entries${qs ? `?${qs}` : ""}`);
  },

  listMemoryCandidates: (params?: { space_id?: string; repo?: string }) => {
    const query = new URLSearchParams();
    if (params?.space_id) query.set("space_id", params.space_id);
    if (params?.repo) query.set("repo", params.repo);
    const qs = query.toString();
    return requestJson<{ candidates: MemoryCandidate[]; spaces: string[] }>(
      `/api/v1/memory/candidates${qs ? `?${qs}` : ""}`,
    );
  },

  confirmCandidate: (candidateId: string, body: { verifier: string; evidence: string; supersedes?: number | null }) =>
    requestJson<MemoryEntry>(`/api/v1/memory/candidates/${encodeURIComponent(candidateId)}/confirm`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  rejectCandidate: (candidateId: string, body: { reviewer: string; reason?: string }) =>
    requestJson<Record<string, unknown>>(`/api/v1/memory/candidates/${encodeURIComponent(candidateId)}/reject`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  runGc: (retentionSeconds = 30 * 86400) =>
    requestJson<GcReport>("/api/v1/maintenance/gc", {
      method: "POST",
      body: JSON.stringify({ retention_seconds: retentionSeconds }),
    }),

  getAcpStatus: () => requestJson<AcpStatusInfo>("/api/v1/acp/agents"),

  discoverAcpProviders: () =>
    requestJson<{ providers: DiscoveredAcpProvider[] }>("/api/v1/acp/discover"),

  quickSetupAcp: (body: {
    agent: {
      agent_id: string;
      name: string;
      command: string[];
      env?: Record<string, string>;
      preserve_env_keys?: string[];
      passthrough_env?: string[];
      auth_method?: string | null;
      mode?: string | null;
      model?: string | null;
      permission_policy?: AcpPermissionPolicy;
      timeout_seconds?: number;
      set_default?: boolean;
    };
    bind_scope: "all" | "selected" | "none";
    bot_ids?: string[];
    reset_other_overrides?: boolean;
    verify_handshake?: boolean;
  }) =>
    requestJson<{ status: AcpStatusInfo; probe: AcpProbeResult }>("/api/v1/acp/setup", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  upsertAcpAgent: (body: {
    agent_id: string;
    name: string;
    command: string[];
    env?: Record<string, string>;
    preserve_env_keys?: string[];
    passthrough_env?: string[];
    auth_method?: string | null;
    mode?: string | null;
    model?: string | null;
    permission_policy?: AcpPermissionPolicy;
    timeout_seconds?: number;
    set_default?: boolean;
  }) =>
    requestJson<AcpStatusInfo>("/api/v1/acp/agents", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  deleteAcpAgent: (agentId: string) =>
    requestJson<AcpStatusInfo>(`/api/v1/acp/agents/${encodeURIComponent(agentId)}`, {
      method: "DELETE",
    }),

  updateAcpBindings: (body: {
    global_binding?: { enabled: boolean; agent_id?: string | null } | null;
    bot_bindings?: Record<string, { mode: BotBindingMode; agent_id?: string | null }> | null;
    coder?: { tool: RoleToolName; agent_id?: string | null } | null;
    reviewer?: { tool: RoleToolName; agent_id?: string | null } | null;
    default_agent?: string | null;
    update_default?: boolean;
  }) =>
    requestJson<AcpStatusInfo>("/api/v1/acp/bindings", {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  probeAcpAgent: (agentId: string, opts?: { handshake?: boolean; timeoutSeconds?: number }) =>
    requestJson<AcpProbeResult>(`/api/v1/acp/agents/${encodeURIComponent(agentId)}/probe`, {
      method: "POST",
      body: JSON.stringify(
        opts?.handshake
          ? { handshake: true, ...(opts.timeoutSeconds ? { timeout_seconds: opts.timeoutSeconds } : {}) }
          : {},
      ),
    }),

  inspectAcp: (body: { agent_id?: string | null; command?: string[] | null; timeout_seconds?: number }) =>
    requestJson<AcpInspectResult>("/api/v1/acp/inspect", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  startAcpAuth: (body: {
    agent_id: string;
    name?: string | null;
    command?: string[] | null;
    method_id?: string | null;
    permission_policy?: AcpPermissionPolicy;
    model?: string | null;
    mode?: string | null;
    timeout_seconds?: number;
    bind_scope?: "all" | "selected" | "none";
    bot_ids?: string[];
    reset_other_overrides?: boolean;
    force_reauth?: boolean;
  }) =>
    requestJson<AcpAuthSessionSnapshot>("/api/v1/acp/auth/sessions", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  getAcpAuthSession: (sessionId: string) =>
    requestJson<AcpAuthSessionSnapshot>(`/api/v1/acp/auth/sessions/${encodeURIComponent(sessionId)}`),

  submitAcpAuthInput: (sessionId: string, value: string) =>
    requestJson<AcpAuthSessionSnapshot>(
      `/api/v1/acp/auth/sessions/${encodeURIComponent(sessionId)}/input`,
      {
        method: "POST",
        body: JSON.stringify({ value }),
      },
    ),

  cancelAcpAuthSession: (sessionId: string) =>
    requestJson<AcpAuthSessionSnapshot>(`/api/v1/acp/auth/sessions/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
    }),

  getOfficePlaybook: (botId: string) =>
    requestJson<OfficePlaybookResponse>(`/api/v1/office/bots/${encodeURIComponent(botId)}/playbook`),

  updateOfficePlaybook: (botId: string, body: { content: string; reason?: string }) =>
    requestJson<OfficePlaybookResponse>(`/api/v1/office/bots/${encodeURIComponent(botId)}/playbook`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  rollbackOfficePlaybook: (botId: string, targetVersion?: number) =>
    requestJson<OfficePlaybookResponse>(`/api/v1/office/bots/${encodeURIComponent(botId)}/playbook/rollback`, {
      method: "POST",
      body: JSON.stringify(targetVersion ? { target_version: targetVersion } : {}),
    }),

  revokeAcpAgent: (agentId: string) =>
    requestJson<AcpStatusInfo>(`/api/v1/acp/agents/${encodeURIComponent(agentId)}/revoke`, {
      method: "POST",
      body: "{}",
    }),
};
