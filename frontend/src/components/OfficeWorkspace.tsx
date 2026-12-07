import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  Archive,
  ArchiveRestore,
  BookOpen,
  CheckCircle2,
  Cpu,
  ExternalLink,
  GitBranch,
  HeartPulse,
  LayoutGrid,
  Pause,
  Play,
  Plus,
  Radio,
  RefreshCw,
  RotateCcw,
  RotateCw,
  Send,
  Sparkles,
  Star,
  Table2,
  Trash2,
  UserPlus,
  Wrench,
  KeyRound,
  MonitorPlay,
} from "lucide-react";
import { api } from "../api/client";
import type {
  BotDetail,
  ModelTier,
  OfficeBotSnapshot,
  OfficeBotState,
  OfficeLiveSnapshot,
  OfficePlaybookResponse,
} from "../api/types";
import { useI18n, type MessageKey } from "../state/i18n";
import { BotAvatar } from "./BotAvatar";
import { OfficeCharacter } from "./OfficeCharacter";
import { OfficeFloorPlan, type OfficeFilterMode } from "./OfficeFloorPlan";

type FilterMode = OfficeFilterMode;
type ViewMode = "rooms" | "table";
type PersonTab = "dispatch" | "coop" | "persona" | "logs";

interface OfficeWorkspaceProps {
  onSelectBot: (botId: string) => void;
  onOpenApprovals: () => void;
  onOpenCreateBot?: () => void;
  onRefreshBots?: () => void;
  onError: (message: string | null) => void;
}

const STATE_BADGE: Record<OfficeBotState, { textKey: MessageKey; toneClass: string }> = {
  working: { textKey: "office.badge.working", toneClass: "is-working" },
  evolving: { textKey: "office.badge.evolving", toneClass: "is-evolving" },
  queued: { textKey: "office.badge.queued", toneClass: "is-queued" },
  needs_boss: { textKey: "office.badge.needs_boss", toneClass: "is-boss" },
  slacking: { textKey: "office.badge.slacking", toneClass: "is-slacking" },
  sleeping: { textKey: "office.badge.sleeping", toneClass: "is-sleeping" },
  error: { textKey: "office.badge.error", toneClass: "is-error" },
  archived: { textKey: "office.badge.archived", toneClass: "is-archived" },
};

const ACTION_TYPE_LABEL: Record<string, string> = {
  post: "发帖输出",
  engage: "互动回复",
  browse: "网页逛逛",
  research: "深度调研",
  review: "数据复盘",
  evolve: "工具进化",
  strategy_pivot: "止损换道",
  build_tool: "造新工具",
  event: "事件响应",
  mail_event: "新邮件处理",
  delegate: "总管派单",
  delegate_exec: "专职接单",
  delegate_review: "回执验收",
  rest: "休息摸鱼",
  health_heal: "后台自修",
  health_alert: "生病告警",
  health_ok: "康复恢复",
};

const WAKE_SOURCE_LABEL: Record<string, string> = {
  event: "事件唤醒",
  delegation: "派单协作",
  heartbeat: "定时巡航",
  chat: "老板私聊",
};

const ACTION_LABEL_ZH: Record<string, string> = {
  started: "已启动",
  web_search: "联网搜索",
  browser_act: "交互操作网页",
  browser_read: "浏览网页",
  sandbox_code: "编写脚本",
  draft_article: "撰写长文",
  run_script: "执行脚本",
  install_deps: "安装依赖",
  manage_backlog: "更新待办",
  manage_experiment: "记录实验",
  update_playbook: "升级规范",
  evolve_tool: "优化工具",
  register_tool: "注册工具",
  delegate: "派发协作",
  request_approval: "发起审批",
};

