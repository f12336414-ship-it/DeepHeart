import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronRight,
  Copy,
  ExternalLink,
  Eye,
  EyeOff,
  Globe2,
  KeyRound,
  Plug,
  Plus,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Trash2,
} from "lucide-react";
import { api } from "../api/client";
import type {
  AcpAgentSummary,
  AcpAuthSessionSnapshot,
  AcpInspectResult,
  AcpPermissionPolicy,
  AcpProbeResult,
  AcpStatusInfo,
  BotBindingMode,
  BotSummary,
  DiscoveredAcpProvider,
} from "../api/types";

interface AcpWorkspaceProps {
  bots: BotSummary[];
  initialStatus: AcpStatusInfo | null;
  onChanged: () => Promise<void>;
  onError: (msg: string) => void;
}

interface EnvRow {
  id: number;
  key: string;
  value: string;
  preserved: boolean;
  reveal: boolean;
}

type BindScope = "all" | "selected" | "none";

const FALLBACK_PROVIDERS: DiscoveredAcpProvider[] = [
  {
    provider_id: "agy",
    agent_id: "agy",
    name: "Antigravity / AGY ACP",
    description: "Antigravity CLI 官方 ACP 服务（支持多模态与工程协同）",
    detected: false,
    detection_mode: "missing",
    recommended_command: ["agy", "acp"],
    api_key_env: "GEMINI_API_KEY",
    auth_hint: "通过官方 Google ACP OAuth 授权登录，无需手填 API Key，授权后自动注册凭证给全部 Bot",
    recommended_policy: "allow_all",
    install_hint: "安装 Antigravity Desktop / CLI（agy acp）",
  },
  {
    provider_id: "gemini",
    agent_id: "gemini",
    name: "Gemini CLI ACP",
    description: "Google Gemini CLI 官方 ACP 服务",
    detected: false,
    detection_mode: "missing",
    recommended_command: ["gemini", "--experimental-acp"],
    api_key_env: "GEMINI_API_KEY",
    auth_hint: "通过官方 Google ACP OAuth 授权登录，无需手填 API Key，授权后自动注册凭证给全部 Bot",
    recommended_policy: "allow_read",
    install_hint: "npm i -g @google/gemini-cli",
  },
  {
    provider_id: "codex",
    agent_id: "codex",
    name: "Codex ACP",
    description: "OpenAI Codex ACP 适配器",
    detected: false,
    detection_mode: "missing",
    recommended_command: ["codex-acp"],
    api_key_env: "OPENAI_API_KEY",
    auth_hint: "复用本机 Codex 登录态或官方 ACP 授权，授权后自动注册凭证给全部 Bot",
    recommended_policy: "allow_all",
    install_hint: "npm i -g @zed-industries/codex-acp",
  },
  {
    provider_id: "claude",
    agent_id: "claude",
    name: "Claude Code ACP",
    description: "Anthropic Claude Code ACP 适配器",
    detected: false,
    detection_mode: "missing",
    recommended_command: ["claude-agent-acp"],
    api_key_env: "ANTHROPIC_API_KEY",
    auth_hint: "复用本机 Claude 登录态或官方 ACP 授权，授权后自动注册凭证给全部 Bot",
    recommended_policy: "allow_all",
    install_hint: "npm i -g @zed-industries/claude-agent-acp",
  },
  {
    provider_id: "opencode",
    agent_id: "opencode",
    name: "OpenCode ACP",
    description: "OpenCode CLI ACP 模式",
    detected: false,
    detection_mode: "missing",
    recommended_command: ["opencode", "acp"],
    api_key_env: null,
    auth_hint: "直接通过本机 OpenCode ACP 协议握手授权并自动注册给全部 Bot",
    recommended_policy: "allow_all",
    install_hint: "安装 OpenCode CLI（opencode acp）",
  },
  {
    provider_id: "hermes",
    agent_id: "hermes",
    name: "Hermes ACP",
    description: "本机 Hermes Agent ACP 服务",
    detected: false,
    detection_mode: "missing",
    recommended_command: ["hermes-acp"],
    api_key_env: null,
    auth_hint: "直接通过本机 Hermes ACP 协议授权并自动注册给全部 Bot，无需手填 API Key",
    recommended_policy: "allow_all",
    install_hint: "pip install hermes-agent",
  },
];

const BUILTIN_LABELS: Record<string, { name: string; duty: string }> = {
  analyst: { name: "Analyst", duty: "只读分析、检索与问答" },
  coder: { name: "Coder", duty: "编码实现与测试" },
  reviewer: { name: "Reviewer", duty: "独立只读审查" },
};

const ACTIVE_SESSION_STATES = new Set(["starting", "running", "awaiting_input", "verifying"]);

function splitCommandLine(raw: string): string[] {
  const args: string[] = [];
  let current = "";
  let quote: '"' | "'" | null = null;
  let escaping = false;

  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i];
    if (escaping) {
      current += ch;
      escaping = false;
      continue;
    }
    if (ch === "\\" && quote !== "'") {
      const next = raw[i + 1];
      if (next === '"' || next === "'" || next === "\\") {
        escaping = true;
      } else {
        current += ch;
      }
      continue;
    }
    if (quote) {
      if (ch === quote) {
        quote = null;
      } else {
        current += ch;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      continue;
    }
    if (/\s/.test(ch)) {
      if (current) {
        args.push(current);
        current = "";
      }
      continue;
    }
    current += ch;
  }
  if (quote) {
    throw new Error("启动命令中存在未闭合的引号");
  }
  if (escaping) {
    current += "\\";
  }
  if (current) {
    args.push(current);
  }
  return args;
}

function formatCommandArgv(argv: string[]): string {
  return argv.map((arg) => (/\s/.test(arg) ? `"${arg.replace(/"/g, '\\"')}"` : arg)).join(" ");
}

function detectionBadge(mode: DiscoveredAcpProvider["detection_mode"]): { text: string; tone: string } {
  if (mode === "native") return { text: "本机已安装", tone: "completed" };
  if (mode === "wsl_interop") return { text: "WSL 已检测到", tone: "completed" };
  if (mode === "npx") return { text: "支持 npx 免装运行", tone: "draft" };
  return { text: "未检测到", tone: "" };
}

function formatProbeMessage(probe: AcpProbeResult): string {
  if (probe.ok) {
    if (probe.handshake_checked) {
      const serverName = probe.agent_name
        ? `${probe.agent_name}${probe.agent_version ? ` v${probe.agent_version}` : ""}`
        : probe.executable;
      return `连接验证通过：ACP 会话已就绪（${serverName}）`;
    }
    return `预检通过：已定位可执行文件 ${probe.executable}`;
  }
  if (probe.reason_code === "auth_required") {
    return "尚未完成官方 ACP 授权：请点击「立即授权并自动注册给全部 Bot」，授权后 DeepHeart 会自动签发凭证并绑定全团队 Bot。";
  }
  if (probe.reason_code === "missing_env" || probe.reason_code === "missing_executable") {
    return "旧配置需升级为官方 ACP 协议授权：请直接点击「立即授权并自动注册给全部 Bot」，系统会自动匹配本机路径并发起官方授权。";
  }
  return `连接验证未通过 (${probe.executable})：${probe.detail ?? "请检查命令或重新发起官方 ACP 授权"}`;
}

