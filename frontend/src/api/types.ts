export type AvatarShape = "circle" | "squircle" | "hex" | "diamond" | "orbit" | "prism";
export type AvatarColor = "cyan" | "emerald" | "amber" | "violet" | "rose" | "sky";
export type ModelTier = "fast" | "workhorse" | "reasoning" | "vision";
export type TaskStatus = "queued" | "running" | "paused" | "completed" | "failed" | "cancelled";
export type PoolKind = "code" | "light" | "browser";

export interface CapabilityGrant {
  bot_id: string;
  binding: string;
}

export interface CapabilityTarget extends CapabilityGrant {
  channel: "web" | "local" | "qq" | "weixin";
}

export interface CapabilityEntry {
  id: string;
  kind: "skill" | "mcp";
  provider: string;
  name: string;
  source: string;
  version: string;
  generation: number;
  permission: string;
  status: "discovered" | "registered" | "disabled";
  grants: CapabilityGrant[];
  tools: string[];
  runtime: string;
  dependencies?: string[];
}

export interface CapabilityInventory {
  entries: CapabilityEntry[];
  sources: { id: string; name: string; kind: CapabilityEntry["kind"] }[];
  targets: CapabilityTarget[];
}

export type CapabilityAccess = "read" | "write" | "guidance";

export interface UiProfile {
  shape: AvatarShape;
  color: AvatarColor;
  primary: boolean;
}

export interface BotUsage {
  bot_id: string;
  task_id: string | null;
  last_used: number;
  cooling: "active" | "idle" | "archived" | "cold" | "purged";
  pinned: boolean;
}

export interface QuarantinedImport {
  bot_id: string;
  digest: string;
  reviewer: string | null;
  approval_reference: string | null;
  recipe: Record<string, unknown>;
}

export interface BotVersionInfo {
  version: number;
  name: string;
  duty: string;
  system_prompt: string;
  model_tier: ModelTier | null;
  routing_tier: ModelTier;
  based_on: number | null;
  evidence: string | null;
}

export interface PerformanceSample {
  task_id: string;
  space_id: string;
  role: string;
  version: number;
  task_succeeded: boolean;
  hops: number;
  reworks: number;
  test_returncode: number | null;
  review_approved: boolean;
  settled_cost: number | null;
  currency: string | null;
  unresolved_bills: number;
}

export interface OptimizationTrial {
  id: number;
  role: string;
  space_id: string;
  authority_version: number;
  baseline_version: number;
  candidate_version: number;
  phase: "draft" | "canary" | "promoted" | "rolled_back";
  hold_reason: string | null;
}

export interface SkillBinding {
  task_id: string;
  bot_id: string;
  name: string;
  description: string;
  sha256: string;
  source: string;
  reviewer: string;
  approval_ref: string;
}

export interface BotSummary {
  bot_id: string;
  direct_task_mode: "readonly" | "coding" | null;
  name: string;
  duty: string;
  system_prompt: string;
  tools: string[];
  effective_tools: string[];
  permissions: string[];
  lifecycle: "persistent" | "ephemeral";
  status: "active" | "archived";
  version: number;
  model_tier: ModelTier | null;
  routing_tier: ModelTier;
  is_builtin?: boolean;
  can_delete?: boolean;
  usage: BotUsage;
  ui_profile: UiProfile;
  active_tasks_count: number;
  quarantined_import: QuarantinedImport | null;
}

export interface BotDetail extends BotSummary {
  community_source?: (CommunitySource & { issuer: string }) | null;
  versions: BotVersionInfo[];
  performance: PerformanceSample[];
  optimization_trials: OptimizationTrial[];
  skills: SkillBinding[];
}

export interface DeleteBotResponse {
  deleted: boolean;
  bot_id: string;
  name: string;
  cleaned: Record<string, number>;
}

export interface CommunitySource {
  publisher: string;
  sharer: string;
  publication_id: string;
  release_id: string;
  share_id: string;
  version: number;
  sha256: string;
}

export interface CommunityRecipe {
  blueprint: { name: string; duty: string; prompt: { text: string } };
  manifest: { tools: string[]; permissions: string[]; dependencies?: Pick<CapabilityEntry, "id" | "version" | "name" | "kind">[] };
  skills: { name: string; text: string }[];
}

export interface PendingApproval {
  task_id: string;
  pause_version: number;
  action_sha256: string;
  action: Record<string, unknown>;
}

export interface TaskControl {
  cancel_requested: boolean;
  steer_version: number;
  steer_payload: Record<string, unknown> | null;
}

export interface RelayHop {
  number: number;
  role: string;
  outcome: string;
  summary: string;
  artifact_ids: string[];
  bot_version: number;
  steer_version?: number;
}