function formatDurationZh(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}秒`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return `${m}分${rem}秒`;
  const h = Math.floor(m / 60);
  return `${h}小时${m % 60}分`;
}

const PROBE_KIND_LABEL: Record<string, string> = {
  http_feed: "HTTP / RSS",
  webhook: "Webhook",
  script: "沙箱脚本",
};

const DELEGATION_STATUS_LABEL: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  completed: "已完成回执",
  failed: "执行失败",
  cancelled: "已取消",
};

const ACTION_KIND_LABEL: Record<string, string> = {
  enable_heartbeat: "批准开启定时",
  create_specialist: "确认创建助手",
  enable_capability: "批准安装",
  grant_capability: "批准授权",
  retry_discovery: "批准重查能力",
  call_capability: "批准执行",
  review_record: "资料没问题，继续",
  sync_attachment: "确认同步附件",
  write_projects: "批准写入项目",
  check_projects: "只读核对项目",
};

const QUICK_PROMPT_PRESETS = [
  "巡检一次当前负责渠道的最新动态并向我汇报",
  "去全网调研今天值得跟进的 AI / 开源变现机会",
  "复盘最近 3 次动作数据并给出下一步优化建议",
];

const PLAYBOOK_TONE_PRESETS: { label: string; snippet: string }[] = [
  {
    label: "英文硬核工程师",
    snippet:
      "## Tone & Language (X Public Posts & Replies)\n- Write 100% idiomatic English from a 10+ year senior systems engineer perspective: concise, direct, grounded in latency/cost/trade-offs.\n- Zero Chinese and zero private-chat roleplay catchphrases in public posts.",
  },
  {
    label: "中文犀利吐槽",
    snippet:
      "## 发帖与评论语气\n- 公开帖与评论使用中文老程序员口吻：直击痛点、少废话、带真实对比数据或工程踩坑判断，禁止空洞吹捧。",
  },
  {
    label: "精简要点汇报",
    snippet:
      "## 汇报格式\n- 通知和汇总控制在 3–5 条精简要点内，先给结论和关键数据，再附可执行下一步建议。",
  },
  {
    label: "邮件过滤广告并总结正文",
    snippet:
      "## 新邮件处理规则\n- 收到 mail_arrival 事件后：账号安全/验证码/账单/订单/真人工作沟通必须提炼【发件人】【主题】【核心内容摘要】立刻通知老板；\n- 纯营销推广、订阅简报、促销广告在 answer 开头输出 `[SILENT] 广告推广已忽略` 进行静默过滤。",
  },
];

function resolveApproveLabel(actionKind: string | null, registryApproval: boolean): string {
  if (registryApproval && actionKind === "enable_capability") return "登记并以后允许";
  if (registryApproval && actionKind === "grant_capability") return "以后允许";
  return (actionKind && ACTION_KIND_LABEL[actionKind]) || "批准执行";
}

function formatCountdown(seconds: number | null): string {
  if (seconds == null) return "未开启";
  if (seconds <= 30) return "即将开工";
  const mins = Math.round(seconds / 60);
  if (mins < 60) return `${mins} 分钟后`;
  const hrs = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem > 0 ? `${hrs} 小时 ${rem} 分后` : `${hrs} 小时后`;
}

function formatClockTime(epochSeconds: number | null): string {
  if (!epochSeconds) return "—";
  const d = new Date(epochSeconds * 1000);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function formatPolicyHint(policy?: { interactive_ttl_seconds: number; approval_ttl_seconds: number }): string {
  const interHours = Math.max(1, Math.round((policy?.interactive_ttl_seconds ?? 7200) / 3600));
  const approvalHours = Math.max(1, Math.round((policy?.approval_ttl_seconds ?? 86400) / 3600));
  return `交互 ${interHours}h / 审批 ${approvalHours}h 超时自动取消 · 重复或已生效项自动清理`;
}

function isReadonlyEmployee(bot: OfficeBotSnapshot): boolean {
  return bot.bot_id !== "coder" && bot.bot_id !== "reviewer";
}

const BUILTIN_BOT_IDS = new Set(["coder", "reviewer", "analyst"]);

function canDeleteBot(bot: { bot_id: string; is_builtin?: boolean; can_delete?: boolean }): boolean {
  if (typeof bot.can_delete === "boolean") return bot.can_delete;
  if (typeof bot.is_builtin === "boolean") return !bot.is_builtin;
  return !BUILTIN_BOT_IDS.has(bot.bot_id);
}

export function OfficeWorkspace({
  onSelectBot,
  onOpenApprovals,
  onOpenCreateBot,
  onRefreshBots,
  onError,
}: OfficeWorkspaceProps) {
  const { t } = useI18n();
  const [snapshot, setSnapshot] = useState<OfficeLiveSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [selectedBotId, setSelectedBotId] = useState<string | null>(null);
  const [personTab, setPersonTab] = useState<PersonTab>("dispatch");
  const [filterMode, setFilterMode] = useState<FilterMode>("all");
  const [showArchived, setShowArchived] = useState(false);
  const [viewMode, setViewMode] = useState<ViewMode>("rooms");
  const [motionPaused, setMotionPaused] = useState(false);
  const [busyTaskId, setBusyTaskId] = useState<string | null>(null);
  const [confirmDeleteBotId, setConfirmDeleteBotId] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [clarifyInputs, setClarifyInputs] = useState<Record<string, string>>({});
  const [expandedRepairKey, setExpandedRepairKey] = useState<string | null>(null);
  const [repairCookies, setRepairCookies] = useState<Record<string, string>>({});
  const [repairToken, setRepairToken] = useState<Record<string, string>>({});
  const [repairImap, setRepairImap] = useState<Record<string, { account: string; secret: string }>>({});

  // Per-employee direct task & delegation state
  const [quickTaskText, setQuickTaskText] = useState("");
  const [delegationForm, setDelegationForm] = useState({
    to_bot_id: "auto-github",
    channel: "github",
    goal: "",
  });

  // Per-employee Persona & Tools state
  const [botDetail, setBotDetail] = useState<BotDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [personaDraft, setPersonaDraft] = useState<{
    duty: string;
    model_tier: ModelTier;
    system_prompt: string;
  }>({ duty: "", model_tier: "fast", system_prompt: "" });
  const [playbookData, setPlaybookData] = useState<OfficePlaybookResponse | null>(null);
  const [playbookDraft, setPlaybookDraft] = useState("");
  const [playbookReason, setPlaybookReason] = useState("");
  const [loadingPlaybook, setLoadingPlaybook] = useState(false);
  const loadedPlaybookKeyRef = useRef<string | null>(null);
  const [scheduleDraft, setScheduleDraft] = useState({ start: 9, end: 23, interval: 60 });

  // Channel probe add form
  const [showAddProbe, setShowAddProbe] = useState(false);
  const [probeForm, setProbeForm] = useState({
    probe_id: "",
    name: "",
    channel: "",
    kind: "http_feed" as "http_feed" | "webhook" | "script",
    target_bot_id: "dafeiyu",
    url: "",
    items_path: "",
    keywords: "",
    project: "",
    command: "",
    interval_seconds: 600,
    max_wakes_per_hour: 4,
  });
  const abortRef = useRef<AbortController | null>(null);

  const runOfficeAction = async (
    taskId: string,
    action: () => Promise<OfficeLiveSnapshot>,
    successMsg?: string,
  ) => {
    if (busyTaskId) return;
    setBusyTaskId(taskId);
    try {
      const next = await action();
      setSnapshot(next);
      onError(null);
      if (successMsg) setActionNotice(successMsg);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyTaskId(null);
    }
  };

  const loadSnapshot = useCallback(async () => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    try {
      const next = await api.getOfficeLive(ctrl.signal);
      setSnapshot(next);
      onError(null);
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [onError]);

  useEffect(() => {
    void loadSnapshot();
    const timer = window.setInterval(() => {
      if (!document.hidden) void loadSnapshot();
    }, 4000);
    const onVisible = () => {
      if (!document.hidden) void loadSnapshot();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
      abortRef.current?.abort();
    };
  }, [loadSnapshot]);

  const filteredBots = useMemo(() => {
    const list = snapshot?.bots ?? [];
    return list.filter((bot) => {
      if (!showArchived && bot.state === "archived") return false;
      if (filterMode === "working") {
        return bot.state === "working" || bot.state === "evolving" || bot.state === "queued";
      }
      if (filterMode === "slacking") {
        return bot.state === "slacking" || bot.state === "sleeping";
      }
      if (filterMode === "attention") {
        return bot.state === "needs_boss" || bot.state === "error";
      }
      return true;
    });
  }, [snapshot, filterMode, showArchived]);

  useEffect(() => {
    if (!filteredBots.length) return;
    if (!selectedBotId || !filteredBots.some((b) => b.bot_id === selectedBotId)) {
      const preferred =
        filteredBots.find((b) => b.bot_id === "dafeiyu") ||
        filteredBots.find((b) => b.is_working) ||
        filteredBots[0];
      setSelectedBotId(preferred.bot_id);
    }
  }, [filteredBots, selectedBotId]);

  const selectedBot = useMemo(() => {
    const list = snapshot?.bots ?? [];
    if (selectedBotId) {
      const matched = list.find((b) => b.bot_id === selectedBotId);
      if (matched) return matched;
    }
    return (
      filteredBots.find((b) => b.bot_id === "dafeiyu") ??
      filteredBots.find((b) => b.is_working) ??
      filteredBots[0] ??
      null
    );
  }, [snapshot, filteredBots, selectedBotId]);

  // Clear stale transient notice when switching employees
  useEffect(() => {
    setActionNotice(null);
    setConfirmDeleteBotId(null);
    if (!selectedBot) return;
    if (selectedBot.heartbeat) {
      setScheduleDraft({
        start: selectedBot.heartbeat.active_start_hour,
        end: selectedBot.heartbeat.active_end_hour,
        interval: selectedBot.heartbeat.interval_minutes,
      });
    }
    if (selectedBot.bot_id !== "dafeiyu") {
      setDelegationForm((prev) => ({
        ...prev,
        to_bot_id: selectedBot.bot_id,
        channel: selectedBot.bot_id.replace(/^auto-/, "").slice(0, 24) || selectedBot.bot_id,
      }));
    } else {
      const specialists = (snapshot?.bots ?? []).filter(
        (b) => b.status === "active" && b.bot_id !== "dafeiyu" && isReadonlyEmployee(b),
      );
      if (specialists.length > 0) {
        setDelegationForm((prev) => {
          const validPrev = specialists.some((b) => b.bot_id === prev.to_bot_id);
          const nextTo = validPrev ? prev.to_bot_id : specialists[0].bot_id;
          return {
            ...prev,
            to_bot_id: nextTo,
            channel: validPrev && prev.channel ? prev.channel : nextTo.replace(/^auto-/, "").slice(0, 24),
          };
        });
      }
    }
  }, [selectedBot?.bot_id]); // eslint-disable-line react-hooks/exhaustive-deps

  // Also keep scheduleDraft in sync when heartbeat values refresh
  useEffect(() => {
    if (!selectedBot?.heartbeat) return;
    setScheduleDraft({
      start: selectedBot.heartbeat.active_start_hour,
      end: selectedBot.heartbeat.active_end_hour,
      interval: selectedBot.heartbeat.interval_minutes,
    });
  }, [
    selectedBot?.bot_id,
    selectedBot?.heartbeat?.active_start_hour,
    selectedBot?.heartbeat?.active_end_hour,
    selectedBot?.heartbeat?.interval_minutes,
  ]);

  // Lazily fetch BotDetail when opening the Persona & Tools tab
  useEffect(() => {
    if (!selectedBot || personTab !== "persona") return;
    if (botDetail && botDetail.bot_id === selectedBot.bot_id && botDetail.version === selectedBot.version) {
      return;
    }
    let cancelled = false;
    setLoadingDetail(true);
    void api
      .getBot(selectedBot.bot_id)
      .then((detail) => {
        if (cancelled) return;
        setBotDetail(detail);
        setPersonaDraft({
          duty: detail.duty,
          model_tier: (detail.model_tier ?? detail.routing_tier) as ModelTier,
          system_prompt: detail.system_prompt,
        });
      })
      .catch((err) => {
        if (!cancelled) onError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setLoadingDetail(false);
      });
    return () => {
      cancelled = true;
    };
  }, [personTab, selectedBot, botDetail, onError]);

  // Lazily fetch Playbook content & history when opening Persona & Rules tab
  useEffect(() => {
    if (!selectedBot || personTab !== "persona") return;
    const key = `${selectedBot.bot_id}:${selectedBot.playbook?.version ?? "none"}`;
    if (loadedPlaybookKeyRef.current === key) return;
    loadedPlaybookKeyRef.current = key;
    let cancelled = false;
    setLoadingPlaybook(true);
    void api
      .getOfficePlaybook(selectedBot.bot_id)
      .then((res) => {
        if (cancelled) return;
        setPlaybookData(res);
        setPlaybookDraft(res.current?.content ?? "");
        setPlaybookReason("");
      })
      .catch(() => {
        if (cancelled) return;
        setPlaybookData(null);
      })
      .finally(() => {
        if (!cancelled) setLoadingPlaybook(false);
      });
    return () => {
      cancelled = true;
    };
  }, [personTab, selectedBot]);

  if (loading && !snapshot) {
    return <div className="empty-state">{t("office.loading")}</div>;
  }

  const summary = snapshot?.summary;
  const activeSpecialists = (snapshot?.bots ?? []).filter(
    (b) => b.status === "active" && b.bot_id !== "dafeiyu" && isReadonlyEmployee(b),
  );

  return (
    <div
      className="office-root"
      data-motion-paused={motionPaused ? "true" : "false"}
    >
      {/* Top Boss Patrol Bar */}
      <section className="office-patrol-bar" aria-label={t("office.patrolAria")}>
        <div className="office-patrol-left">
          <div className="office-live-summary">
            <span className="office-live-beacon" aria-hidden="true" />
            <span role="status" aria-atomic="true" className="office-status-announce">
              {summary
                ? `${t("office.summaryLine", { working: summary.working, slacking: summary.slacking, sleeping: summary.sleeping })}${
                    summary.needs_boss > 0 ? t("office.summaryNeedsBoss", { count: summary.needs_boss }) : ""
                  }${summary.error > 0 ? t("office.summaryError", { count: summary.error }) : ""}`
                : t("office.syncing")}
            </span>
            <span className="office-clock-pill mono">
              <Cpu size={13} aria-hidden="true" />
              {t("office.clockWorkers", { time: snapshot?.local_time ?? "--:--", count: summary?.online_workers ?? 0 })}
            </span>
          </div>

          <div className="office-filter-row" role="group" aria-label={t("office.filterAria")}>
            {(
              [
                ["all", t("office.filter.all", { count: summary?.total_active ?? 0 })],
                ["working", t("office.filter.working", { count: summary?.working ?? 0 })],
                ["slacking", t("office.filter.slacking", { count: (summary?.slacking ?? 0) + (summary?.sleeping ?? 0) })],
                ["attention", t("office.filter.attention", { count: (summary?.needs_boss ?? 0) + (summary?.error ?? 0) })],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                className={`office-chip${filterMode === key ? " active" : ""}`}
                aria-pressed={filterMode === key}
                onClick={() => setFilterMode(key)}
              >
                {label}
              </button>
            ))}
            {(summary?.archived ?? 0) > 0 ? (
              <button
                type="button"
                className={`office-chip${showArchived ? " active" : ""}`}
                aria-pressed={showArchived}
                onClick={() => setShowArchived((v) => !v)}
              >
                {t("office.filter.archived", { count: summary?.archived ?? 0 })}
              </button>
            ) : null}
          </div>
        </div>

        <div className="office-patrol-actions">
          {onOpenCreateBot ? (
            <button type="button" className="btn btn-primary" onClick={onOpenCreateBot}>
              <UserPlus size={14} aria-hidden="true" />
              {t("office.hireBot")}
            </button>
          ) : null}
          <button
            type="button"
            className="btn"
            disabled={Boolean(busyTaskId)}
            onClick={() =>
              void runOfficeAction(
                "health-sweep:all",
                async () => {
                  const res = await api.checkOfficeHealth();
                  return res.office;
                },
                t("office.healthAllDone"),
              )
            }
          >
            <HeartPulse size={14} aria-hidden="true" />
            {t("office.healthAll")}
          </button>
          <div className="office-segmented" role="group" aria-label={t("office.viewModeAria")}>
            <button
              type="button"
              className={`office-chip${viewMode === "rooms" ? " active" : ""}`}
              aria-pressed={viewMode === "rooms"}
              onClick={() => setViewMode("rooms")}
            >
              <LayoutGrid size={14} aria-hidden="true" />
              {t("office.viewRooms")}
            </button>
            <button
              type="button"
              className={`office-chip${viewMode === "table" ? " active" : ""}`}
              aria-pressed={viewMode === "table"}
              onClick={() => setViewMode("table")}
            >
              <Table2 size={14} aria-hidden="true" />
              {t("office.viewTable")}
            </button>
          </div>
          <button
            type="button"
            className="btn"
            onClick={() => setMotionPaused((v) => !v)}
          >
            {motionPaused ? <Play size={14} aria-hidden="true" /> : <Pause size={14} aria-hidden="true" />}
            {motionPaused ? t("office.motionResume") : t("office.motionPause")}
          </button>
          <button
            type="button"
            className="btn btn-icon"
            aria-label={t("office.refreshAria")}
            onClick={() => void loadSnapshot()}
          >
            <RefreshCw size={14} aria-hidden="true" />
          </button>
        </div>
      </section>

      <div className="office-main-grid">
        {/* Left/Center: 2.5D Office Floor Plan + Channels & All-Hands Feed below */}
        <div className="office-floor-column">
          {viewMode === "table" ? (
            <div className="office-table-card">
              <table className="office-attendance-table">
                <caption>{t("office.table.caption")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t("office.table.employee")}</th>
                    <th scope="col">{t("office.table.state")}</th>
                    <th scope="col">{t("office.table.activity")}</th>
                    <th scope="col">{t("office.table.output")}</th>
                    <th scope="col">{t("office.table.nextWake")}</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredBots.map((bot) => {
                    const badge = STATE_BADGE[bot.state];
                    return (
                      <tr
                        key={bot.bot_id}
                        className={selectedBot?.bot_id === bot.bot_id ? "is-selected" : undefined}
                      >
                        <th scope="row">
                          <button
                            type="button"
                            className="office-table-bot-btn"
                            onClick={() => setSelectedBotId(bot.bot_id)}
                          >
                            <BotAvatar profile={bot.ui_profile} size={24} />
                            <span>{bot.name}</span>
                            <span className="mono muted">@{bot.bot_id}</span>
                          </button>
                        </th>
                        <td>
                          <span className={`office-state-pill ${badge.toneClass}`}>{t(badge.textKey)}</span>
                        </td>
                        <td>
                          <div style={{ fontWeight: 600 }}>{bot.activity_label}</div>
                          <div className="muted" style={{ fontSize: "0.78rem" }}>{bot.speech_bubble}</div>
                        </td>
                        <td className="mono" style={{ fontSize: "0.8rem" }}>
                          {t("office.table.statsRow", {
                            posts: bot.today_stats.posts,
                            engagements: bot.today_stats.engagements,
                            rests: bot.today_stats.rests,
                          })}
                        </td>
                        <td className="mono" style={{ fontSize: "0.8rem" }}>
                          {bot.heartbeat?.enabled ? formatCountdown(bot.heartbeat.next_run_in_seconds) : t("office.onDemand")}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : (
            <OfficeFloorPlan
              bots={snapshot?.bots ?? []}
              delegations={snapshot?.delegations ?? []}
              selectedBotId={selectedBot?.bot_id ?? null}
              filterMode={filterMode}
              showArchived={showArchived}
              motionPaused={motionPaused}
              generatedAt={snapshot?.generated_at ?? Date.now() / 1000}
              onSelectBot={(id) => setSelectedBotId(id)}
            />
          )}

          {/* Slim Room & Telemetry HUD Footer under the Floor Plan */}
          <div className="office-hud-footer" aria-label={t("office.hudAria")}>
            <div className="office-hud-item">
              <span className="office-hud-dot is-work" aria-hidden="true" />
              <span>{t("office.hud.working")}</span>
              <strong className="mono">{summary?.working ?? 0}</strong>
            </div>
            <div className="office-hud-item">
              <span className="office-hud-dot is-alert" aria-hidden="true" />
              <span>{t("office.hud.alert")}</span>
              <strong className="mono">{(summary?.needs_boss ?? 0) + (summary?.error ?? 0)}</strong>
            </div>
            <div className="office-hud-item">
              <span className="office-hud-dot is-lounge" aria-hidden="true" />
              <span>{t("office.hud.slacking")}</span>
              <strong className="mono">{summary?.slacking ?? 0}</strong>
            </div>
            <div className="office-hud-item">
              <span className="office-hud-dot is-sleep" aria-hidden="true" />
              <span>{t("office.hud.sleeping")}</span>
              <strong className="mono">{summary?.sleeping ?? 0}</strong>
            </div>
            <div className="office-hud-item office-hud-item--right">
              <span>{t("office.hud.probes")}</span>
              <strong className="mono">{(snapshot?.probes ?? []).length}</strong>
              <span aria-hidden="true">·</span>
              <span>{t("office.hud.delegations")}</span>
              <strong className="mono">{(snapshot?.delegations ?? []).length}</strong>
            </div>
          </div>
        </div>

        {/* Center/Right Col 2: Dedicated Per-Employee Interactive Action Desk */}
        <aside className="office-side-column" aria-label={t("office.sideAria")}>
          {selectedBot ? (
            <section className="office-detail-card" aria-label={t("office.detailCardAria", { name: selectedBot.name })}>
              <div className="office-detail-head">
                <OfficeCharacter
                  botId={selectedBot.bot_id}
                  name={selectedBot.name}
                  color={selectedBot.ui_profile.color}
                  state={selectedBot.state}
                  size={66}
                />
                <div className="office-detail-title">
                  <div className="row-inline" style={{ justifyContent: "space-between", width: "100%" }}>
                    <h2 style={{ margin: 0, fontSize: "1.02rem" }}>{selectedBot.name}</h2>
                    <span className={`office-state-pill ${STATE_BADGE[selectedBot.state].toneClass}`}>
                      {t(STATE_BADGE[selectedBot.state].textKey)}
                    </span>
                  </div>
                  <div className="mono muted" style={{ fontSize: "0.75rem" }}>
                    @{selectedBot.bot_id} · v{selectedBot.version} · {selectedBot.routing_tier}
                    {selectedBot.playbook ? ` · Playbook v${selectedBot.playbook.version}` : ""}
                  </div>
                  <div style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>{selectedBot.duty}</div>
                </div>
              </div>

              {/* Per-Employee Quick Management Strip */}
              <div className="office-person-header-actions">
                {selectedBot.status === "active" && !selectedBot.ui_profile.primary && isReadonlyEmployee(selectedBot) ? (
                  <button
                    type="button"
                    className="btn"
                    disabled={Boolean(busyTaskId)}
                    onClick={() =>
                      void runOfficeAction(
                        `primary:${selectedBot.bot_id}`,
                        async () => {
                          await api.updateBotProfile(selectedBot.bot_id, { primary: true });
                          onRefreshBots?.();
                          return api.getOfficeLive();
                        },
                        `已将「${selectedBot.name}」设为默认主助手。`,
                      )
                    }
                  >
                    <Star size={13} aria-hidden="true" />
                    {t("office.btn.setPrimary")}
                  </button>
                ) : null}
                <button
                  type="button"
                  className="btn"
                  disabled={Boolean(busyTaskId)}
                  onClick={() =>
                    void runOfficeAction(
                      `archive:${selectedBot.bot_id}`,
                      async () => {
                        if (selectedBot.status === "active") {
                          await api.archiveBot(selectedBot.bot_id);
                        } else {
                          await api.reviveBot(selectedBot.bot_id);
                        }
                        onRefreshBots?.();
                        return api.getOfficeLive();
                      },
                      selectedBot.status === "active"
                        ? `已安排「${selectedBot.name}」长假归档。`
                        : `已召回「${selectedBot.name}」返岗。`,
                    )
                  }
                >
                  {selectedBot.status === "active" ? (
                    <>
                      <Archive size={13} aria-hidden="true" />
                      {t("office.btn.archive")}
                    </>
                  ) : (
                    <>
                      <ArchiveRestore size={13} aria-hidden="true" />
                      {t("office.btn.revive")}
                    </>
                  )}
                </button>
                <button
                  type="button"
                  className="btn"
                  disabled={Boolean(busyTaskId)}
                  onClick={() =>
                    void runOfficeAction(
                      `health-check:${selectedBot.bot_id}`,
                      async () => {
                        const res = await api.checkOfficeHealth(selectedBot.bot_id);
                        return res.office;
                      },
                      `已完成「${selectedBot.name}」的即时健康复检。`,
                    )
                  }
                >
                  <Activity size={13} aria-hidden="true" />
                  {t("office.btn.healthCheck")}
                </button>
                <button type="button" className="btn" onClick={() => onSelectBot(selectedBot.bot_id)}>
                  <ExternalLink size={13} aria-hidden="true" />
                  {t("office.btn.chatPage")}
                </button>
                {canDeleteBot(selectedBot) ? (
                  <button
                    type="button"
                    className="btn btn-danger-subtle"
                    disabled={Boolean(busyTaskId)}
                    onClick={() =>
                      setConfirmDeleteBotId((cur) => (cur === selectedBot.bot_id ? null : selectedBot.bot_id))
                    }
                  >
                    <Trash2 size={13} aria-hidden="true" />
                    {t("common.delete")}
                  </button>
                ) : null}
              </div>

              {confirmDeleteBotId === selectedBot.bot_id && canDeleteBot(selectedBot) ? (
                <div className="office-delete-confirm" role="alert">
                  <div style={{ fontSize: "0.78rem", lineHeight: 1.45 }}>
                    {t("office.deleteConfirm", { name: selectedBot.name, id: selectedBot.bot_id })}
                  </div>
                  <div className="row-inline" style={{ gap: 6 }}>
                    <button
                      type="button"
                      className="btn btn-danger"
                      disabled={Boolean(busyTaskId)}
                      onClick={() =>
                        void runOfficeAction(
                          `delete:${selectedBot.bot_id}`,
                          async () => {
                            await api.deleteBot(selectedBot.bot_id);
                            setConfirmDeleteBotId(null);
                            setSelectedBotId(null);
                            onRefreshBots?.();
                            return api.getOfficeLive();
                          },
                          `已彻底删除「${selectedBot.name}」。`,
                        )
                      }
                    >
                      {t("common.confirmDelete")}
                    </button>
                    <button
                      type="button"
                      className="btn"
                      disabled={Boolean(busyTaskId)}
                      onClick={() => setConfirmDeleteBotId(null)}
                    >
                      {t("common.cancel")}
                    </button>
                  </div>
                </div>
              ) : null}

              {selectedBot.health && selectedBot.health.incidents.length > 0 ? (
                <section className="office-health-alert-box" aria-label={t("office.health.alertAria")}>
                  <div className="office-pending-head">
                    <strong>
                      {selectedBot.health.status === "sick" ? t("office.health.sick") : t("office.health.healing")} (
                      {selectedBot.health.incidents.length})
                    </strong>
                    <span className="muted" style={{ fontSize: "0.73rem" }}>
                      {selectedBot.health.headline}
                    </span>
                  </div>
                  <ul className="office-pending-list">
                    {selectedBot.health.incidents.map((inc, idx) => {
                      const repair = inc.repair;
                      const isExpanded =
                        expandedRepairKey === inc.incident_key ||
                        (expandedRepairKey === null && idx === 0 && selectedBot.health!.incidents.length === 1);
                      const cookieVal = repairCookies[inc.incident_key] ?? "";
                      const tokenVal = repairToken[inc.incident_key] ?? "";
                      const imapVal = repairImap[inc.incident_key] ?? { account: "", secret: "" };
                      return (
                        <li key={inc.incident_key} className="office-pending-item">
                          <div className="office-timeline-meta">
                            <span className="office-action-tag">{inc.source_kind}</span>
                            <span className="badge mono">{inc.error_code}</span>
                            <span className="mono muted">
                              自愈 {inc.heal_attempts}/{inc.max_heal_attempts}
                            </span>
                            {inc.notified_count > 0 ? (
                              <span className="badge paused">已 QQ 呼叫老板</span>
                            ) : null}
                          </div>
                          <div className="office-pending-summary">{inc.summary}</div>
                          {inc.recovery_hint ? (
                            <div className="muted" style={{ fontSize: "0.75rem" }}>
                              建议：{inc.recovery_hint}
                            </div>
                          ) : null}

                          <div className="office-pending-actions">
                            {repair ? (
                              <button
                                type="button"
                                className="btn btn-primary"
                                onClick={() =>
                                  setExpandedRepairKey((prev) =>
                                    prev === inc.incident_key ? "__none__" : inc.incident_key,
                                  )
                                }
                              >
                                <Wrench size={13} aria-hidden="true" />
                                {isExpanded ? "收起修复面板" : "去登录 / 修复"}
                              </button>
                            ) : null}
                            <button
                              type="button"
                              className="btn"
                              disabled={Boolean(busyTaskId)}
                              onClick={() =>
                                void runOfficeAction(
                                  `health-recheck:${inc.incident_key}`,
                                  async () => {
                                    const res = await api.checkOfficeHealth(selectedBot.bot_id);
                                    return res.office;
                                  },
                                  `已重新检测「${selectedBot.name}」。`,
                                )
                              }
                            >
                              立即复检
                            </button>
                            <button
                              type="button"
                              className="btn"
                              disabled={Boolean(busyTaskId)}
                              onClick={() =>
                                void runOfficeAction(
                                  `health-resolve:${inc.incident_key}`,
                                  () => api.resolveOfficeHealthIncident(inc.incident_key),
                                  `已确认解除「${selectedBot.name}」的故障告警。`,
                                )
                              }
                            >
                              <CheckCircle2 size={13} aria-hidden="true" />
                              我修好了
                            </button>
                          </div>

                          {repair && isExpanded ? (
                            <div className="office-repair-panel" aria-label="故障修复操作">
                              <div className="office-repair-head">
                                <strong>{repair.platform_label} · 怎么修</strong>
                                {repair.login_url ? (
                                  <a
                                    className="office-inline-link"
                                    href={repair.login_url}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                  >
                                    打开官网登录页 ↗
                                  </a>
                                ) : null}
                              </div>
                              <div className="muted" style={{ fontSize: "0.75rem", lineHeight: 1.45 }}>
                                {repair.cookie_hint}
                              </div>

                              {repair.mcp_auth_url ? (
                                <a
                                  className="btn btn-primary"
                                  href={repair.mcp_auth_url}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                >
                                  优先：前往官方 MCP 授权 ↗
                                </a>
                              ) : null}

                              {repair.cli_login_command ? (
                                <div className="muted" style={{ fontSize: "0.75rem", lineHeight: 1.45 }}>
                                  优先使用 CLI 登录：<code className="office-repair-cmd">{repair.cli_login_command}</code>
                                </div>
                              ) : null}

                              {repair.command_hint ? (
                                <code className="office-repair-cmd">{repair.command_hint}</code>
                              ) : null}

                              {repair.supports_window ? (
                                <button
                                  type="button"
                                  className="btn btn-primary"
                                  disabled={Boolean(busyTaskId)}
                                  onClick={() =>
                                    void runOfficeAction(`repair-win:${inc.incident_key}`, async () => {
                                      const res = await api.repairOfficeHealth({
                                        bot_id: selectedBot.bot_id,
                                        incident_key: inc.incident_key,
                                        mode: "window",
                                      });
                                      setActionNotice(res.result.message);
                                      return res.office;
                                    })
                                  }
                                >
                                  <MonitorPlay size={14} aria-hidden="true" />
                                  弹出本机浏览器登录
                                </button>
                              ) : null}

                              {repair.supports_token ? (
                                <form
                                  className="office-repair-form"
                                  onSubmit={(e) => {
                                    e.preventDefault();
                                    if (!tokenVal.trim()) return;
                                    void runOfficeAction(`repair-tok:${inc.incident_key}`, async () => {
                                      const res = await api.repairOfficeHealth({
                                        bot_id: selectedBot.bot_id,
                                        incident_key: inc.incident_key,
                                        mode: "token",
                                        token: tokenVal.trim(),
                                      });
                                      setRepairToken((p) => ({ ...p, [inc.incident_key]: "" }));
                                      setActionNotice(res.result.message);
                                      return res.office;
                                    });
                                  }}
                                >
                                  <label className="office-form-field">
                                    <span>GitHub Personal Access Token</span>
                                    <input
                                      type="password"
                                      className="input"
                                      placeholder="ghp_... 或 github_pat_..."
                                      value={tokenVal}
                                      onChange={(e) =>
                                        setRepairToken((p) => ({ ...p, [inc.incident_key]: e.target.value }))
                                      }
                                    />
                                  </label>
                                  <button
                                    type="submit"
                                    className="btn btn-primary"
                                    disabled={Boolean(busyTaskId) || !tokenVal.trim()}
                                  >
                                    <KeyRound size={13} aria-hidden="true" />
                                    验证并保存 Token
                                  </button>
                                </form>
                              ) : null}

                              {repair.supports_cookies ? (
                                <form
                                  className="office-repair-form"
                                  onSubmit={(e) => {
                                    e.preventDefault();
                                    if (!cookieVal.trim()) return;
                                    void runOfficeAction(`repair-ck:${inc.incident_key}`, async () => {
                                      const res = await api.repairOfficeHealth({
                                        bot_id: selectedBot.bot_id,
                                        incident_key: inc.incident_key,
                                        mode: "cookies",
                                        cookies: cookieVal.trim(),
                                      });
                                      setRepairCookies((p) => ({ ...p, [inc.incident_key]: "" }));
                                      setActionNotice(res.result.message);
                                      return res.office;
                                    });
                                  }}
                                >
                                  <label className="office-form-field">
                                    <span>粘贴 {repair.platform_label} Cookie（Header 字符串或 JSON 数组）</span>
                                    <textarea
                                      className="input office-textarea"
                                      rows={2}
                                      placeholder="粘贴 Cookie 字符串（例如 UserToken=...）或浏览器导出的 JSON"
                                      value={cookieVal}
                                      onChange={(e) =>
                                        setRepairCookies((p) => ({ ...p, [inc.incident_key]: e.target.value }))
                                      }
                                    />
                                  </label>
                                  <button
                                    type="submit"
                                    className="btn"
                                    disabled={Boolean(busyTaskId) || !cookieVal.trim()}
                                  >
                                    写入 Cookie 并复检
                                  </button>
                                </form>
                              ) : null}

                              {repair.supports_imap ? (
                                <form
                                  className="office-repair-form"
                                  onSubmit={(e) => {
                                    e.preventDefault();
                                    if (!imapVal.account.trim() || !imapVal.secret.trim()) return;
                                    void runOfficeAction(`repair-imap:${inc.incident_key}`, async () => {
                                      const res = await api.repairOfficeHealth({
                                        bot_id: selectedBot.bot_id,
                                        incident_key: inc.incident_key,
                                        mode: "imap",
                                        account: imapVal.account.trim(),
                                        secret: imapVal.secret.trim(),
                                      });
                                      setRepairImap((p) => ({
                                        ...p,
                                        [inc.incident_key]: { account: "", secret: "" },
                                      }));
                                      setActionNotice(res.result.message);
                                      return res.office;
                                    });
                                  }}
                                >
                                  <label className="office-form-field">
                                    <span>邮箱账号</span>
                                    <input
                                      type="email"
                                      className="input"
                                      placeholder="name@qq.com 或 name@163.com"
                                      value={imapVal.account}
                                      onChange={(e) =>
                                        setRepairImap((p) => ({
                                          ...p,
                                          [inc.incident_key]: { ...imapVal, account: e.target.value },
                                        }))
                                      }
                                    />
                                  </label>
                                  <label className="office-form-field">
                                    <span>IMAP 应用授权码</span>
                                    <input
                                      type="password"
                                      className="input"
                                      placeholder="16 位应用授权码"
                                      value={imapVal.secret}
                                      onChange={(e) =>
                                        setRepairImap((p) => ({
                                          ...p,
                                          [inc.incident_key]: { ...imapVal, secret: e.target.value },
                                        }))
                                      }
                                    />
                                  </label>
                                  <button
                                    type="submit"
                                    className="btn btn-primary"
                                    disabled={Boolean(busyTaskId) || !imapVal.account.trim() || !imapVal.secret.trim()}
                                  >
                                    验证并保存邮箱授权
                                  </button>
                                </form>
                              ) : null}
                            </div>
                          ) : null}
                        </li>
                      );
                    })}
                  </ul>
                </section>
              ) : null}

              {actionNotice ? (
                <div className="office-notice-banner" role="status">
                  <span>{actionNotice}</span>
                  <button
                    type="button"
                    className="btn btn-icon"
                    aria-label="关闭提示"
                    onClick={() => setActionNotice(null)}
                  >
                    ×
                  </button>
                </div>
              ) : null}

              {/* Pinned Pending Boss Decisions (Always visible regardless of tab) */}
              {selectedBot.pending_tasks.length > 0 ? (
                <section className="office-pending-section" aria-label={t("office.pending.title", { count: selectedBot.pending_tasks.length })}>
                  <div className="office-pending-head">
                    <strong>{t("office.pending.title", { count: selectedBot.pending_tasks.length })}</strong>
                    <span className="muted" style={{ fontSize: "0.75rem" }}>
                      {formatPolicyHint(snapshot?.pause_policy)}
                    </span>
                  </div>
                  <ul className="office-pending-list">
                    {selectedBot.pending_tasks.map((item) => {
                      const isBusy = busyTaskId === item.task_id;
                      const clarifyVal = clarifyInputs[item.task_id] ?? "";
                      return (
                        <li key={item.task_id} className="office-pending-item">
                          <div className="office-timeline-meta">
                            <span className="office-action-tag">
                              {item.source_channel === "chat" ? "私聊任务" : "网页任务"}
                            </span>
                            <span className="badge mono">pause_v{item.pause_version}</span>
                            {item.action_kind ? (
                              <span className="mono muted">{item.action_kind}</span>
                            ) : null}
                          </div>
                          <div className="office-pending-summary">{item.summary}</div>

                          {item.can_approve && item.action_sha256 ? (
                            <div className="office-pending-actions">
                              {item.registry_approval ? (
                                <button
                                  type="button"
                                  className="btn"
                                  disabled={Boolean(busyTaskId)}
                                  onClick={() =>
                                    void runOfficeAction(item.task_id, () =>
                                      api.officeApproveTask(item.task_id, {
                                        pause_version: item.pause_version,
                                        action_sha256: item.action_sha256!,
                                        use_once: true,
                                      }),
                                    )
                                  }
                                >
                                  仅本次
                                </button>
                              ) : null}
                              <button
                                type="button"
                                className="btn btn-primary"
                                disabled={Boolean(busyTaskId)}
                                onClick={() =>
                                  void runOfficeAction(item.task_id, () =>
                                    api.officeApproveTask(item.task_id, {
                                      pause_version: item.pause_version,
                                      action_sha256: item.action_sha256!,
                                    }),
                                  )
                                }
                              >
                                {isBusy ? "处理中..." : resolveApproveLabel(item.action_kind, item.registry_approval)}
                              </button>
                              <button
                                type="button"
                                className="btn btn-danger-subtle"
                                disabled={Boolean(busyTaskId)}
                                onClick={() =>
                                  void runOfficeAction(item.task_id, () => api.officeCancelTask(item.task_id))
                                }
                              >
                                拒绝并取消
                              </button>
                            </div>
                          ) : item.can_clarify ? (
                            <form
                              className="office-clarify-form"
                              onSubmit={(e) => {
                                e.preventDefault();
                                if (!clarifyVal.trim()) return;
                                void runOfficeAction(item.task_id, async () => {
                                  const next = await api.officeResumeTask(item.task_id, {
                                    pause_version: item.pause_version,
                                    clarification: clarifyVal.trim(),
                                  });
                                  setClarifyInputs((prev) => ({ ...prev, [item.task_id]: "" }));
                                  return next;
                                });
                              }}
                            >
                              <label className="visually-hidden" htmlFor={`office-clarify-${item.task_id}`}>
                                补充说明
                              </label>
                              <input
                                id={`office-clarify-${item.task_id}`}
                                className="input"
                                placeholder="输入补充说明..."
                                value={clarifyVal}
                                maxLength={2000}
                                onChange={(e) =>
                                  setClarifyInputs((prev) => ({ ...prev, [item.task_id]: e.target.value }))
                                }
                              />
                              <div className="office-pending-actions">
                                <button
                                  type="submit"
                                  className="btn btn-primary"
                                  disabled={Boolean(busyTaskId) || !clarifyVal.trim()}
                                >
                                  补充并继续
                                </button>
                                <button
                                  type="button"
                                  className="btn btn-danger-subtle"
                                  disabled={Boolean(busyTaskId)}
                                  onClick={() =>
                                    void runOfficeAction(item.task_id, () => api.officeCancelTask(item.task_id))
                                  }
                                >
                                  取消任务
                                </button>
                              </div>
                            </form>
                          ) : item.needs_form_auth ? (
                            <div className="office-pending-actions">
                              {item.source_channel === "web" ? (
                                <a
                                  className="btn btn-primary"
                                  href={`?authorize=${encodeURIComponent(item.task_id)}`}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                >
                                  打开授权/登录页
                                </a>
                              ) : (
                                <span className="muted" style={{ fontSize: "0.75rem" }}>
                                  私聊触发的登录/账号授权请在 QQ 中点授权卡片，或直接取消过期等待
                                </span>
                              )}
                              <button
                                type="button"
                                className="btn btn-danger-subtle"
                                disabled={Boolean(busyTaskId)}
                                onClick={() =>
                                  void runOfficeAction(item.task_id, () => api.officeCancelTask(item.task_id))
                                }
                              >
                                {item.source_channel === "chat" ? "取消此等待" : "取消等待"}
                              </button>
                            </div>
                          ) : (
                            <div className="office-pending-actions">
                              <button
                                type="button"
                                className="btn btn-primary"
                                disabled={Boolean(busyTaskId)}
                                onClick={() =>
                                  void runOfficeAction(item.task_id, () =>
                                    api.officeResumeTask(item.task_id, { pause_version: item.pause_version }),
                                  )
                                }
                              >
                                恢复执行
                              </button>
                              <button
                                type="button"
                                className="btn btn-danger-subtle"
                                disabled={Boolean(busyTaskId)}
                                onClick={() =>
                                  void runOfficeAction(item.task_id, () => api.officeCancelTask(item.task_id))
                                }
                              >
                                取消任务
                              </button>
                            </div>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </section>
              ) : null}

              {/* 4 Interactive Per-Person Tabs */}
              <div className="office-person-tabs" role="tablist" aria-label={t("office.tabsAria")}>
                {(
                  [
                    ["dispatch", t("office.tab.dispatch")],
                    ["coop", t("office.tab.coop")],
                    ["persona", t("office.tab.persona")],
                    ["logs", t("office.tab.logs", { count: selectedBot.recent_activities.length })],
                  ] as const
                ).map(([tabKey, label]) => (
                  <button
                    key={tabKey}
                    type="button"
                    role="tab"
                    aria-selected={personTab === tabKey}
                    className={`office-person-tab${personTab === tabKey ? " active" : ""}`}
                    onClick={() => setPersonTab(tabKey)}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {personTab === "dispatch" ? (
                <div role="tabpanel" className="office-tab-panel">
                  <div className="office-detail-speech">
                    <div className="row-inline" style={{ justifyContent: "space-between", marginBottom: 4 }}>
                      <span style={{ fontWeight: 600, fontSize: "0.82rem" }}>
                        {t("office.currentActivity", { label: selectedBot.activity_label })}
                      </span>
                      {selectedBot.current_task?.wake_source && WAKE_SOURCE_LABEL[selectedBot.current_task.wake_source] ? (
                        <span className="office-wake-pill">
                          {WAKE_SOURCE_LABEL[selectedBot.current_task.wake_source]}
                        </span>
                      ) : null}
                    </div>
                    <div style={{ fontSize: "0.85rem" }}>{selectedBot.speech_bubble}</div>
                    {selectedBot.current_task?.live_progress ? (
                      <div
                        className="office-live-progress"
                        data-testid="office-live-progress"
                        style={{
                          marginTop: 8,
                          padding: "8px 10px",
                          borderRadius: 8,
                          background: "rgba(15, 23, 42, 0.55)",
                          border: "1px solid rgba(56, 189, 248, 0.25)",
                          fontSize: "0.78rem",
                          display: "flex",
                          flexDirection: "column",
                          gap: 6,
                        }}
                      >
                        <div className="row-inline" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 6 }}>
                          <span style={{ fontWeight: 600, color: "#38bdf8" }}>
                            第 {selectedBot.current_task.live_progress.steps_completed} 步 ·{" "}
                            {ACTION_LABEL_ZH[selectedBot.current_task.live_progress.last_action] ??
                              (selectedBot.current_task.live_progress.last_action || "处理中")}
                          </span>
                          <span style={{ color: "rgba(226, 232, 240, 0.8)" }}>
                            已耗时 {formatDurationZh(selectedBot.current_task.live_progress.elapsed_seconds)} · 距上次进展{" "}
                            <span
                              style={{
                                color:
                                  selectedBot.current_task.live_progress.seconds_without_progress >= 180
                                    ? "#fbbf24"
                                    : "#34d399",
                                fontWeight: 600,
                              }}
                            >
                              {formatDurationZh(selectedBot.current_task.live_progress.seconds_without_progress)}
                            </span>
                          </span>
                        </div>
                        {selectedBot.current_task.live_progress.last_observation ? (
                          <div
                            style={{
                              color: "rgba(203, 213, 225, 0.85)",
                              whiteSpace: "nowrap",
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                            }}
                            title={selectedBot.current_task.live_progress.last_observation}
                          >
                            最新观测：{selectedBot.current_task.live_progress.last_observation}
                          </div>
                        ) : null}
                        {selectedBot.current_task.recent_steps && selectedBot.current_task.recent_steps.length > 0 ? (
                          <div
                            style={{
                              maxHeight: 112,
                              overflowY: "auto",
                              borderTop: "1px solid rgba(148, 163, 184, 0.16)",
                              paddingTop: 5,
                              display: "flex",
                              flexDirection: "column",
                              gap: 3,
                            }}
                          >
                            {selectedBot.current_task.recent_steps.slice(0, 6).map((item, idx) => (
                              <div
                                key={`${item.steps_completed}-${item.last_action}-${idx}`}
                                style={{
                                  display: "flex",
                                  gap: 6,
                                  color: "rgba(203, 213, 225, 0.82)",
                                  lineHeight: 1.35,
                                }}
                              >
                                <span style={{ color: "#7dd3fc", flexShrink: 0 }}>
                                  #{item.steps_completed} · {ACTION_LABEL_ZH[item.last_action] ?? (item.last_action || "处理")}
                                </span>
                                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                                  {item.last_thought || item.last_observation || "执行完成"}
                                </span>
                              </div>
                            ))}
                          </div>
                        ) : null}
                      </div>
                    ) : null}
                  </div>

                  {isReadonlyEmployee(selectedBot) ? (
                    <form
                      className="office-quick-assign"
                      onSubmit={(e) => {
                        e.preventDefault();
                        const reqText = quickTaskText.trim();
                        if (!reqText || selectedBot.status !== "active") return;
                        void runOfficeAction(
                          `assign:${selectedBot.bot_id}`,
                          async () => {
                            await api.submitReadonly({ request: reqText, bot_id: selectedBot.bot_id }, true);
                            setQuickTaskText("");
                            return api.getOfficeLive();
                          },
                          `已直接派活给「${selectedBot.name}」，正在走向工位开工！`,
                        );
                      }}
                    >
                      <label className="office-form-field">
                        <span>{t("office.assignPromptLabel", { name: selectedBot.name })}</span>
                        <textarea
                          className="input office-textarea"
                          rows={2}
                          disabled={selectedBot.status !== "active" || Boolean(busyTaskId)}
                          placeholder={
                            selectedBot.status === "active"
                              ? t("office.assignPromptPlaceholder")
                              : t("office.assignArchivedPlaceholder")
                          }
                          value={quickTaskText}
                          onChange={(e) => setQuickTaskText(e.target.value)}
                        />
                      </label>
                      <div className="office-quick-chips">
                        {QUICK_PROMPT_PRESETS.map((preset) => (
                          <button
                            key={preset}
                            type="button"
                            className="office-mini-chip"
                            onClick={() => setQuickTaskText(preset)}
                          >
                            {preset.slice(0, 14)}…
                          </button>
                        ))}
                      </div>
                      <div className="row-inline" style={{ justifyContent: "space-between" }}>
                        {selectedBot.heartbeat?.enabled && !selectedBot.is_working ? (
                          <button
                            type="button"
                            className="btn"
                            disabled={Boolean(busyTaskId)}
                            onClick={() =>
                              void runOfficeAction(`wake:${selectedBot.bot_id}`, () =>
                                api.officeWakeBot(selectedBot.bot_id),
                              )
                            }
                          >
                            <RotateCw size={14} aria-hidden="true" />
                            {busyTaskId === `wake:${selectedBot.bot_id}`
                              ? t("office.wakeBusy")
                              : selectedBot.state === "error"
                              ? t("office.wakeRetry")
                              : t("office.wakeNow")}
                          </button>
                        ) : <span />}
                        <button
                          type="submit"
                          className="btn btn-primary"
                          disabled={selectedBot.status !== "active" || !quickTaskText.trim() || Boolean(busyTaskId)}
                        >
                          <Send size={14} aria-hidden="true" />
                          {t("office.assignSubmit")}
                        </button>
                      </div>
                    </form>
                  ) : (
                    <div className="office-zone-empty" style={{ textAlign: "left" }}>
                      <strong>@{selectedBot.bot_id}</strong> 属于代码仓级研发角色，请从独立任务页指定本地仓库与测试命令。
                      <div style={{ marginTop: 8 }}>
                        <button type="button" className="btn btn-primary" onClick={() => onSelectBot(selectedBot.bot_id)}>
                          {t("office.btn.chatPage")}
                        </button>
                      </div>
                    </div>
                  )}

                  <div className="office-stats-grid">
                    <div className="office-stat-box">
                      <span className="office-stat-num">{selectedBot.today_stats.posts}</span>
                      <span className="office-stat-label">{t("office.stat.posts")}</span>
                    </div>
                    <div className="office-stat-box">
                      <span className="office-stat-num">{selectedBot.today_stats.engagements}</span>
                      <span className="office-stat-label">{t("office.stat.engagements")}</span>
                    </div>
                    <div className="office-stat-box">
                      <span className="office-stat-num">{selectedBot.today_stats.browses}</span>
                      <span className="office-stat-label">{t("office.stat.browses")}</span>
                    </div>
                    <div className="office-stat-box">
                      <span className="office-stat-num">{selectedBot.today_stats.rests}</span>
                      <span className="office-stat-label">{t("office.stat.rests")}</span>
                    </div>
                  </div>
                </div>
              ) : null}

              {personTab === "coop" ? (
                <div role="tabpanel" className="office-tab-panel">
                  {selectedBot.heartbeat ? (
                    <div className="office-schedule-box">
                      <div className="office-schedule-row">
                        <span>{t("office.schedule.title")}</span>
                        <span className="row-inline" style={{ gap: 6 }}>
                          {selectedBot.heartbeat.active_start_hour === 0 && selectedBot.heartbeat.active_end_hour === 24 ? (
                            <span className="badge running">{t("office.schedule.allDayBadge")}</span>
                          ) : null}
                          <span className="mono">
                            {String(selectedBot.heartbeat.active_start_hour).padStart(2, "0")}:00–
                            {String(selectedBot.heartbeat.active_end_hour).padStart(2, "0")}:00 ({selectedBot.heartbeat.interval_minutes}m)
                          </span>
                        </span>
                      </div>
                      <div className="office-schedule-row">
                        <span>下轮巡航</span>
                        <span className="mono">
                          {selectedBot.heartbeat.enabled
                            ? `${formatCountdown(selectedBot.heartbeat.next_run_in_seconds)} (${formatClockTime(selectedBot.heartbeat.next_run_at)})`
                            : "已暂停"}
                        </span>
                      </div>
                      <div className="office-schedule-row">
                        <span>累计自巡 / 工具</span>
                        <span className="mono">
                          {selectedBot.heartbeat.run_count} 次 · {selectedBot.custom_tools_count} 个自建工具
                        </span>
                      </div>
                      <form
                        style={{ display: "flex", flexDirection: "column", gap: 8, paddingTop: 6, borderTop: "1px dashed var(--border)" }}
                        onSubmit={(e) => {
                          e.preventDefault();
                          const s = Math.max(0, Math.min(23, Math.trunc(Number(scheduleDraft.start))));
                          const endH = Math.max(1, Math.min(24, Math.trunc(Number(scheduleDraft.end))));
                          const iv = Math.max(1, Math.min(1440, Math.trunc(Number(scheduleDraft.interval) || 60)));
                          if (s === endH) {
                            onError("活跃时段起止小时不能相同");
                            return;
                          }
                          void runOfficeAction(
                            `schedule:${selectedBot.bot_id}`,
                            () =>
                              api.updateOfficeSchedule(selectedBot.bot_id, {
                                active_start_hour: s,
                                active_end_hour: endH,
                                interval_minutes: iv,
                              }),
                            t("office.schedule.savedNotice", {
                              name: selectedBot.name,
                              start: String(s).padStart(2, "0"),
                              end: String(endH).padStart(2, "0"),
                            }),
                          );
                        }}
                      >
                        <div className="office-probe-form-grid">
                          <label className="office-form-field">
                            <span>{t("office.schedule.startHour")}</span>
                            <input
                              type="number"
                              min={0}
                              max={23}
                              className="input"
                              value={scheduleDraft.start}
                              onChange={(e) =>
                                setScheduleDraft((p) => ({ ...p, start: Number(e.target.value) }))
                              }
                            />
                          </label>
                          <label className="office-form-field">
                            <span>{t("office.schedule.endHour")}</span>
                            <input
                              type="number"
                              min={1}
                              max={24}
                              className="input"
                              value={scheduleDraft.end}
                              onChange={(e) =>
                                setScheduleDraft((p) => ({ ...p, end: Number(e.target.value) }))
                              }
                            />
                          </label>
                          <label className="office-form-field">
                            <span>{t("office.schedule.interval")}</span>
                            <input
                              type="number"
                              min={1}
                              max={1440}
                              className="input"
                              value={scheduleDraft.interval}
                              onChange={(e) =>
                                setScheduleDraft((p) => ({ ...p, interval: Number(e.target.value) }))
                              }
                            />
                          </label>
                        </div>
                        <div className="row-inline" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 6 }}>
                          {selectedBot.heartbeat.active_start_hour === 0 && selectedBot.heartbeat.active_end_hour === 24 ? (
                            <button
                              type="button"
                              className="btn"
                              disabled={Boolean(busyTaskId)}
                              onClick={() =>
                                void runOfficeAction(
                                  `schedule-day:${selectedBot.bot_id}`,
                                  () =>
                                    api.updateOfficeSchedule(selectedBot.bot_id, {
                                      active_start_hour: 9,
                                      active_end_hour: 23,
                                      interval_minutes: scheduleDraft.interval || selectedBot.heartbeat?.interval_minutes || 60,
                                    }),
                                  t("office.schedule.savedNotice", { name: selectedBot.name, start: "09", end: "23" }),
                                )
                              }
                            >
                              {t("office.schedule.restoreDaytime")}
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="btn btn-primary"
                              disabled={Boolean(busyTaskId)}
                              onClick={() =>
                                void runOfficeAction(
                                  `schedule-247:${selectedBot.bot_id}`,
                                  () =>
                                    api.updateOfficeSchedule(selectedBot.bot_id, {
                                      active_start_hour: 0,
                                      active_end_hour: 24,
                                      interval_minutes: scheduleDraft.interval || selectedBot.heartbeat?.interval_minutes || 60,
                                    }),
                                  t("office.schedule.savedNotice", { name: selectedBot.name, start: "00", end: "24" }),
                                )
                              }
                            >
                              {t("office.schedule.enable247")}
                            </button>
                          )}
                          <button type="submit" className="btn" disabled={Boolean(busyTaskId)}>
                            {t("office.schedule.save")}
                          </button>
                        </div>
                      </form>
                    </div>
                  ) : (
                    <div className="office-zone-empty" style={{ textAlign: "left" }}>
                      当前未配置独立定时巡航（随事件探针或总管派单按需起身干活）。
                    </div>
                  )}

                  {selectedBot.status === "active" && isReadonlyEmployee(selectedBot) ? (
                    <form
                      className="office-quick-assign"
                      onSubmit={(e) => {
                        e.preventDefault();
                        const goal = delegationForm.goal.trim();
                        if (!goal) return;
                        const targetId = selectedBot.bot_id === "dafeiyu" ? delegationForm.to_bot_id : selectedBot.bot_id;
                        const fromId = "dafeiyu";
                        if (targetId === fromId) return;
                        void runOfficeAction(
                          `dlg:${targetId}`,
                          async () => {
                            const next = await api.dispatchOfficeDelegation({
                              from_bot_id: fromId,
                              to_bot_id: targetId,
                              channel: delegationForm.channel.trim() || targetId,
                              goal,
                            });
                            setDelegationForm((p) => ({ ...p, goal: "" }));
                            return next;
                          },
                          `已发起总管星型任务单（派大星 → ${targetId}），完成后将自动汇总回执！`,
                        );
                      }}
                    >
                      <div className="row-inline" style={{ gap: 6 }}>
                        <GitBranch size={14} aria-hidden="true" />
                        <strong style={{ fontSize: "0.82rem" }}>
                          {selectedBot.bot_id === "dafeiyu"
                            ? "总管向下游专职员工派发任务单"
                            : `让派大星总管派发任务单给「${selectedBot.name}」`}
                        </strong>
                      </div>
                      <div className="office-probe-form-grid">
                        {selectedBot.bot_id === "dafeiyu" ? (
                          <label className="office-form-field">
                            <span>接单专职员工</span>
                            <select
                              className="input"
                              value={delegationForm.to_bot_id}
                              onChange={(e) =>
                                setDelegationForm((p) => ({
                                  ...p,
                                  to_bot_id: e.target.value,
                                  channel: e.target.value.replace(/^auto-/, "").slice(0, 24),
                                }))
                              }
                            >
                              {activeSpecialists.map((b) => (
                                <option key={b.bot_id} value={b.bot_id}>
                                  {b.name} (@{b.bot_id})
                                </option>
                              ))}
                            </select>
                          </label>
                        ) : null}
                        <label className="office-form-field">
                          <span>所属渠道标签</span>
                          <input
                            className="input"
                            placeholder="如 github / xhs / csdn"
                            value={delegationForm.channel}
                            onChange={(e) => setDelegationForm((p) => ({ ...p, channel: e.target.value }))}
                          />
                        </label>
                      </div>
                      <label className="office-form-field">
                        <span>任务单要求（完成后自动回传总管验收）</span>
                        <textarea
                          className="input office-textarea"
                          rows={2}
                          required
                          placeholder="描述明确验收目标与输出格式…"
                          value={delegationForm.goal}
                          onChange={(e) => setDelegationForm((p) => ({ ...p, goal: e.target.value }))}
                        />
                      </label>
                      <div className="row-inline" style={{ justifyContent: "flex-end" }}>
                        <button type="submit" className="btn btn-primary" disabled={Boolean(busyTaskId) || !delegationForm.goal.trim()}>
                          <GitBranch size={14} aria-hidden="true" />
                          发送协作任务单
                        </button>
                      </div>
                    </form>
                  ) : null}
                </div>
              ) : null}

              {personTab === "persona" ? (
                <div role="tabpanel" className="office-tab-panel">
                  {loadingDetail && (!botDetail || botDetail.bot_id !== selectedBot.bot_id) ? (
                    <div className="muted" style={{ fontSize: "0.82rem" }}>正在读取员工人设与授权工具…</div>
                  ) : (
                    <form
                      className="office-persona-form"
                      onSubmit={(e) => {
                        e.preventDefault();
                        if (!botDetail || botDetail.bot_id !== selectedBot.bot_id) return;
                        void runOfficeAction(
                          `persona:${selectedBot.bot_id}`,
                          async () => {
                            const updated = await api.proposeBotVersion(selectedBot.bot_id, {
                              expected_version: botDetail.version,
                              duty: personaDraft.duty.trim() || botDetail.duty,
                              system_prompt: personaDraft.system_prompt.trim() || botDetail.system_prompt,
                              model_tier: personaDraft.model_tier,
                              promote_immediately: true,
                              evidence: "Updated from Live Office",
                            });
                            setBotDetail(updated);
                            onRefreshBots?.();
                            return api.getOfficeLive();
                          },
                          `已为「${selectedBot.name}」保存并启用新版人设配置！`,
                        );
                      }}
                    >
                      <label className="office-form-field">
                        <span>岗位职责</span>
                        <input
                          className="input"
                          value={personaDraft.duty}
                          maxLength={200}
                          onChange={(e) => setPersonaDraft((p) => ({ ...p, duty: e.target.value }))}
                        />
                      </label>
                      <label className="office-form-field">
                        <span>默认模型档位</span>
                        <select
                          className="input"
                          value={personaDraft.model_tier}
                          onChange={(e) =>
                            setPersonaDraft((p) => ({ ...p, model_tier: e.target.value as ModelTier }))
                          }
                        >
                          <option value="fast">fast（日常高频响应）</option>
                          <option value="workhorse">workhorse（主力执行）</option>
                          <option value="reasoning">reasoning（深度推理）</option>
                          <option value="vision">vision（视觉多模态）</option>
                        </select>
                      </label>
                      <label className="office-form-field">
                        <span>{t("office.persona.promptLabel")}</span>
                        <textarea
                          className="input office-textarea"
                          rows={5}
                          value={personaDraft.system_prompt}
                          onChange={(e) => setPersonaDraft((p) => ({ ...p, system_prompt: e.target.value }))}
                        />
                      </label>
                      {botDetail && botDetail.effective_tools.length > 0 ? (
                        <div className="office-quick-chips">
                          {botDetail.effective_tools.map((tool) => (
                            <span key={tool} className="badge mono">
                              {tool}
                            </span>
                          ))}
                        </div>
                      ) : null}
                      <div className="row-inline" style={{ justifyContent: "space-between" }}>
                        <span className="muted mono" style={{ fontSize: "0.74rem" }}>
                          {selectedBot.playbook ? `Playbook v${selectedBot.playbook.version}` : "—"}
                        </span>
                        <button type="submit" className="btn btn-primary" disabled={Boolean(busyTaskId)}>
                          <Sparkles size={14} aria-hidden="true" />
                          {t("office.persona.saveBtn")}
                        </button>
                      </div>
                    </form>
                  )}

                  <form
                    className="office-playbook-box"
                    aria-label={t("office.playbook.formAria")}
                    onSubmit={(e) => {
                      e.preventDefault();
                      const text = playbookDraft.trim();
                      if (!text) return;
                      void runOfficeAction(
                        `playbook-save:${selectedBot.bot_id}`,
                        async () => {
                          const res = await api.updateOfficePlaybook(selectedBot.bot_id, {
                            content: text,
                            reason: playbookReason.trim() || "网页控制台更新运营手册与语气",
                          });
                          loadedPlaybookKeyRef.current = `${selectedBot.bot_id}:${res.current?.version ?? "none"}`;
                          setPlaybookData(res);
                          setPlaybookDraft(res.current?.content ?? text);
                          setPlaybookReason("");
                          return res.office ?? api.getOfficeLive();
                        },
                        `已更新「${selectedBot.name}」Playbook v${(playbookData?.current?.version ?? 0) + 1} 并立即生效！`,
                      );
                    }}
                  >
                    <div className="row-inline" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 6 }}>
                      <div className="row-inline" style={{ gap: 6 }}>
                        <BookOpen size={14} aria-hidden="true" />
                        <strong style={{ fontSize: "0.82rem" }}>{t("office.playbook.heading")}</strong>
                      </div>
                      <span className="badge mono" style={{ fontSize: "0.71rem" }}>
                        {playbookData?.current
                          ? `v${playbookData.current.version} · ${playbookData.current.source}`
                          : selectedBot.playbook
                          ? `v${selectedBot.playbook.version}`
                          : "—"}
                      </span>
                    </div>
                    <div className="muted" style={{ fontSize: "0.74rem", lineHeight: 1.45 }}>
                      {t("office.playbook.hint")}
                    </div>
                    <div className="office-quick-chips">
                      {PLAYBOOK_TONE_PRESETS.map((preset) => (
                        <button
                          key={preset.label}
                          type="button"
                          className="office-chip"
                          onClick={() =>
                            setPlaybookDraft((prev) =>
                              prev.trim() ? `${prev.trimEnd()}\n\n${preset.snippet}` : preset.snippet,
                            )
                          }
                        >
                          + {preset.label}
                        </button>
                      ))}
                    </div>
                    {loadingPlaybook && !playbookData ? (
                      <div className="muted" style={{ fontSize: "0.78rem" }}>{t("common.loading")}</div>
                    ) : null}
                    <label className="office-form-field">
                      <span>{t("office.playbook.fieldLabel")}</span>
                      <textarea
                        className="input office-textarea mono"
                        rows={7}
                        placeholder={t("office.playbook.placeholder")}
                        value={playbookDraft}
                        onChange={(e) => setPlaybookDraft(e.target.value)}
                      />
                    </label>
                    <label className="office-form-field">
                      <span>{t("office.playbook.reasonLabel")}</span>
                      <input
                        className="input"
                        placeholder={t("office.playbook.reasonPlaceholder")}
                        maxLength={300}
                        value={playbookReason}
                        onChange={(e) => setPlaybookReason(e.target.value)}
                      />
                    </label>
                    <div className="row-inline" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
                      <button
                        type="button"
                        className="btn"
                        disabled={Boolean(busyTaskId) || (playbookData?.versions?.length ?? 0) < 2}
                        onClick={() =>
                          void runOfficeAction(
                            `playbook-rollback:${selectedBot.bot_id}`,
                            async () => {
                              const res = await api.rollbackOfficePlaybook(selectedBot.bot_id);
                              loadedPlaybookKeyRef.current = `${selectedBot.bot_id}:${res.current?.version ?? "none"}`;
                              setPlaybookData(res);
                              setPlaybookDraft(res.current?.content ?? "");
                              setPlaybookReason("");
                              return res.office ?? api.getOfficeLive();
                            },
                            `已将「${selectedBot.name}」Playbook 回滚至上一版并生效。`,
                          )
                        }
                      >
                        <RotateCcw size={13} aria-hidden="true" />
                        {t("office.playbook.rollback")}
                      </button>
                      <button
                        type="submit"
                        className="btn btn-primary"
                        disabled={Boolean(busyTaskId) || !playbookDraft.trim()}
                      >
                        <Sparkles size={14} aria-hidden="true" />
                        {t("office.playbook.save")}
                      </button>
                    </div>
                  </form>
                </div>
              ) : null}

              {personTab === "logs" ? (
                <div role="tabpanel" className="office-tab-panel">
                  {selectedBot.recent_activities.length > 0 ? (
                    <ul className="office-timeline-list">
                      {selectedBot.recent_activities.map((act) => (
                        <li key={act.id} className="office-timeline-item">
                          <div className="office-timeline-meta">
                            <span className="office-action-tag">
                              {ACTION_TYPE_LABEL[act.action_type] ?? act.action_type}
                            </span>
                            <span className={`mono office-act-status status-${act.status}`}>
                              {act.status}
                            </span>
                            <span className="mono muted">{formatClockTime(act.created_at)}</span>
                          </div>
                          <div className="office-timeline-text">{act.summary}</div>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <div className="office-zone-empty">{t("office.logs.empty")}</div>
                  )}
                </div>
              ) : null}

              {selectedBot.pending_tasks.some((t) => t.source_channel === "web") ? (
                <div className="row-inline" style={{ marginTop: 4 }}>
                  <button type="button" className="btn" onClick={onOpenApprovals}>
                    <Wrench size={14} aria-hidden="true" />
                    在审批队列打开
                  </button>
                </div>
              ) : null}
            </section>
          ) : null}
        </aside>

        {/* Col 3: Telemetry & All-Channel Event Stream */}
        <div className="office-ops-column" aria-label={t("office.channels.heading")}>
          <section className="office-zone office-zone--channels" aria-label={t("office.channels.heading")}>
            <header className="office-zone-head">
              <div className="office-zone-title">
                <Radio size={16} aria-hidden="true" />
                <h2>{t("office.channels.heading")}</h2>
                <span className="badge">{(snapshot?.probes ?? []).length}</span>
              </div>
              <button
                type="button"
                className="btn"
                onClick={() => setShowAddProbe((v) => !v)}
              >
                <Plus size={14} aria-hidden="true" />
                {showAddProbe ? t("office.channels.collapseProbe") : t("office.channels.addProbe")}
              </button>
            </header>

            {showAddProbe ? (
              <form
                className="office-probe-form"
                onSubmit={(e) => {
                  e.preventDefault();
                  const cleanId = probeForm.probe_id.trim();
                  if (!cleanId || !probeForm.name.trim() || !probeForm.channel.trim()) return;
                  const cfg: Record<string, unknown> = {};
                  if (probeForm.kind === "http_feed") {
                    cfg.url = probeForm.url.trim();
                    if (probeForm.items_path.trim()) cfg.items_path = probeForm.items_path.trim();
                    if (probeForm.keywords.trim()) {
                      cfg.keywords = probeForm.keywords
                        .split(",")
                        .map((s) => s.trim())
                        .filter(Boolean);
                    }
                    cfg.seed_on_first_run = true;
                  } else if (probeForm.kind === "script") {
                    cfg.project = probeForm.project.trim();
                    cfg.command = probeForm.command.trim().split(/\s+/).filter(Boolean);
                    cfg.seed_on_first_run = true;
                  }
                  void runOfficeAction(`upsert-probe:${cleanId}`, async () => {
                    const next = await api.upsertOfficeProbe({
                      probe_id: cleanId,
                      name: probeForm.name.trim(),
                      channel: probeForm.channel.trim(),
                      kind: probeForm.kind,
                      target_bot_id: probeForm.target_bot_id,
                      coordinator_bot_id: "dafeiyu",
                      interval_seconds: probeForm.interval_seconds,
                      max_wakes_per_hour: probeForm.max_wakes_per_hour,
                      config: cfg,
                    });
                    setShowAddProbe(false);
                    setProbeForm((prev) => ({
                      ...prev,
                      probe_id: "",
                      name: "",
                      channel: "",
                      url: "",
                      items_path: "",
                      keywords: "",
                      project: "",
                      command: "",
                    }));
                    return next;
                  });
                }}
              >
                <div className="office-probe-form-grid">
                  <label className="office-form-field">
                    <span>探针 ID</span>
                    <input
                      className="input"
                      required
                      placeholder="如 probe-github-ai"
                      value={probeForm.probe_id}
                      onChange={(e) => setProbeForm((p) => ({ ...p, probe_id: e.target.value }))}
                    />
                  </label>
                  <label className="office-form-field">
                    <span>名称</span>
                    <input
                      className="input"
                      required
                      placeholder="如 GitHub 赏金巡检"
                      value={probeForm.name}
                      onChange={(e) => setProbeForm((p) => ({ ...p, name: e.target.value }))}
                    />
                  </label>
                  <label className="office-form-field">
                    <span>渠道标签</span>
                    <input
                      className="input"
                      required
                      placeholder="如 github / x / rss"
                      value={probeForm.channel}
                      onChange={(e) => setProbeForm((p) => ({ ...p, channel: e.target.value }))}
                    />
                  </label>
                  <label className="office-form-field">
                    <span>探针类型</span>
                    <select
                      className="input"
                      value={probeForm.kind}
                      onChange={(e) =>
                        setProbeForm((p) => ({
                          ...p,
                          kind: e.target.value as "http_feed" | "webhook" | "script",
                        }))
                      }
                    >
                      <option value="http_feed">HTTP / RSS / JSON API</option>
                      <option value="webhook">Webhook 推送</option>
                      <option value="script">沙箱脚本探针</option>
                    </select>
                  </label>
                  <label className="office-form-field">
                    <span>唤醒接收 Bot</span>
                    <select
                      className="input"
                      value={probeForm.target_bot_id}
                      onChange={(e) => setProbeForm((p) => ({ ...p, target_bot_id: e.target.value }))}
                    >
                      {(snapshot?.bots ?? [])
                        .filter((b) => b.status === "active" && isReadonlyEmployee(b))
                        .map((b) => (
                          <option key={b.bot_id} value={b.bot_id}>
                            {b.name} (@{b.bot_id})
                          </option>
                        ))}
                    </select>
                  </label>
                  <label className="office-form-field">
                    <span>间隔(秒) / 每小时上限</span>
                    <div className="row-inline">
                      <input
                        type="number"
                        className="input"
                        min={30}
                        max={86400}
                        value={probeForm.interval_seconds}
                        onChange={(e) =>
                          setProbeForm((p) => ({ ...p, interval_seconds: Number(e.target.value) || 300 }))
                        }
                      />
                      <input
                        type="number"
                        className="input"
                        min={1}
                        max={60}
                        value={probeForm.max_wakes_per_hour}
                        onChange={(e) =>
                          setProbeForm((p) => ({ ...p, max_wakes_per_hour: Number(e.target.value) || 4 }))
                        }
                      />
                    </div>
                  </label>
                </div>
                {probeForm.kind === "http_feed" ? (
                  <div className="office-probe-form-grid">
                    <label className="office-form-field" style={{ gridColumn: "span 2" }}>
                      <span>源 URL (RSS / Atom / JSON API)</span>
                      <input
                        className="input"
                        required
                        placeholder="https://hn.algolia.com/api/v1/search_by_date?tags=story"
                        value={probeForm.url}
                        onChange={(e) => setProbeForm((p) => ({ ...p, url: e.target.value }))}
                      />
                    </label>
                    <label className="office-form-field">
                      <span>JSON 列表路径 (可选)</span>
                      <input
                        className="input"
                        placeholder="hits 或 items"
                        value={probeForm.items_path}
                        onChange={(e) => setProbeForm((p) => ({ ...p, items_path: e.target.value }))}
                      />
                    </label>
                    <label className="office-form-field">
                      <span>关键词过滤 (逗号分隔, 可选)</span>
                      <input
                        className="input"
                        placeholder="agent, llm, bounty"
                        value={probeForm.keywords}
                        onChange={(e) => setProbeForm((p) => ({ ...p, keywords: e.target.value }))}
                      />
                    </label>
                  </div>
                ) : null}
                {probeForm.kind === "script" ? (
                  <div className="office-probe-form-grid">
                    <label className="office-form-field">
                      <span>沙箱项目名</span>
                      <input
                        className="input"
                        required
                        placeholder="如 x-test-poster"
                        value={probeForm.project}
                        onChange={(e) => setProbeForm((p) => ({ ...p, project: e.target.value }))}
                      />
                    </label>
                    <label className="office-form-field" style={{ gridColumn: "span 2" }}>
                      <span>探针命令</span>
                      <input
                        className="input"
                        required
                        placeholder="node x_poster.cjs check-mentions --json"
                        value={probeForm.command}
                        onChange={(e) => setProbeForm((p) => ({ ...p, command: e.target.value }))}
                      />
                    </label>
                  </div>
                ) : null}
                <div className="row-inline" style={{ justifyContent: "flex-end", marginTop: 8 }}>
                  <button type="submit" className="btn btn-primary" disabled={Boolean(busyTaskId)}>
                    保存并启用探针
                  </button>
                </div>
              </form>
            ) : null}

            <div className="office-channel-columns">
              <div className="office-channel-block">
                <h3 className="office-subheading">{t("office.channels.probesSub")}</h3>
                {(snapshot?.probes ?? []).length > 0 ? (
                  <ul className="office-probe-list">
                    {(snapshot?.probes ?? []).map((probe) => (
                      <li key={probe.probe_id} className="office-probe-item">
                        <div className="office-probe-top">
                          <div className="row-inline">
                            <strong>{probe.name}</strong>
                            <span className="office-action-tag">{probe.channel}</span>
                            <span className="badge mono">{PROBE_KIND_LABEL[probe.kind] ?? probe.kind}</span>
                          </div>
                          <span className="mono muted" style={{ fontSize: "0.75rem" }}>
                            → {probe.target_bot_name} · {probe.wakes_1h}/{probe.max_wakes_per_hour}/h
                          </span>
                        </div>
                        <div className="office-probe-summary">
                          {probe.last_status ? (
                            <span className={`mono office-act-status status-${probe.last_status}`}>
                              [{probe.last_status}]{" "}
                            </span>
                          ) : null}
                          {probe.last_summary || "等待首次探测或外部推送"}
                        </div>
                        <div className="office-probe-actions">
                          {probe.kind !== "webhook" ? (
                            <button
                              type="button"
                              className="btn"
                              disabled={Boolean(busyTaskId)}
                              onClick={() =>
                                void runOfficeAction(`probe-run:${probe.probe_id}`, () =>
                                  api.runOfficeProbe(probe.probe_id),
                                )
                              }
                            >
                              立即探测
                            </button>
                          ) : null}
                          <button
                            type="button"
                            className="btn"
                            disabled={Boolean(busyTaskId)}
                            onClick={() =>
                              void runOfficeAction(`probe-toggle:${probe.probe_id}`, () =>
                                api.toggleOfficeProbe(probe.probe_id, !probe.enabled),
                              )
                            }
                          >
                            {probe.enabled ? "暂停" : "启用"}
                          </button>
                          <button
                            type="button"
                            className="btn btn-danger-subtle"
                            aria-label={`删除探针 ${probe.name}`}
                            disabled={Boolean(busyTaskId)}
                            onClick={() =>
                              void runOfficeAction(`probe-del:${probe.probe_id}`, () =>
                                api.deleteOfficeProbe(probe.probe_id),
                              )
                            }
                          >
                            <Trash2 size={13} aria-hidden="true" />
                          </button>
                        </div>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className="office-zone-empty">暂未接入外部探针，点右上角可随时挂载 RSS / API / Webhook。</div>
                )}
              </div>

              <div className="office-channel-block">
                <h3 className="office-subheading">
                  <GitBranch size={13} aria-hidden="true" style={{ marginRight: 4, verticalAlign: "-2px" }} />
                  {t("office.channels.delegationsSub")}
                </h3>
                {(snapshot?.delegations ?? []).length > 0 ? (
                  <ul className="office-probe-list">
                    {(snapshot?.delegations ?? []).slice(0, 5).map((dlg) => (
                      <li key={dlg.delegation_id} className="office-probe-item">
                        <div className="office-probe-top">
                          <span className="office-delegation-route">
                            {dlg.from_bot_name} → {dlg.to_bot_name}
                          </span>
                          <span className="office-action-tag">{dlg.channel}</span>
                          <span className={`mono office-act-status status-${dlg.status}`}>
                            {DELEGATION_STATUS_LABEL[dlg.status] ?? dlg.status}
                          </span>
                        </div>
                        <div className="office-probe-summary">{dlg.goal}</div>
                        {dlg.result_summary ? (
                          <div className="office-delegation-receipt">回执：{dlg.result_summary}</div>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className="office-zone-empty">暂无跨 Bot 派单记录；总管拆解任务单后会在这里实时显示回执进度。</div>
                )}
              </div>
            </div>
          </section>

          <section className="office-feed-card" aria-label={t("office.channels.feedHeading", { count: snapshot?.recent_feed.length ?? 0 })}>
            <h2 className="office-subheading" style={{ marginTop: 0 }}>
              {t("office.channels.feedHeading", { count: snapshot?.recent_feed.length ?? 0 })}
            </h2>
            {snapshot && snapshot.recent_feed.length > 0 ? (
              <ul className="office-timeline-list">
                {snapshot.recent_feed.slice(0, 10).map((item) => (
                  <li key={item.id} className="office-timeline-item">
                    <div className="office-timeline-meta">
                      <button
                        type="button"
                        className="office-inline-link"
                        onClick={() => setSelectedBotId(item.bot_id)}
                      >
                        {item.bot_name}
                      </button>
                      <span className="office-action-tag">
                        {ACTION_TYPE_LABEL[item.action_type] ?? item.action_type}
                      </span>
                      <span className="mono muted">{formatClockTime(item.created_at)}</span>
                    </div>
                    <div className="office-timeline-text">{item.summary}</div>
                  </li>
                ))}
              </ul>
            ) : (
              <div className="muted" style={{ fontSize: "0.82rem" }}>
                暂无自主巡航记录；当 Bot 开启自主作息后，每次干活、摸鱼、发帖、进化都会实时播报在此。
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