function authSessionStatusLabel(session: AcpAuthSessionSnapshot): string {
  switch (session.state) {
    case "starting":
      return "正在启动官方授权...";
    case "running":
      return session.auth_url ? "请点击下方按钮前往官方页面完成授权" : "等待官方授权响应...";
    case "awaiting_input":
      return "等待你粘贴授权后的回调 URL 或授权码";
    case "verifying":
      return "正在校验 ACP 会话并自动签发 DeepHeart 凭证...";
    case "completed":
      return "官方授权成功，已自动签发凭证并完成绑定";
    case "failed":
      return "官方授权未完成";
    case "canceled":
      return "已取消此次授权";
  }
}

function encodeBotSelectValue(mode: BotBindingMode, agentId: string | null): string {
  if (mode === "acp") return agentId ? `acp:${agentId}` : "acp:";
  return mode;
}

function decodeBotSelectValue(raw: string): { mode: BotBindingMode; agent_id: string | null } {
  if (raw.startsWith("acp:")) {
    const id = raw.slice(4);
    return { mode: "acp", agent_id: id || null };
  }
  return { mode: raw as BotBindingMode, agent_id: null };
}

export function AcpWorkspace({ bots, initialStatus, onChanged, onError }: AcpWorkspaceProps) {
  const [status, setStatus] = useState<AcpStatusInfo | null>(initialStatus);
  const [providers, setProviders] = useState<DiscoveredAcpProvider[]>(FALLBACK_PROVIDERS);
  const [discovering, setDiscovering] = useState(false);
  const [busy, setBusy] = useState(false);
  const [inspecting, setInspecting] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [probes, setProbes] = useState<Record<string, AcpProbeResult>>({});
  const [wizardOpen, setWizardOpen] = useState((initialStatus?.agents.length ?? 0) === 0);
  const userToggledWizardRef = useRef(false);

  // Selected engine & live ACP inspect state
  const [selectedProviderId, setSelectedProviderId] = useState<string | null>(null);
  const [agentId, setAgentId] = useState("");
  const [name, setName] = useState("");
  const [commandText, setCommandText] = useState("");
  const [inspectResult, setInspectResult] = useState<AcpInspectResult | null>(null);
  const [selectedMethodId, setSelectedMethodId] = useState<string | null>(null);

  // Active OAuth / terminal auth session state
  const [activeSession, setActiveSession] = useState<AcpAuthSessionSnapshot | null>(null);
  const [callbackInput, setCallbackInput] = useState("");
  const [copiedUrl, setCopiedUrl] = useState(false);

  // Binding & advanced compatibility options
  const [bindScope, setBindScope] = useState<BindScope>("all");
  const [selectedBotIds, setSelectedBotIds] = useState<string[]>(["analyst", "coder", "reviewer"]);
  const [permissionPolicy, setPermissionPolicy] = useState<AcpPermissionPolicy>("allow_all");
  const [model, setModel] = useState("");
  const [mode, setMode] = useState("");
  const [timeoutSeconds, setTimeoutSeconds] = useState("600");
  const [passthroughText, setPassthroughText] = useState("");
  const [extraEnvRows, setExtraEnvRows] = useState<EnvRow[]>([]);

  const nextRowIdRef = useRef(1);
  const allocRowId = () => {
    nextRowIdRef.current += 1;
    return nextRowIdRef.current;
  };

  const applyLoadedStatus = useCallback((next: AcpStatusInfo) => {
    setStatus(next);
    if (!userToggledWizardRef.current && next.agents.length === 0) {
      setWizardOpen(true);
    }
  }, []);

  const refreshAll = useCallback(async () => {
    setDiscovering(true);
    try {
      const [freshStatus, discovered] = await Promise.all([
        api.getAcpStatus(),
        api.discoverAcpProviders().catch(() => ({ providers: FALLBACK_PROVIDERS })),
      ]);
      applyLoadedStatus(freshStatus);
      if (discovered.providers.length > 0) {
        setProviders(discovered.providers);
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setDiscovering(false);
    }
  }, [applyLoadedStatus, onError]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  useEffect(() => {
    if (initialStatus && !status) {
      applyLoadedStatus(initialStatus);
    }
  }, [applyLoadedStatus, initialStatus, status]);

  const botRows = useMemo(() => {
    const byId = new Map<string, { bot_id: string; name: string; duty: string }>();
    for (const bot of bots) {
      byId.set(bot.bot_id, { bot_id: bot.bot_id, name: bot.name, duty: bot.duty });
    }
    for (const [id, meta] of Object.entries(BUILTIN_LABELS)) {
      if (!byId.has(id)) {
        byId.set(id, { bot_id: id, name: meta.name, duty: meta.duty });
      }
    }
    for (const id of Object.keys(status?.bot_bindings ?? {})) {
      if (!byId.has(id)) {
        byId.set(id, { bot_id: id, name: id, duty: "自定义 Bot" });
      }
    }
    return Array.from(byId.values());
  }, [bots, status?.bot_bindings]);

  const resetWizard = useCallback(() => {
    setSelectedProviderId(null);
    setAgentId("");
    setName("");
    setCommandText("");
    setInspectResult(null);
    setSelectedMethodId(null);
    setActiveSession(null);
    setCallbackInput("");
    setCopiedUrl(false);
    setBindScope("all");
    setSelectedBotIds(botRows.map((b) => b.bot_id));
    setPermissionPolicy("allow_all");
    setModel("");
    setMode("");
    setTimeoutSeconds("600");
    setPassthroughText("");
    setExtraEnvRows([]);
  }, [botRows]);

  const completeSessionSideEffects = useCallback(
    async (session: AcpAuthSessionSnapshot) => {
      if (session.status) {
        applyLoadedStatus(session.status);
      } else {
        const fresh = await api.getAcpStatus();
        applyLoadedStatus(fresh);
      }
      await onChanged();
      userToggledWizardRef.current = true;
      setWizardOpen(false);
      setActiveSession(null);
      setCallbackInput("");
      setInspectResult(null);
      const credLabel = session.grant?.credential_id ? `凭证 ${session.grant.credential_id}` : "DeepHeart 凭证";
      const scopeText =
        session.bind_scope === "all"
          ? "全团队所有 Bot 现已自动绑定并启用"
          : session.bind_scope === "selected"
            ? "已绑定到选定的 Bot"
            : "凭证已注册";
      setNotice(`官方 ACP 授权成功！已自动签发 ${credLabel}，${scopeText}（@${session.agent_id}）。`);
    },
    [applyLoadedStatus, onChanged],
  );

  const handleSessionUpdate = useCallback(
    async (session: AcpAuthSessionSnapshot) => {
      if (session.state === "completed") {
        await completeSessionSideEffects(session);
        return;
      }
      setActiveSession(session);
      if (session.state === "canceled") {
        setNotice(`已取消 @${session.agent_id} 的 ACP 授权。`);
      }
    },
    [completeSessionSideEffects],
  );

  // Poll running/awaiting_input/verifying auth sessions automatically
  useEffect(() => {
    if (!activeSession || !ACTIVE_SESSION_STATES.has(activeSession.state)) {
      return undefined;
    }
    let cancelled = false;
    const sessionId = activeSession.session_id;
    const timer = window.setInterval(() => {
      void api
        .getAcpAuthSession(sessionId)
        .then((next) => {
          if (!cancelled) {
            void handleSessionUpdate(next);
          }
        })
        .catch(() => {
          // Wait for next poll tick on transient error
        });
    }, 900);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [activeSession?.session_id, activeSession?.state, handleSessionUpdate]);

  const runInspect = useCallback(
    async (targetAgentId: string, cmdArgv: string[] | null) => {
      setInspecting(true);
      setInspectResult(null);
      try {
        const res = await api.inspectAcp({
          agent_id: targetAgentId,
          command: cmdArgv && cmdArgv.length > 0 ? cmdArgv : null,
        });
        setInspectResult(res);
        if (res.resolved_command.length > 0) {
          setCommandText(formatCommandArgv(res.resolved_command));
        }
        const official = res.auth_methods.filter((m) => !m.is_api_key);
        const preferred =
          res.recommended_method_id ||
          official.find((m) => m.recommended)?.id ||
          official[0]?.id ||
          null;
        setSelectedMethodId(preferred);
      } catch (err) {
        onError(err instanceof Error ? err.message : String(err));
      } finally {
        setInspecting(false);
      }
    },
    [onError],
  );

  const selectDiscoveredProvider = (provider: DiscoveredAcpProvider) => {
    setSelectedProviderId(provider.provider_id);
    setAgentId(provider.agent_id);
    setName(provider.name);
    setCommandText(formatCommandArgv(provider.recommended_command));
    setPermissionPolicy(provider.recommended_policy);
    setBindScope("all");
    setActiveSession(null);
    setCallbackInput("");
    setNotice(null);
    void runInspect(provider.agent_id, provider.recommended_command);
  };

  const selectCustomProvider = () => {
    setSelectedProviderId("custom");
    setAgentId("");
    setName("");
    setCommandText("");
    setPermissionPolicy("allow_all");
    setInspectResult(null);
    setSelectedMethodId(null);
    setActiveSession(null);
    setNotice(null);
  };

  const handleStartAuth = async (opts: {
    targetAgentId: string;
    targetName: string;
    targetCommand: string[];
    methodId: string | null;
    forceReauth: boolean;
    policy: AcpPermissionPolicy;
    scope: BindScope;
  }) => {
    if (opts.scope === "selected" && selectedBotIds.length === 0) {
      onError("请至少勾选一个要绑定的 Bot，或改选「全部 Bot 共用」");
      return;
    }
    const parsedTimeout = Number(timeoutSeconds);
    if (!Number.isFinite(parsedTimeout) || parsedTimeout <= 0) {
      onError("超时时间必须是大于 0 的数字");
      return;
    }
    setBusy(true);
    setNotice(null);
    setCallbackInput("");
    setCopiedUrl(false);
    try {
      const session = await api.startAcpAuth({
        agent_id: opts.targetAgentId,
        name: opts.targetName,
        command: opts.targetCommand.length > 0 ? opts.targetCommand : null,
        method_id: opts.methodId,
        permission_policy: opts.policy,
        model: model.trim() || null,
        mode: mode.trim() || null,
        timeout_seconds: parsedTimeout,
        bind_scope: opts.scope,
        bot_ids: opts.scope === "selected" ? selectedBotIds : [],
        reset_other_overrides: opts.scope === "all",
        force_reauth: opts.forceReauth,
      });
      await handleSessionUpdate(session);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleQuickAuthorizeExisting = async (ag: AcpAgentSummary, forceReauth: boolean) => {
    userToggledWizardRef.current = true;
    setWizardOpen(true);
    setSelectedProviderId(ag.agent_id);
    setAgentId(ag.agent_id);
    setName(ag.name);
    setCommandText(formatCommandArgv(ag.command_argv));
    setPermissionPolicy(ag.permission_policy);
    setModel(ag.model ?? "");
    setMode(ag.mode ?? "");
    setBindScope("all");
    setActiveSession(null);
    setNotice(null);
    setBusy(true);
    setInspecting(true);
    try {
      const res = await api.inspectAcp({ agent_id: ag.agent_id });
      setInspectResult(res);
      if (res.resolved_command.length > 0) {
        setCommandText(formatCommandArgv(res.resolved_command));
      }
      const official = res.auth_methods.filter((m) => !m.is_api_key);
      const recId =
        res.recommended_method_id || official.find((m) => m.recommended)?.id || official[0]?.id || null;
      setSelectedMethodId(recId);
      setInspecting(false);
      if (!res.executable_ok || !res.handshake_ok) {
        return;
      }
      const session = await api.startAcpAuth({
        agent_id: ag.agent_id,
        name: ag.name,
        command: res.resolved_command,
        method_id: res.authenticated && !forceReauth ? null : recId,
        permission_policy: ag.permission_policy,
        model: ag.model,
        mode: ag.mode,
        timeout_seconds: ag.timeout_seconds,
        bind_scope: "all",
        reset_other_overrides: true,
        force_reauth: forceReauth,
      });
      await handleSessionUpdate(session);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setInspecting(false);
      setBusy(false);
    }
  };

  const handleSubmitAuthCallback = async () => {
    if (!activeSession) return;
    const trimmed = callbackInput.trim();
    if (!trimmed) {
      onError("请粘贴授权后获得的授权码或完整回调 URL");
      return;
    }
    setBusy(true);
    try {
      const updated = await api.submitAcpAuthInput(activeSession.session_id, trimmed);
      setCallbackInput("");
      await handleSessionUpdate(updated);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCancelAuthSession = async () => {
    if (!activeSession) return;
    setBusy(true);
    try {
      const canceled = await api.cancelAcpAuthSession(activeSession.session_id);
      setActiveSession(null);
      setCallbackInput("");
      if (canceled.state === "canceled") {
        setNotice(`已取消 @${canceled.agent_id} 的授权。`);
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCopyAuthUrl = async (url: string) => {
    try {
      await navigator.clipboard?.writeText(url);
      setCopiedUrl(true);
      window.setTimeout(() => setCopiedUrl(false), 2000);
    } catch {
      onError("无法访问剪贴板，请直接点击“打开官方授权页面”按钮");
    }
  };

  const handleInstantBotChange = async (botId: string, encoded: string) => {
    const decoded = decodeBotSelectValue(encoded);
    setBusy(true);
    setNotice(null);
    try {
      const updated = await api.updateAcpBindings({
        bot_bindings: { [botId]: decoded },
      });
      applyLoadedStatus(updated);
      await onChanged();
      setNotice(
        decoded.mode === "inherit"
          ? `已将 @${botId} 切回跟随全局默认。`
          : decoded.mode === "acp"
            ? `已立即将 @${botId} 绑定到 ACP @${decoded.agent_id || updated.default_agent || "default"}。`
            : `已将 @${botId} 切换为 ${decoded.mode}。`,
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleToggleGlobal = async (enabled: boolean, targetAgentId: string | null) => {
    setBusy(true);
    setNotice(null);
    try {
      const updated = await api.updateAcpBindings({
        global_binding: { enabled, agent_id: enabled ? targetAgentId : null },
        ...(enabled
          ? {
              bot_bindings: Object.fromEntries(
                botRows.map((b) => [b.bot_id, { mode: "inherit" as const, agent_id: null }]),
              ),
            }
          : {}),
      });
      applyLoadedStatus(updated);
      await onChanged();
      setNotice(
        enabled
          ? `已开启全局统一 ACP：全团队 Bot 现已统一使用 @${updated.global_binding?.effective_agent_id || targetAgentId}。`
          : "已关闭全局统一 ACP。",
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleProbe = async (targetId: string) => {
    setBusy(true);
    setNotice(null);
    try {
      const result = await api.probeAcpAgent(targetId, { handshake: true });
      setProbes((prev) => ({ ...prev, [targetId]: result }));
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRevokeAgent = async (targetId: string) => {
    setBusy(true);
    setNotice(null);
    try {
      const updated = await api.revokeAcpAgent(targetId);
      applyLoadedStatus(updated);
      await onChanged();
      setNotice(`已撤销 @${targetId} 的官方授权凭证。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteAgent = async (targetId: string) => {
    setBusy(true);
    setNotice(null);
    try {
      const updated = await api.deleteAcpAgent(targetId);
      applyLoadedStatus(updated);
      await onChanged();
      if (agentId === targetId) resetWizard();
      setNotice(`已移除账号 @${targetId}。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  // Advanced / legacy manual override save (strictly inside collapsed <details>)
  const handleAdvancedCompatibilitySubmit = async (e: FormEvent) => {
    e.preventDefault();
    let parsedCmd: string[];
    try {
      parsedCmd = splitCommandLine(commandText.trim());
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
      return;
    }
    if (!agentId.trim() || !name.trim() || parsedCmd.length === 0) {
      onError("请填写账号 ID、显示名称和完整启动命令");
      return;
    }
    const parsedTimeout = Number(timeoutSeconds);
    if (!Number.isFinite(parsedTimeout) || parsedTimeout <= 0) {
      onError("超时时间必须是大于 0 的数字");
      return;
    }

    const envMap: Record<string, string> = {};
    const preserveKeys: string[] = [];
    for (const row of extraEnvRows) {
      const cleanKey = row.key.trim();
      if (!cleanKey) continue;
      if (row.preserved && !row.value) {
        preserveKeys.push(cleanKey);
      } else if (row.value) {
        envMap[cleanKey] = row.value;
      }
    }
    const passthroughEnv = passthroughText
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);

    setBusy(true);
    setNotice(null);
    try {
      const res = await api.quickSetupAcp({
        agent: {
          agent_id: agentId.trim(),
          name: name.trim(),
          command: parsedCmd,
          env: envMap,
          preserve_env_keys: preserveKeys,
          passthrough_env: passthroughEnv,
          mode: mode.trim() || null,
          model: model.trim() || null,
          permission_policy: permissionPolicy,
          timeout_seconds: parsedTimeout,
          set_default: bindScope === "all",
        },
        bind_scope: bindScope,
        bot_ids: bindScope === "selected" ? selectedBotIds : [],
        reset_other_overrides: bindScope === "all",
        verify_handshake: true,
      });
      applyLoadedStatus(res.status);
      setProbes((prev) => ({ ...prev, [agentId.trim()]: res.probe }));
      await onChanged();
      if (res.probe.ok) {
        setNotice(`高级配置已保存并验证通过（@${agentId.trim()}）。`);
      } else {
        setNotice(`高级配置已保存：${formatProbeMessage(res.probe)}`);
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const agents = status?.agents ?? [];
  const globalActiveId = status?.global_binding?.enabled
    ? status.global_binding.effective_agent_id || status.default_agent
    : null;
  const officialMethods = useMemo(
    () => (inspectResult?.auth_methods ?? []).filter((m) => !m.is_api_key),
    [inspectResult],
  );

  let parsedWizardCmd: string[] = [];
  try {
    parsedWizardCmd = commandText.trim() ? splitCommandLine(commandText.trim()) : [];
  } catch {
    parsedWizardCmd = [];
  }

  const renderBindScopePicker = (title: string) => (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      <div className="field-label">{title}</div>
      <div className="segmented" role="group" aria-label="绑定范围">
        <button type="button" aria-pressed={bindScope === "all"} onClick={() => setBindScope("all")}>
          授权后自动给全部 Bot 使用（推荐）
        </button>
        <button type="button" aria-pressed={bindScope === "selected"} onClick={() => setBindScope("selected")}>
          仅绑定选中的 Bot
        </button>
        <button type="button" aria-pressed={bindScope === "none"} onClick={() => setBindScope("none")}>
          仅注册凭证
        </button>
      </div>
      {bindScope === "selected" ? (
        <div className="row-inline" style={{ gap: 8 }}>
          {botRows.map((bot) => {
            const checked = selectedBotIds.includes(bot.bot_id);
            return (
              <label
                key={bot.bot_id}
                className="btn"
                style={{
                  background: checked ? "var(--bg-hover)" : "var(--bg-surface)",
                  borderColor: checked ? "var(--brand)" : "var(--border)",
                }}
              >
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={(e) => {
                    if (e.target.checked) {
                      setSelectedBotIds((prev) => Array.from(new Set([...prev, bot.bot_id])));
                    } else {
                      setSelectedBotIds((prev) => prev.filter((id) => id !== bot.bot_id));
                    }
                  }}
                />
                <span>
                  {bot.name} (@{bot.bot_id})
                </span>
              </label>
            );
          })}
        </div>
      ) : null}
    </div>
  );

  return (
    <div className="stream-column" style={{ gap: 14 }}>
      {notice ? (
        <div
          className="card row-inline"
          style={{
            justifyContent: "space-between",
            background: notice.includes("未通过") || notice.includes("失败") ? "var(--warn-bg)" : "var(--ok-bg)",
            color: notice.includes("未通过") || notice.includes("失败") ? "var(--warn-fg)" : "var(--ok-fg)",
            borderColor: "transparent",
          }}
        >
          <span className="row-inline" style={{ fontSize: "0.84rem", fontWeight: 600 }}>
            {notice.includes("未通过") || notice.includes("失败") ? (
              <AlertTriangle size={15} aria-hidden="true" />
            ) : (
              <CheckCircle2 size={15} aria-hidden="true" />
            )}
            <span>{notice}</span>
          </span>
        </div>
      ) : null}

      {status?.error ? (
        <div className="approval-card" style={{ marginTop: 0, fontSize: "0.84rem" }}>
          ACP 状态提示：{status.error}
        </div>
      ) : null}

      {/* Part A: Team Overview + Instant Bot Binding + Registered Credentials */}
      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <div className="row-inline" style={{ justifyContent: "space-between", alignItems: "center" }}>
          <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
            <div className="row-inline" style={{ fontWeight: 700, fontSize: "0.95rem" }}>
              <Globe2 size={16} aria-hidden="true" />
              <span>当前全团队连接状态</span>
              {globalActiveId ? (
                <span className="badge completed mono">已统一使用 @{globalActiveId}</span>
              ) : (
                <span className="badge">尚未全局统一</span>
              )}
            </div>
            <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
              {globalActiveId
                ? `Analyst、Coder、Reviewer 及后续新建 Bot 默认共用 @${globalActiveId} 的已授权凭证；也可随时在下框独立切换。`
                : "完成官方 ACP 授权后，DeepHeart 会自动生成凭证并注册给全部 Bot 使用（无需任何 API Key）。"}
            </div>
          </div>

          <div className="row-inline" style={{ gap: 6 }}>
            {status?.global_binding?.enabled ? (
              <button
                type="button"
                className="btn"
                disabled={busy}
                onClick={() => void handleToggleGlobal(false, null)}
              >
                关闭全局统一
              </button>
            ) : null}
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy}
              onClick={() => {
                userToggledWizardRef.current = true;
                if (wizardOpen) {
                  setWizardOpen(false);
                } else {
                  resetWizard();
                  setWizardOpen(true);
                }
              }}
            >
              <Plus size={14} aria-hidden="true" />
              {wizardOpen ? "收起授权向导" : agents.length > 0 ? "授权新引擎" : "开始官方授权接入"}
            </button>
          </div>
        </div>

        {/* Instant Inline Bot Binding Row */}
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
            gap: 8,
          }}
        >
          {botRows.map((bot) => {
            const info = status?.bot_bindings?.[bot.bot_id];
            const isCodingRole = bot.bot_id === "coder" || bot.bot_id === "reviewer";
            const currentValue = info ? encodeBotSelectValue(info.mode, info.agent_id) : "inherit";
            const effectiveText = info
              ? info.effective_engine === "acp"
                ? `acp:${info.effective_agent_id || status?.default_agent || "default"}`
                : info.effective_engine
              : isCodingRole
                ? "codex"
                : "direct";
            const lockedByEnv = Boolean(info?.overridden_by_env);

            return (
              <div
                key={bot.bot_id}
                style={{
                  background: "var(--bg-elevated)",
                  border: "1px solid var(--border)",
                  borderRadius: "var(--radius-md)",
                  padding: "9px 11px",
                  display: "flex",
                  flexDirection: "column",
                  gap: 6,
                }}
              >
                <div className="row-inline" style={{ justifyContent: "space-between" }}>
                  <span style={{ fontWeight: 700, fontSize: "0.84rem" }}>
                    {bot.name}{" "}
                    <span className="mono" style={{ fontSize: "0.73rem", color: "var(--text-muted)" }}>
                      @{bot.bot_id}
                    </span>
                  </span>
                  <span className={`badge mono ${info?.effective_engine === "acp" ? "completed" : ""}`}>
                    {effectiveText}
                  </span>
                </div>

                <select
                  className="select"
                  aria-label={`${bot.bot_id} 快捷绑定`}
                  value={currentValue}
                  disabled={busy || lockedByEnv}
                  onChange={(e) => void handleInstantBotChange(bot.bot_id, e.target.value)}
                >
                  <option value="inherit">
                    跟随全局 ({globalActiveId ? `@${globalActiveId}` : isCodingRole ? "codex" : "direct"})
                  </option>
                  {agents.map((ag) => (
                    <option key={ag.agent_id} value={`acp:${ag.agent_id}`}>
                      绑定 ACP: @{ag.agent_id} ({ag.name})
                    </option>
                  ))}
                  {isCodingRole ? (
                    <>
                      <option value="codex">原生 Codex CLI</option>
                      <option value="claude">原生 Claude CLI</option>
                      <option value="agy">原生 AGY CLI</option>
                    </>
                  ) : (
                    <option value="direct">直连模型 API (direct)</option>
                  )}
                </select>
              </div>
            );
          })}
        </div>

        {/* Registered ACP Credentials / Accounts */}
        {agents.length > 0 ? (
          <div style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 2 }}>
            <div className="field-label" style={{ color: "var(--text-muted)" }}>
              已注册的 ACP 授权凭证 ({agents.length})
            </div>
            {agents.map((ag) => {
              const probe = probes[ag.agent_id];
              const isGlobal = globalActiveId === ag.agent_id;
              const isAuthorizedReady = Boolean(ag.authorized && ag.authorization && ag.available && !ag.has_broken_env);
              return (
                <div
                  key={ag.agent_id}
                  style={{
                    background: "var(--bg-elevated)",
                    border: `1px solid ${isAuthorizedReady && isGlobal ? "var(--ok-fg)" : "var(--border)"}`,
                    borderRadius: "var(--radius-md)",
                    padding: "10px 12px",
                    display: "flex",
                    flexDirection: "column",
                    gap: 8,
                  }}
                >
                  <div className="row-inline" style={{ justifyContent: "space-between", alignItems: "center" }}>
                    <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                      <div className="row-inline" style={{ gap: 6, flexWrap: "wrap" }}>
                        <Plug size={14} aria-hidden="true" />
                        <span style={{ fontWeight: 700, fontSize: "0.88rem" }}>{ag.name}</span>
                        <span className="mono" style={{ fontSize: "0.75rem", color: "var(--text-muted)" }}>
                          @{ag.agent_id}
                        </span>
                        {isGlobal ? <span className="badge promoted">全团队共用中</span> : null}
                        {isAuthorizedReady && ag.authorization ? (
                          <>
                            <span className="badge completed">已授权 · 凭证已注册</span>
                            <span className="badge mono">凭证 {ag.authorization.credential_id}</span>
                          </>
                        ) : (
                          <span className="badge paused">待授权</span>
                        )}
                      </div>
                      <div className="mono" style={{ fontSize: "0.74rem", color: "var(--text-muted)" }}>
                        {isAuthorizedReady && ag.authorization
                          ? `${ag.authorization.agent_name ?? ag.executable} · 授权方式: ${ag.authorization.auth_method_name}`
                          : `${formatCommandArgv(ag.command_argv)} · 完成官方 ACP 授权后自动生成凭证`}
                      </div>
                    </div>

                    <div className="row-inline" style={{ gap: 6, flexWrap: "wrap" }}>
                      {!isAuthorizedReady && ag.editable ? (
                        <button
                          type="button"
                          className="btn btn-primary"
                          disabled={busy}
                          onClick={() => void handleQuickAuthorizeExisting(ag, false)}
                        >
                          <KeyRound size={13} aria-hidden="true" />
                          立即授权并自动注册给全部 Bot
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="btn btn-primary"
                          disabled={busy || isGlobal}
                          onClick={() => void handleToggleGlobal(true, ag.agent_id)}
                        >
                          {isGlobal ? "已给全部 Bot 用" : "一键给全部 Bot 用"}
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn"
                        disabled={busy}
                        onClick={() => void handleProbe(ag.agent_id)}
                      >
                        <ShieldCheck size={13} aria-hidden="true" />
                        验证连接
                      </button>
                      {isAuthorizedReady && ag.editable ? (
                        <>
                          <button
                            type="button"
                            className="btn"
                            disabled={busy}
                            onClick={() => void handleQuickAuthorizeExisting(ag, true)}
                          >
                            重新授权
                          </button>
                          <button
                            type="button"
                            className="btn"
                            disabled={busy}
                            onClick={() => void handleRevokeAgent(ag.agent_id)}
                          >
                            撤销授权
                          </button>
                        </>
                      ) : null}
                      {ag.editable ? (
                        <button
                          type="button"
                          className="btn btn-danger"
                          disabled={busy}
                          onClick={() => void handleDeleteAgent(ag.agent_id)}
                        >
                          <Trash2 size={13} aria-hidden="true" />
                          删除
                        </button>
                      ) : null}
                    </div>
                  </div>

                  {probe ? (
                    <div
                      style={{
                        fontSize: "0.78rem",
                        padding: "7px 10px",
                        borderRadius: "var(--radius-sm)",
                        background: probe.ok ? "var(--ok-bg)" : "var(--error-bg)",
                        color: probe.ok ? "var(--ok-fg)" : "var(--error-fg)",
                      }}
                    >
                      {formatProbeMessage(probe)}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        ) : null}
      </div>

      {/* Part B: Zero-Key Official ACP Authorization & Credential Registration */}
      {wizardOpen ? (
        <div className="card" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
          <div className="row-inline" style={{ justifyContent: "space-between" }}>
            <div className="row-inline" style={{ fontWeight: 700, fontSize: "0.96rem" }}>
              <Sparkles size={16} aria-hidden="true" />
              <span>官方 ACP 授权接入（无需手填 API Key，授权后自动注册凭证给全部 Bot）</span>
            </div>
            <div className="row-inline" style={{ gap: 6 }}>
              <button
                type="button"
                className="btn"
                disabled={discovering || busy}
                onClick={() => void refreshAll()}
              >
                <RefreshCw size={13} aria-hidden="true" />
                {discovering ? "扫描中..." : "重新扫描本机"}
              </button>
              {agents.length > 0 ? (
                <button
                  type="button"
                  className="btn"
                  onClick={() => {
                    userToggledWizardRef.current = true;
                    setWizardOpen(false);
                    setActiveSession(null);
                  }}
                >
                  收起
                </button>
              ) : null}
            </div>
          </div>

          {/* Step 1: Select Discovered Engine */}
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            <div className="field-label">第 1 步 · 选择已检测到的 ACP 引擎</div>
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "repeat(auto-fit, minmax(210px, 1fr))",
                gap: 8,
              }}
            >
              {providers.map((provider) => {
                const badge = detectionBadge(provider.detection_mode);
                const active = selectedProviderId === provider.provider_id;
                return (
                  <button
                    key={provider.provider_id}
                    type="button"
                    onClick={() => selectDiscoveredProvider(provider)}
                    style={{
                      textAlign: "left",
                      padding: "10px 12px",
                      borderRadius: "var(--radius-md)",
                      border: `1px solid ${active ? "var(--brand)" : "var(--border)"}`,
                      background: active ? "var(--bg-hover)" : "var(--bg-elevated)",
                      display: "flex",
                      flexDirection: "column",
                      gap: 4,
                    }}
                  >
                    <div className="row-inline" style={{ justifyContent: "space-between", width: "100%" }}>
                      <span style={{ fontWeight: 700, fontSize: "0.84rem" }}>{provider.name}</span>
                      <span className={`badge ${badge.tone}`}>{badge.text}</span>
                    </div>
                    <div style={{ fontSize: "0.73rem", color: "var(--text-muted)" }}>{provider.description}</div>
                    {!provider.detected ? (
                      <div className="mono" style={{ fontSize: "0.69rem", color: "var(--text-muted)" }}>
                        安装提示: {provider.install_hint}
                      </div>
                    ) : null}
                  </button>
                );
              })}
              <button
                type="button"
                onClick={selectCustomProvider}
                style={{
                  textAlign: "left",
                  padding: "10px 12px",
                  borderRadius: "var(--radius-md)",
                  border: `1px solid ${selectedProviderId === "custom" ? "var(--brand)" : "var(--border)"}`,
                  background: selectedProviderId === "custom" ? "var(--bg-hover)" : "var(--bg-elevated)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 4,
                }}
              >
                <div className="row-inline" style={{ justifyContent: "space-between", width: "100%" }}>
                  <span style={{ fontWeight: 700, fontSize: "0.84rem" }}>自定义 ACP 命令</span>
                  <span className="badge">高级</span>
                </div>
                <div style={{ fontSize: "0.73rem", color: "var(--text-muted)" }}>
                  填写任意兼容 Agent Client Protocol 的启动命令并握手检测
                </div>
              </button>
            </div>
          </div>

          {selectedProviderId === "custom" ? (
            <div className="grid-2" style={{ alignItems: "end" }}>
              <label className="field">
                <span className="field-label">账号标识 ID</span>
                <input
                  className="input mono"
                  aria-label="自定义账号 ID"
                  placeholder="如 my-agent"
                  value={agentId}
                  onChange={(e) => setAgentId(e.target.value)}
                />
              </label>
              <label className="field">
                <span className="field-label">显示名称</span>
                <input
                  className="input"
                  aria-label="自定义显示名称"
                  placeholder="如 My ACP Agent"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
              </label>
              <label className="field" style={{ gridColumn: "1 / -1" }}>
                <span className="field-label">启动命令</span>
                <div className="row-inline" style={{ gap: 8, flexWrap: "nowrap" }}>
                  <input
                    className="input mono"
                    aria-label="自定义启动命令"
                    placeholder="例如 /usr/local/bin/my-agent acp"
                    value={commandText}
                    onChange={(e) => setCommandText(e.target.value)}
                  />
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={inspecting || !agentId.trim() || parsedWizardCmd.length === 0}
                    onClick={() => void runInspect(agentId.trim(), parsedWizardCmd)}
                  >
                    握手探测授权方式
                  </button>
                </div>
              </label>
            </div>
          ) : null}

          {/* Inspecting state */}
          {inspecting ? (
            <div
              className="row-inline"
              style={{
                padding: "10px 12px",
                borderRadius: "var(--radius-md)",
                background: "var(--bg-elevated)",
                border: "1px solid var(--border)",
                fontSize: "0.83rem",
              }}
            >
              <RefreshCw size={14} aria-hidden="true" />
              <span>正在连接 {name || agentId} 并查询官方 ACP 授权能力...</span>
            </div>
          ) : null}

          {/* Live ACP Inspect & Authorization Options */}
          {!inspecting && inspectResult && !activeSession ? (
            <div
              style={{
                display: "flex",
                flexDirection: "column",
                gap: 12,
                padding: "12px 14px",
                borderRadius: "var(--radius-md)",
                background: "var(--bg-elevated)",
                border: "1px solid var(--border)",
              }}
            >
              <div className="row-inline" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
                <div className="row-inline" style={{ gap: 8 }}>
                  <span style={{ fontWeight: 700, fontSize: "0.88rem" }}>
                    {inspectResult.agent_name
                      ? `${inspectResult.agent_name}${inspectResult.agent_version ? ` v${inspectResult.agent_version}` : ""}`
                      : name || inspectResult.agent_id}
                  </span>
                  {inspectResult.authenticated ? (
                    <span className="badge completed">本机已授权 · 可直接签发凭证</span>
                  ) : inspectResult.auth_required ? (
                    <span className="badge paused">需要官方账号授权</span>
                  ) : (
                    <span className="badge">握手未就绪</span>
                  )}
                </div>
                <span className="mono" style={{ fontSize: "0.73rem", color: "var(--text-muted)" }}>
                  {formatCommandArgv(inspectResult.resolved_command)}
                </span>
              </div>

              {!inspectResult.executable_ok || !inspectResult.handshake_ok ? (
                <div
                  style={{
                    fontSize: "0.82rem",
                    padding: "8px 10px",
                    borderRadius: "var(--radius-sm)",
                    background: "var(--error-bg)",
                    color: "var(--error-fg)",
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    gap: 8,
                  }}
                >
                  <span>{inspectResult.detail ?? "无法完成 ACP 握手，请确认引擎已在本机安装"}</span>
                  <button
                    type="button"
                    className="btn"
                    onClick={() => void runInspect(inspectResult.agent_id, parsedWizardCmd)}
                  >
                    重试握手探测
                  </button>
                </div>
              ) : inspectResult.authenticated ? (
                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  <div
                    style={{
                      fontSize: "0.82rem",
                      padding: "8px 10px",
                      borderRadius: "var(--radius-sm)",
                      background: "var(--ok-bg)",
                      color: "var(--ok-fg)",
                    }}
                  >
                    已检测到本机有效登录态，可立即生成 DeepHeart 授权凭证并绑定给所有 Bot 使用。
                  </div>

                  {renderBindScopePicker("第 2 步 · 凭证生效范围")}

                  <div className="row-inline" style={{ justifyContent: "flex-end" }}>
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={busy}
                      onClick={() =>
                        void handleStartAuth({
                          targetAgentId: agentId.trim() || inspectResult.agent_id,
                          targetName: name.trim() || inspectResult.agent_name || inspectResult.agent_id,
                          targetCommand: inspectResult.resolved_command,
                          methodId: null,
                          forceReauth: false,
                          policy: permissionPolicy,
                          scope: bindScope,
                        })
                      }
                    >
                      {busy
                        ? "正在签发凭证..."
                        : bindScope === "all"
                          ? "自动生成凭证注册并启用给全部 Bot"
                          : "自动生成凭证并完成绑定"}
                    </button>
                  </div>
                </div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                  <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                    <div className="field-label">第 2 步 · 选择官方 ACP 授权方式（无需填写 API Key）</div>
                    {officialMethods.length > 0 ? (
                      <div
                        style={{
                          display: "grid",
                          gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
                          gap: 8,
                        }}
                      >
                        {officialMethods.map((method) => {
                          const selected = selectedMethodId === method.id;
                          return (
                            <button
                              key={method.id}
                              type="button"
                              onClick={() => setSelectedMethodId(method.id)}
                              style={{
                                textAlign: "left",
                                padding: "9px 11px",
                                borderRadius: "var(--radius-md)",
                                border: `1px solid ${selected ? "var(--brand)" : "var(--border)"}`,
                                background: selected ? "var(--bg-hover)" : "var(--bg-surface)",
                                display: "flex",
                                flexDirection: "column",
                                gap: 4,
                              }}
                            >
                              <div className="row-inline" style={{ justifyContent: "space-between", width: "100%" }}>
                                <span style={{ fontWeight: 700, fontSize: "0.83rem" }}>{method.name}</span>
                                <span className={`badge ${method.recommended ? "completed" : ""}`}>
                                  {method.recommended ? "推荐" : method.kind === "terminal" ? "浏览器回调" : "协议直连"}
                                </span>
                              </div>
                              {method.description ? (
                                <div style={{ fontSize: "0.72rem", color: "var(--text-muted)" }}>
                                  {method.description}
                                </div>
                              ) : null}
                            </button>
                          );
                        })}
                      </div>
                    ) : (
                      <div className="field-hint">
                        该引擎当前未返回交互式 OAuth 授权方法，可点击下方「高级选项」检查兼容配置。
                      </div>
                    )}
                  </div>

                  {renderBindScopePicker("第 3 步 · 授权后凭证生效范围")}

                  <div className="row-inline" style={{ justifyContent: "flex-end" }}>
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={busy || officialMethods.length === 0 || !selectedMethodId}
                      onClick={() =>
                        void handleStartAuth({
                          targetAgentId: agentId.trim() || inspectResult.agent_id,
                          targetName: name.trim() || inspectResult.agent_name || inspectResult.agent_id,
                          targetCommand: inspectResult.resolved_command,
                          methodId: selectedMethodId,
                          forceReauth: true,
                          policy: permissionPolicy,
                          scope: bindScope,
                        })
                      }
                    >
                      <KeyRound size={14} aria-hidden="true" />
                      {busy ? "正在启动官方授权..." : "开始官方授权并自动注册凭证"}
                    </button>
                  </div>
                </div>
              )}
            </div>
          ) : null}

          {/* Interactive Official Authorization Session Card */}
          {activeSession ? (
            <div
              role="region"
              aria-label="官方 ACP 授权会话"
              style={{
                display: "flex",
                flexDirection: "column",
                gap: 12,
                padding: "14px 16px",
                borderRadius: "var(--radius-md)",
                background: "var(--bg-elevated)",
                border: "1px solid var(--brand)",
              }}
            >
              <div className="row-inline" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
                <div className="row-inline" style={{ gap: 8 }}>
                  <KeyRound size={15} aria-hidden="true" />
                  <span style={{ fontWeight: 700, fontSize: "0.9rem" }}>
                    正在授权 {activeSession.agent_name}（{activeSession.method_name}）
                  </span>
                  <span className={`badge ${activeSession.state === "failed" ? "paused" : "completed"}`}>
                    {authSessionStatusLabel(activeSession)}
                  </span>
                </div>
                <button
                  type="button"
                  className="btn"
                  disabled={busy}
                  onClick={() => void handleCancelAuthSession()}
                >
                  取消授权
                </button>
              </div>

              {activeSession.auth_url ? (
                <div
                  style={{
                    padding: "10px 12px",
                    borderRadius: "var(--radius-md)",
                    background: "var(--bg-surface)",
                    border: "1px solid var(--border)",
                    display: "flex",
                    flexDirection: "column",
                    gap: 8,
                  }}
                >
                  <div style={{ fontSize: "0.82rem", fontWeight: 600 }}>
                    步骤 1：点击下方按钮打开官方登录页并同意授权
                  </div>
                  <div className="row-inline" style={{ gap: 8, flexWrap: "wrap" }}>
                    <a
                      className="btn btn-primary"
                      href={activeSession.auth_url}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      <ExternalLink size={14} aria-hidden="true" />
                      打开官方授权页面 ↗
                    </a>
                    <button
                      type="button"
                      className="btn"
                      onClick={() => void handleCopyAuthUrl(activeSession.auth_url!)}
                    >
                      <Copy size={13} aria-hidden="true" />
                      {copiedUrl ? "已复制链接" : "复制授权链接"}
                    </button>
                  </div>
                </div>
              ) : null}

              {activeSession.awaiting_input ? (
                <div
                  style={{
                    padding: "10px 12px",
                    borderRadius: "var(--radius-md)",
                    background: "var(--bg-surface)",
                    border: "1px solid var(--border)",
                    display: "flex",
                    flexDirection: "column",
                    gap: 8,
                  }}
                >
                  <div style={{ fontSize: "0.82rem", fontWeight: 600 }}>
                    步骤 2：粘贴浏览器完成授权后获得的授权码或完整回调 URL
                  </div>
                  <div className="row-inline" style={{ gap: 8, flexWrap: "nowrap" }}>
                    <input
                      className="input mono"
                      aria-label="授权回调地址或授权码"
                      placeholder="粘贴授权码或回调 URL（提交后仅传给官方子进程交换凭证，不会记录）"
                      value={callbackInput}
                      onChange={(e) => setCallbackInput(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          void handleSubmitAuthCallback();
                        }
                      }}
                    />
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={busy || !callbackInput.trim()}
                      onClick={() => void handleSubmitAuthCallback()}
                    >
                      提交授权并自动注册给全部 Bot
                    </button>
                  </div>
                </div>
              ) : null}

              {activeSession.state === "failed" && activeSession.error ? (
                <div
                  style={{
                    padding: "9px 12px",
                    borderRadius: "var(--radius-sm)",
                    background: "var(--error-bg)",
                    color: "var(--error-fg)",
                    fontSize: "0.82rem",
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    gap: 8,
                  }}
                >
                  <span>{activeSession.error}</span>
                  <button
                    type="button"
                    className="btn"
                    onClick={() =>
                      void handleStartAuth({
                        targetAgentId: activeSession.agent_id,
                        targetName: activeSession.agent_name,
                        targetCommand: inspectResult?.resolved_command ?? parsedWizardCmd,
                        methodId: activeSession.method_id,
                        forceReauth: true,
                        policy: permissionPolicy,
                        scope: activeSession.bind_scope,
                      })
                    }
                  >
                    重新发起授权
                  </button>
                </div>
              ) : null}

              {activeSession.logs.length > 0 ? (
                <details>
                  <summary
                    className="row-inline"
                    style={{
                      cursor: "pointer",
                      fontSize: "0.76rem",
                      color: "var(--text-muted)",
                      userSelect: "none",
                    }}
                  >
                    <ChevronRight size={13} aria-hidden="true" />
                    <span>查看授权过程日志（{activeSession.logs.length} 行，已自动脱敏）</span>
                  </summary>
                  <pre
                    className="mono"
                    style={{
                      marginTop: 6,
                      padding: 8,
                      borderRadius: "var(--radius-sm)",
                      background: "var(--bg-surface)",
                      fontSize: "0.72rem",
                      whiteSpace: "pre-wrap",
                      maxHeight: 160,
                      overflowY: "auto",
                    }}
                  >
                    {activeSession.logs.join("\n")}
                  </pre>
                </details>
              ) : null}
            </div>
          ) : null}

          {/* Strictly Collapsed Advanced / Legacy Compatibility Options */}
          <details>
            <summary
              className="row-inline"
              style={{
                cursor: "pointer",
                fontSize: "0.79rem",
                fontWeight: 600,
                color: "var(--text-muted)",
                userSelect: "none",
              }}
            >
              <ChevronRight size={14} aria-hidden="true" />
              <span>高级选项（命令覆盖、权限策略、模型与兼容模式）</span>
            </summary>

            <form
              onSubmit={handleAdvancedCompatibilitySubmit}
              style={{
                marginTop: 10,
                padding: 12,
                borderRadius: "var(--radius-md)",
                background: "var(--bg-elevated)",
                border: "1px solid var(--border)",
                display: "flex",
                flexDirection: "column",
                gap: 10,
              }}
            >
              <div className="grid-2">
                <label className="field">
                  <span className="field-label">账号标识 ID</span>
                  <input
                    className="input mono"
                    value={agentId}
                    onChange={(e) => setAgentId(e.target.value)}
                  />
                </label>
                <label className="field">
                  <span className="field-label">显示名称</span>
                  <input className="input" value={name} onChange={(e) => setName(e.target.value)} />
                </label>
              </div>
              <label className="field">
                <span className="field-label">完整启动命令</span>
                <input
                  className="input mono"
                  value={commandText}
                  onChange={(e) => setCommandText(e.target.value)}
                />
              </label>
              <div className="grid-2">
                <label className="field">
                  <span className="field-label">编码权限策略（Analyst/Reviewer 强制只读）</span>
                  <select
                    className="select"
                    value={permissionPolicy}
                    onChange={(e) => setPermissionPolicy(e.target.value as AcpPermissionPolicy)}
                  >
                    <option value="allow_all">允许工具执行 (allow_all)</option>
                    <option value="allow_read">仅允许只读与搜索 (allow_read)</option>
                    <option value="deny_all">全部拒绝 (deny_all)</option>
                  </select>
                </label>
                <label className="field">
                  <span className="field-label">单轮超时秒数</span>
                  <input
                    className="input mono"
                    type="number"
                    min={1}
                    max={7200}
                    value={timeoutSeconds}
                    onChange={(e) => setTimeoutSeconds(e.target.value)}
                  />
                </label>
              </div>
              <div className="grid-2">
                <label className="field">
                  <span className="field-label">模型覆盖（可选）</span>
                  <input
                    className="input mono"
                    placeholder="留空则使用 ACP 默认模型"
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                  />
                </label>
                <label className="field">
                  <span className="field-label">会话模式覆盖（可选）</span>
                  <input
                    className="input mono"
                    placeholder="如 code"
                    value={mode}
                    onChange={(e) => setMode(e.target.value)}
                  />
                </label>
              </div>
              <label className="field">
                <span className="field-label">透传宿主机环境变量名（可选，英文逗号分隔）</span>
                <input
                  className="input mono"
                  value={passthroughText}
                  onChange={(e) => setPassthroughText(e.target.value)}
                />
              </label>

              <div className="field" style={{ gap: 6 }}>
                <div className="row-inline" style={{ justifyContent: "space-between" }}>
                  <span className="field-label">高级兼容环境变量（仅自定义/私有网关需要）</span>
                  <button
                    type="button"
                    className="btn"
                    style={{ minHeight: 26, padding: "2px 8px", fontSize: "0.73rem" }}
                    onClick={() =>
                      setExtraEnvRows((prev) => [
                        ...prev,
                        { id: allocRowId(), key: "", value: "", preserved: false, reveal: false },
                      ])
                    }
                  >
                    + 添加变量
                  </button>
                </div>
                {extraEnvRows.map((row) => (
                  <div key={row.id} className="row-inline" style={{ gap: 6, flexWrap: "nowrap" }}>
                    <input
                      className="input mono"
                      placeholder="变量名"
                      value={row.key}
                      onChange={(e) =>
                        setExtraEnvRows((prev) =>
                          prev.map((item) =>
                            item.id === row.id ? { ...item, key: e.target.value, preserved: false } : item,
                          ),
                        )
                      }
                    />
                    <input
                      className="input mono"
                      type={row.reveal ? "text" : "password"}
                      placeholder={row.preserved ? "已保存，留空不变" : "变量值"}
                      value={row.value}
                      onChange={(e) =>
                        setExtraEnvRows((prev) =>
                          prev.map((item) => (item.id === row.id ? { ...item, value: e.target.value } : item)),
                        )
                      }
                    />
                    <button
                      type="button"
                      className="btn btn-icon"
                      aria-label={row.reveal ? "隐藏变量值" : "显示变量值"}
                      onClick={() =>
                        setExtraEnvRows((prev) =>
                          prev.map((item) => (item.id === row.id ? { ...item, reveal: !item.reveal } : item)),
                        )
                      }
                    >
                      {row.reveal ? <EyeOff size={13} aria-hidden="true" /> : <Eye size={13} aria-hidden="true" />}
                    </button>
                    <button
                      type="button"
                      className="btn btn-icon"
                      aria-label="删除变量"
                      onClick={() => setExtraEnvRows((prev) => prev.filter((item) => item.id !== row.id))}
                    >
                      <Trash2 size={13} aria-hidden="true" />
                    </button>
                  </div>
                ))}
              </div>

              <div className="row-inline" style={{ justifyContent: "flex-end" }}>
                <button type="submit" className="btn" disabled={busy}>
                  仅保存高级兼容配置
                </button>
              </div>
            </form>
          </details>
        </div>
      ) : null}
    </div>
  );
}