export interface RelayReport {
  task_id: string;
  status: "paused" | "blocked" | "succeeded" | "failed" | "partial";
  next_role: string | null;
  trace: RelayHop[];
  summary: string;
  base_commit: string;
  space_id: string | null;
  last_test_returncode: number | null;
  approved_tree: string | null;
  approved_patch_id: string | null;
  steer_version: number;
}

export interface TaskEvent {
  cursor: number;
  task_id: string;
  kind: string;
  body: Record<string, unknown>;
  recorded_at: string;
}

export interface TaskArtifactMeta {
  artifact_id: string;
  filename: string;
  size_bytes: number;
  scope: string;
}

export interface TaskSummary {
  task_id: string;
  payload: Record<string, unknown>;
  priority: number;
  pool: PoolKind;
  resource_key: string | null;
  status: TaskStatus;
  result: Record<string, unknown> | null;
  error: string | null;
  pause_version: number;
  pause_detail: Record<string, unknown> | null;
  approval: Record<string, unknown> | null;
  cancel_requested: boolean;
  control: TaskControl;
  pending_approval: PendingApproval | null;
  relay: RelayReport | null;
}

export interface TaskDetail extends TaskSummary {
  artifacts: TaskArtifactMeta[];
  reserved_publication: Record<string, unknown> | null;
  events: TaskEvent[];
}

export interface ModelSpecInfo {
  id: string;
  name: string;
  provider: string;
  protocol: string;
  tier: ModelTier;
  capabilities: string[];
  context_tokens: number;
  max_output_tokens: number;
}

export interface HealthInfo {
  status: string;
  state_dir: string;
  platform: string;
  preflight: {
    ok: boolean;
    bubblewrap: string;
    cgroup: string | null;
    detail: string | null;
  };
  models_configured: boolean;
  models: ModelSpecInfo[];
  queue_summary: {
    total: number;
    by_status: Record<string, number>;
    by_pool: Record<string, number>;
    latest_cursor: number;
    approvals: number;
    workers: Record<string, { online: number; last_seen: number | null; queued: number; expired_leases: number; oldest_wait_seconds: number | null }>;
  };
  known_spaces: string[];
  avatar_options: {
    shapes: AvatarShape[];
    colors: AvatarColor[];
  };
  acp?: AcpStatusInfo;
}

export type AcpPermissionPolicy = "deny_all" | "allow_read" | "allow_all";
export type RoleToolName = "codex" | "claude" | "agy" | "acp";
export type BotBindingMode = "inherit" | "acp" | "codex" | "claude" | "agy" | "direct";
export type ExecutionEngine = "acp" | "codex" | "claude" | "agy" | "direct";
export type BindingSource = "env" | "bot" | "global" | "default";

export interface GlobalAcpBindingInfo {
  enabled: boolean;
  agent_id: string | null;
  effective_agent_id: string | null;
  overridden_by_env: boolean;
}

export interface BotBindingInfo {
  mode: BotBindingMode;
  agent_id: string | null;
  effective_engine: ExecutionEngine;
  effective_agent_id: string | null;
  source: BindingSource;
  overridden_by_env: boolean;
}

export interface AcpAuthMethodSpec {
  id: string;
  name: string;
  description: string | null;
  kind: "agent" | "terminal";
  args: string[];
  has_env: boolean;
  is_api_key: boolean;
  recommended: boolean;
}

export interface AcpAuthorizationGrant {
  credential_id: string;
  auth_method_id: string;
  auth_method_name: string;
  agent_name: string | null;
  agent_version: string | null;
  authorized_at: string;
  verified_at: string;
  fingerprint: string;
  status: "authorized" | "revoked";
}

export interface AcpAgentSummary {
  agent_id: string;
  name: string;
  executable: string;
  auth_method: string | null;
  mode: string | null;
  model: string | null;
  permission_policy: AcpPermissionPolicy;
  timeout_seconds: number;
  available: boolean | null;
  source: "ui" | "env";
  editable: boolean;
  command_argv: string[];
  env_keys: string[];
  passthrough_env: string[];
  authorization?: AcpAuthorizationGrant | null;
  authorized?: boolean;
  has_broken_env?: boolean;
}

export interface AcpStatusInfo {
  configured: boolean;
  default_agent: string | null;
  coder_tool: RoleToolName | null;
  coder_acp_agent: string | null;
  coder_overridden_by_env: boolean;
  reviewer_tool: RoleToolName | null;
  reviewer_acp_agent: string | null;
  reviewer_overridden_by_env: boolean;
  global_binding?: GlobalAcpBindingInfo;
  bot_bindings?: Record<string, BotBindingInfo>;
  agents: AcpAgentSummary[];
  error: string | null;
}

export type DetectionMode = "native" | "wsl_interop" | "npx" | "missing";

export interface DiscoveredAcpProvider {
  provider_id: string;
  agent_id: string;
  name: string;
  description: string;
  detected: boolean;
  detection_mode: DetectionMode;
  recommended_command: string[];
  api_key_env: string | null;
  auth_hint: string;
  recommended_policy: AcpPermissionPolicy;
  install_hint: string;
}

export interface AcpProbeResult {
  agent_id: string;
  ok: boolean;
  executable: string;
  detail: string | null;
  handshake_checked?: boolean;
  agent_name?: string | null;
  agent_version?: string | null;
  reason_code?: "ok" | "missing_env" | "missing_executable" | "auth_required" | "handshake_failed";
  missing_env_var?: string | null;
  authenticated?: boolean;
  auth_required?: boolean;
  auth_methods?: AcpAuthMethodSpec[];
}

export interface AcpInspectResult {
  agent_id: string;
  resolved_command: string[];
  executable_ok: boolean;
  handshake_ok: boolean;
  authenticated: boolean;
  auth_required: boolean;
  agent_name: string | null;
  agent_version: string | null;
  load_session: boolean;
  supports_logout: boolean;
  auth_methods: AcpAuthMethodSpec[];
  recommended_method_id: string | null;
  detail: string | null;
}

export type AcpAuthSessionState =
  | "starting"
  | "running"
  | "awaiting_input"
  | "verifying"
  | "completed"
  | "failed"
  | "canceled";

export interface AcpAuthSessionSnapshot {
  session_id: string;
  agent_id: string;
  agent_name: string;
  method_id: string;
  method_name: string;
  method_kind: "agent" | "terminal" | "local";
  state: AcpAuthSessionState;
  auth_url: string | null;
  awaiting_input: boolean;
  input_prompt: string | null;
  logs: string[];
  error: string | null;
  grant: AcpAuthorizationGrant | null;
  bind_scope: "all" | "selected" | "none";
  created_at: string;
  updated_at: string;
  status?: AcpStatusInfo;
}

export interface MemoryEntry {
  id: number | string;
  scope: "global" | "space" | "bot";
  space_id?: string;
  bot_id?: string;
  key: string;
  kind: string;
  text: string;
  revision?: number;
  supersedes?: number | null;
  verified: boolean;
  source: {
    origin: string;
    reference: string;
    task_id: string | null;
    bot_id: string | null;
  };
  verification?: {
    by: string;
    reference: string;
  };
}

export interface MemoryCandidate {
  id: string;
  scope: "space" | "bot";
  space_id: string;
  bot_id: string;
  key: string;
  kind: "fact" | "lesson" | "decision";
  value: string;
  source_task: string;
  source_bot: string;
  origin: "tool" | "harvest";
  source_ref: string;
  created_at: number | null;
}

export interface GcReport {
  workspaces_removed: number;
  staged_intakes_removed: number;
  assistant_checkpoints_removed: number;
  assistant_model_bodies_compacted: number;
  agent_checkpoint_threads_removed: number;
  runner_sessions_removed: number;
  browser_jobs_removed: number;
  document_views_removed: number;
  attended_sessions_removed: number;
  memories_cooled: number;
  candidates_expired: number;
  grants_expired: number;
}

export type OfficeBotState =
  | "working"
  | "evolving"
  | "queued"
  | "needs_boss"
  | "slacking"
  | "sleeping"
  | "error"
  | "archived";

export type OfficeZone = "workstation" | "workshop" | "meeting" | "lounge" | "bedroom" | "archived";

export interface OfficeLiveProgress {
  steps_completed: number;
  last_action: string;
  last_thought: string;
  last_observation: string;
  elapsed_seconds: number;
  seconds_without_progress: number;
  recorded_at?: string;
}

export interface OfficeCurrentTask {
  task_id: string;
  kind: string;
  status: TaskStatus;
  pool: PoolKind;
  started_by_chat: boolean;
  wake_source?: "delegation" | "event" | "heartbeat" | "chat" | "task";
  channel?: string;
  delegated_by?: string;
  summary: string;
  live_progress?: OfficeLiveProgress | null;
  recent_steps?: OfficeLiveProgress[];
}

export interface OfficeChannelProbe {
  probe_id: string;
  name: string;
  channel: string;
  kind: "http_feed" | "webhook" | "script";
  target_bot_id: string;
  target_bot_name: string;
  coordinator_bot_id: string | null;
  enabled: boolean;
  interval_seconds: number;
  max_wakes_per_hour: number;
  wakes_1h: number;
  next_check_at: number;
  next_check_in_seconds: number | null;
  last_checked_at: number | null;
  last_event_at: number | null;
  last_status: string | null;
  last_summary: string | null;
  events_total: number;
  consecutive_errors: number;
  has_token: boolean;
  config: Record<string, unknown>;
}

export interface OfficeDelegationItem {
  delegation_id: string;
  parent_task_id: string;
  child_task_id: string;
  callback_task_id: string | null;
  from_bot_id: string;
  from_bot_name: string;
  to_bot_id: string;
  to_bot_name: string;
  channel: string;
  goal: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled";
  result_summary: string | null;
  created_at: number;
  updated_at: number;
}

export interface OfficePendingTask {
  task_id: string;
  pause_version: number;
  pause_kind: string;
  action_kind: string | null;
  action_sha256: string | null;
  registry_approval: boolean;
  summary: string;
  source_channel: "chat" | "web";
  can_approve: boolean;
  can_clarify: boolean;
  can_resume: boolean;
  needs_form_auth: boolean;
}

export interface OfficeHeartbeatInfo {
  id: string;
  mode: "chat" | "autonomous";
  enabled: boolean;
  interval_minutes: number;
  active_start_hour: number;
  active_end_hour: number;
  next_run_at: number;
  next_run_in_seconds: number | null;
  last_run_at: number | null;
  last_status: string | null;
  last_summary: string | null;
  run_count: number;
}

export interface OfficePlaybookInfo {
  version: number;
  source: string;
  reason: string;
  created_at: number;
}

export interface OfficePlaybookVersion extends OfficePlaybookInfo {
  bot_id: string;
  content: string;
}

export interface OfficePlaybookResponse {
  bot_id: string;
  current: OfficePlaybookVersion | null;
  versions: OfficePlaybookVersion[];
  office?: OfficeLiveSnapshot;
}

export interface OfficeTodayStats {
  day: string;
  posts: number;
  engagements: number;
  browses: number;
  reviews: number;
  rests: number;
  total: number;
  minutes_since_last_post: number | null;
}

export interface OfficeActivityItem {
  id: number;
  action_type: string;
  goal: string;
  status: string;
  summary: string;
  day: string;
  created_at: number;
}

export interface OfficeFeedItem extends OfficeActivityItem {
  bot_id: string;
  bot_name: string;
}

export interface OfficeHealthRepairSpec {
  kind: "browser_login" | "github_auth" | "imap_auth" | "restart_hint" | "retry_probe";
  platform: string | null;
  platform_label: string;
  login_url: string | null;
  session_name: string | null;
  supports_window: boolean;
  supports_cookies: boolean;
  supports_credentials?: boolean;
  supports_token: boolean;
  supports_imap: boolean;
  preferred_methods?: string[];
  mcp_auth_url?: string | null;
  cli_login_command?: string | null;
  cookie_hint: string;
  command_hint: string | null;
}

export interface OfficeHealthIncident {
  incident_key: string;
  source_kind: string;
  source_id: string;
  severity: string;
  status: "healing" | "needs_boss" | "resolved";
  error_code: string;
  summary: string;
  recovery_hint: string;
  consecutive_failures: number;
  heal_attempts: number;
  max_heal_attempts: number;
  notified_count: number;
  last_notified_at: number | null;
  last_seen_at: number;
  repair?: OfficeHealthRepairSpec | null;
}

export interface OfficeBotHealth {
  status: "healthy" | "healing" | "sick";
  headline: string;
  incidents: OfficeHealthIncident[];
}

export interface OfficeBotSnapshot {
  bot_id: string;
  name: string;
  duty: string;
  status: "active" | "archived";
  version: number;
  routing_tier: ModelTier;
  is_builtin?: boolean;
  can_delete?: boolean;
  ui_profile: UiProfile;
  active_tasks_count: number;
  state: OfficeBotState;
  zone: OfficeZone;
  is_working: boolean;
  activity_label: string;
  speech_bubble: string;
  current_task: OfficeCurrentTask | null;
  pending_tasks: OfficePendingTask[];
  heartbeat: OfficeHeartbeatInfo | null;
  playbook: OfficePlaybookInfo | null;
  today_stats: OfficeTodayStats;
  custom_tools_count: number;
  recent_activities: OfficeActivityItem[];
  health?: OfficeBotHealth;
}

export interface OfficeLiveSummary {
  total_active: number;
  working: number;
  working_only: number;
  evolving: number;
  queued: number;
  needs_boss: number;
  slacking: number;
  sleeping: number;
  error: number;
  archived: number;
  sick?: number;
  healing?: number;
  online_workers: number;
  probes_total?: number;
  probes_enabled?: number;
  active_delegations?: number;
}

export interface OfficeLiveSnapshot {
  generated_at: number;
  local_time: string;
  summary: OfficeLiveSummary;
  queue_workers: Record<string, { online: number; last_seen: number | null; queued: number; expired_leases: number; oldest_wait_seconds: number | null }>;
  bots: OfficeBotSnapshot[];
  probes?: OfficeChannelProbe[];
  delegations?: OfficeDelegationItem[];
  recent_feed: OfficeFeedItem[];
  pause_policy?: { interactive_ttl_seconds: number; approval_ttl_seconds: number };
}
