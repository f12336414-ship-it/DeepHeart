import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Coffee,
  Cpu,
  GitBranch,
  Laptop,
  LayoutGrid,
  MessageSquare,
  Moon,
  Pause,
  Play,
  Plus,
  Radio,
  RefreshCw,
  RotateCw,
  Table2,
  Trash2,
  UserCheck,
  Wrench,
} from "lucide-react";
import { api } from "../api/client";
import type {
  OfficeBotSnapshot,
  OfficeBotState,
  OfficeLiveSnapshot,
} from "../api/types";
import { BotAvatar } from "./BotAvatar";
import { OfficeCharacter } from "./OfficeCharacter";

type FilterMode = "all" | "working" | "slacking" | "attention";
type ViewMode = "rooms" | "table";

interface OfficeWorkspaceProps {
  onSelectBot: (botId: string) => void;
  onOpenApprovals: () => void;
  onError: (message: string | null) => void;
}

const STATE_BADGE: Record<OfficeBotState, { text: string; toneClass: string }> = {
  working: { text: "干活中", toneClass: "is-working" },
  evolving: { text: "自修升级", toneClass: "is-evolving" },
  queued: { text: "排队开工", toneClass: "is-queued" },
  needs_boss: { text: "等老板拍板", toneClass: "is-boss" },
  slacking: { text: "摸鱼中", toneClass: "is-slacking" },
  sleeping: { text: "下班睡觉", toneClass: "is-sleeping" },
  error: { text: "卡壳报错", toneClass: "is-error" },
  archived: { text: "已归档", toneClass: "is-archived" },
};

const ACTION_TYPE_LABEL: Record<string, string> = {
  post: "发帖输出",
  engage: "互动回复",
  browse: "网页逛逛",
  research: "深度调研",
  review: "数据复盘",
  evolve: "工具进化",
  build_tool: "造新工具",
  event: "事件响应",
  delegate: "总管派单",
  delegate_exec: "专职接单",
  delegate_review: "回执验收",
  rest: "休息摸鱼",
};

const WAKE_SOURCE_LABEL: Record<string, string> = {
  event: "事件唤醒",
  delegation: "派单协作",
  heartbeat: "定时巡航",
  chat: "老板私聊",
};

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

export function OfficeWorkspace({ onSelectBot, onOpenApprovals, onError }: OfficeWorkspaceProps) {
  const [snapshot, setSnapshot] = useState<OfficeLiveSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [selectedBotId, setSelectedBotId] = useState<string | null>(null);
  const [filterMode, setFilterMode] = useState<FilterMode>("all");
  const [showArchived, setShowArchived] = useState(false);
  const [viewMode, setViewMode] = useState<ViewMode>("rooms");
  const [motionPaused, setMotionPaused] = useState(false);
  const [busyTaskId, setBusyTaskId] = useState<string | null>(null);
  const [clarifyInputs, setClarifyInputs] = useState<Record<string, string>>({});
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

  const runOfficeAction = async (taskId: string, action: () => Promise<OfficeLiveSnapshot>) => {
    if (busyTaskId) return;
    setBusyTaskId(taskId);
    try {
      const next = await action();
      setSnapshot(next);
      onError(null);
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

  const groupedZones = useMemo(() => {
    const workstation: OfficeBotSnapshot[] = [];
    const lounge: OfficeBotSnapshot[] = [];
    const studioAlert: OfficeBotSnapshot[] = [];
    const bedroom: OfficeBotSnapshot[] = [];
    const archived: OfficeBotSnapshot[] = [];

    for (const bot of filteredBots) {
      if (bot.zone === "workstation") workstation.push(bot);
      else if (bot.zone === "meeting" || bot.zone === "workshop") studioAlert.push(bot);
      else if (bot.zone === "bedroom") bedroom.push(bot);
      else if (bot.zone === "archived") archived.push(bot);
      else lounge.push(bot);
    }
    return { workstation, lounge, studioAlert, bedroom, archived };
  }, [filteredBots]);

  const renderBotCard = (bot: OfficeBotSnapshot) => {
    const badge = STATE_BADGE[bot.state];
    const isSelected = selectedBot?.bot_id === bot.bot_id;
    return (
      <button
        key={bot.bot_id}
        type="button"
        className={`office-bot-card office-bot-card--${bot.state}${isSelected ? " is-selected" : ""}`}
        aria-pressed={isSelected}
        onClick={() => setSelectedBotId(bot.bot_id)}
      >
        <div className="office-bot-bubble" title={bot.speech_bubble}>
          {bot.speech_bubble}
        </div>
        <div className="office-bot-stage">
          <OfficeCharacter
            botId={bot.bot_id}
            name={bot.name}
            color={bot.ui_profile.color}
            state={bot.state}
            size={74}
          />
        </div>
        <div className="office-bot-footer">
          <div className="office-bot-name-row">
            <span className="office-bot-name">{bot.name}</span>
            <span className={`office-state-pill ${badge.toneClass}`}>{badge.text}</span>
          </div>
          <div className="office-bot-activity">{bot.activity_label}</div>
          <div className="office-bot-meta">
            <span>@{bot.bot_id}</span>
            {bot.current_task?.wake_source && WAKE_SOURCE_LABEL[bot.current_task.wake_source] ? (
              <span className="office-wake-pill">
                {WAKE_SOURCE_LABEL[bot.current_task.wake_source]}
              </span>
            ) : bot.heartbeat?.enabled ? (
              <span>
                {bot.is_working
                  ? "巡航执行中"
                  : `下轮 ${formatCountdown(bot.heartbeat.next_run_in_seconds)}`}
              </span>
            ) : bot.today_stats.total > 0 ? (
              <span>今日 {bot.today_stats.total} 动</span>
            ) : (
              <span>{bot.routing_tier}</span>
            )}
          </div>
        </div>
      </button>
    );
  };

  if (loading && !snapshot) {
    return <div className="empty-state">正在推开办公室大门，查看每个 Bot 是在干活还是摸鱼…</div>;
  }

  const summary = snapshot?.summary;

  return (
    <div
      className="office-root"
      data-motion-paused={motionPaused ? "true" : "false"}
    >
      {/* Top Boss Patrol Bar */}
      <section className="office-patrol-bar" aria-label="老板巡视看板">
        <div className="office-patrol-left">
          <div className="office-live-summary">
            <span role="status" aria-atomic="true" className="office-status-announce">
              {summary
                ? `当前 ${summary.working} 位干活中 · ${summary.slacking} 位茶水间摸鱼 · ${summary.sleeping} 位睡觉中${
                    summary.needs_boss > 0 ? ` · ${summary.needs_boss} 位等老板拍板` : ""
                  }${summary.error > 0 ? ` · ${summary.error} 位卡壳待修` : ""}`
                : "正在同步工位实况…"}
            </span>
            <span className="office-clock-pill mono">
              <Cpu size={13} aria-hidden="true" />
              本地时间 {snapshot?.local_time ?? "--:--"} · 在线执行线程 {summary?.online_workers ?? 0}
            </span>
          </div>

          <div className="office-filter-row" role="group" aria-label="工位状态筛选">
            {(
              [
                ["all", `全部 (${summary?.total_active ?? 0})`],
                ["working", `干活中 (${summary?.working ?? 0})`],
                ["slacking", `摸鱼/休息 (${(summary?.slacking ?? 0) + (summary?.sleeping ?? 0)})`],
                ["attention", `需关注 (${(summary?.needs_boss ?? 0) + (summary?.error ?? 0)})`],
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
                显示归档 ({summary?.archived ?? 0})
              </button>
            ) : null}
          </div>
        </div>

        <div className="office-patrol-actions">
          <div className="office-segmented" role="group" aria-label="视图模式">
            <button
              type="button"
              className={`office-chip${viewMode === "rooms" ? " active" : ""}`}
              aria-pressed={viewMode === "rooms"}
              onClick={() => setViewMode("rooms")}
            >
              <LayoutGrid size={14} aria-hidden="true" />
              办公室全景
            </button>
            <button
              type="button"
              className={`office-chip${viewMode === "table" ? " active" : ""}`}
              aria-pressed={viewMode === "table"}
              onClick={() => setViewMode("table")}
            >
              <Table2 size={14} aria-hidden="true" />
              考勤列表
            </button>
          </div>
          <button
            type="button"
            className="btn"
            onClick={() => setMotionPaused((v) => !v)}
          >
            {motionPaused ? <Play size={14} aria-hidden="true" /> : <Pause size={14} aria-hidden="true" />}
            {motionPaused ? "开启动效" : "暂停动效"}
          </button>
          <button
            type="button"
            className="btn btn-icon"
            aria-label="刷新办公室实况"
            onClick={() => void loadSnapshot()}
          >
            <RefreshCw size={14} aria-hidden="true" />
          </button>
        </div>
      </section>

      <div className="office-main-grid">
        {/* Left: Illustrated Floor Plan or Semantic Attendance Table */}
        <div className="office-floor-column">
          {viewMode === "table" ? (
            <div className="office-table-card">
              <table className="office-attendance-table">
                <caption>员工工位实时考勤表</caption>
                <thead>
                  <tr>
                    <th scope="col">员工</th>
                    <th scope="col">当前状态</th>
                    <th scope="col">此刻在做 / 摸鱼动态</th>
                    <th scope="col">今日产出</th>
                    <th scope="col">下轮闹钟</th>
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
                          <span className={`office-state-pill ${badge.toneClass}`}>{badge.text}</span>
                        </td>
                        <td>
                          <div style={{ fontWeight: 600 }}>{bot.activity_label}</div>
                          <div className="muted" style={{ fontSize: "0.78rem" }}>{bot.speech_bubble}</div>
                        </td>
                        <td className="mono" style={{ fontSize: "0.8rem" }}>
                          发帖 {bot.today_stats.posts} · 互动 {bot.today_stats.engagements} · 摸鱼 {bot.today_stats.rests}
                        </td>
                        <td className="mono" style={{ fontSize: "0.8rem" }}>
                          {bot.heartbeat?.enabled ? formatCountdown(bot.heartbeat.next_run_in_seconds) : "按需派单"}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="office-rooms-stack">
              {/* Zone 1: Workstations */}
              <section className="office-zone office-zone--work" aria-label="工位区 · 埋头干活">
                <header className="office-zone-head">
                  <div className="office-zone-title">
                    <Laptop size={16} aria-hidden="true" />
                    <h2>工位区 · 埋头干活</h2>
                    <span className="badge">{groupedZones.workstation.length}</span>
                  </div>
                  <span className="office-zone-hint">电脑屏幕亮着，正在执行任务或排队热身</span>
                </header>
                {groupedZones.workstation.length > 0 ? (
                  <div className="office-bot-grid">{groupedZones.workstation.map(renderBotCard)}</div>
                ) : (
                  <div className="office-zone-empty">工位当前空空如也——没人加班，都在歇着呢～</div>
                )}
              </section>

              {/* Zone 2: Boss Reporting & Self-Evolve Workshop (always prominent when occupied) */}
              {(groupedZones.studioAlert.length > 0 || filterMode === "all" || filterMode === "attention") && (
                <section className="office-zone office-zone--alert" aria-label="汇报区与维修进化间">
                  <header className="office-zone-head">
                    <div className="office-zone-title">
                      <AlertTriangle size={16} aria-hidden="true" />
                      <h2>汇报区 & 维修进化间</h2>
                      <span className="badge">{groupedZones.studioAlert.length}</span>
                    </div>
                    <span className="office-zone-hint">
                      等蟹老板拍板，或进维修间自修（{formatPolicyHint(snapshot?.pause_policy)}）
                    </span>
                  </header>
                  {groupedZones.studioAlert.length > 0 ? (
                    <div className="office-bot-grid">{groupedZones.studioAlert.map(renderBotCard)}</div>
                  ) : (
                    <div className="office-zone-empty">当前风平浪静，没人卡壳也没有待老板拍板的急事。</div>
                  )}
                </section>
              )}

              {/* Zone 3: Tea & Coffee Slacking Lounge */}
              <section className="office-zone office-zone--lounge" aria-label="茶水间 · 摸鱼歇会儿">
                <header className="office-zone-head">
                  <div className="office-zone-title">
                    <Coffee size={16} aria-hidden="true" />
                    <h2>茶水间 · 摸鱼歇会儿</h2>
                    <span className="badge">{groupedZones.lounge.length}</span>
                  </div>
                  <span className="office-zone-hint">泡咖啡、刷动态、等下一轮闹钟或老板派新活</span>
                </header>
                {groupedZones.lounge.length > 0 ? (
                  <div className="office-bot-grid">{groupedZones.lounge.map(renderBotCard)}</div>
                ) : (
                  <div className="office-zone-empty">茶水间一个人都没有，全员卷起来了！</div>
                )}
              </section>

              {/* Zone 4: Sleep Pod */}
              {(groupedZones.bedroom.length > 0 || filterMode === "all") && (
              <section className="office-zone office-zone--sleep" aria-label="休息室 · 下班睡觉">
                  <header className="office-zone-head">
                    <div className="office-zone-title">
                      <Moon size={16} aria-hidden="true" />
                      <h2>休息室 · 下班睡觉</h2>
                      <span className="badge">{groupedZones.bedroom.length}</span>
                    </div>
                    <span className="office-zone-hint">不在拟人作息活跃时段内，正在关灯补觉</span>
                  </header>
                  {groupedZones.bedroom.length > 0 ? (
                    <div className="office-bot-grid">{groupedZones.bedroom.map(renderBotCard)}</div>
                  ) : (
                    <div className="office-zone-empty">目前无人睡觉，都在上班时间或待命中。</div>
                  )}
                </section>
              )}

              {/* Zone 5: All-Channel 0-Token Probes & Star-Topology Delegations */}
              <section className="office-zone office-zone--channels" aria-label="全渠道探针与派单协同">
                <header className="office-zone-head">
                  <div className="office-zone-title">
                    <Radio size={16} aria-hidden="true" />
                    <h2>全渠道探针与派单协同</h2>
                    <span className="badge">{(snapshot?.probes ?? []).length}</span>
                  </div>
                  <div className="row-inline">
                    <span className="office-zone-hint">
                      0-token 盯盘监听 · 有真信号才唤醒 · 星型派单防死循环
                    </span>
                    <button
                      type="button"
                      className="btn"
                      onClick={() => setShowAddProbe((v) => !v)}
                    >
                      <Plus size={14} aria-hidden="true" />
                      {showAddProbe ? "收起表单" : "接入新渠道探针"}
                    </button>
                  </div>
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
                            .filter((b) => b.status === "active" && b.bot_id !== "coder" && b.bot_id !== "reviewer")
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
                    <h3 className="office-subheading">0-token 渠道监听器</h3>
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
                                → {probe.target_bot_name} · 本小时 {probe.wakes_1h}/{probe.max_wakes_per_hour} 次 · 累计{" "}
                                {probe.events_total}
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
                      总管 ↔ 专职任务单流转
                    </h3>
                    {(snapshot?.delegations ?? []).length > 0 ? (
                      <ul className="office-probe-list">
                        {(snapshot?.delegations ?? []).slice(0, 6).map((dlg) => (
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

              {/* Zone 5: Archived (only if showArchived) */}
              {showArchived && groupedZones.archived.length > 0 ? (
                <section className="office-zone office-zone--archived" aria-label="已归档长假区">
                  <header className="office-zone-head">
                    <div className="office-zone-title">
                      <UserCheck size={16} aria-hidden="true" />
                      <h2>长假归档区</h2>
                      <span className="badge">{groupedZones.archived.length}</span>
                    </div>
                  </header>
                  <div className="office-bot-grid">{groupedZones.archived.map(renderBotCard)}</div>
                </section>
              ) : null}
            </div>
          )}
        </div>

        {/* Right: Selected Bot Live Dossier + All-Hands Office Ticker */}
        <aside className="office-side-column" aria-label="工位详情与全员播报">
          {selectedBot ? (
            <section className="office-detail-card" aria-label={`${selectedBot.name} 实时档案`}>
              <div className="office-detail-head">
                <OfficeCharacter
                  botId={selectedBot.bot_id}
                  name={selectedBot.name}
                  color={selectedBot.ui_profile.color}
                  state={selectedBot.state}
                  size={68}
                />
                <div className="office-detail-title">
                  <div className="row-inline" style={{ justifyContent: "space-between", width: "100%" }}>
                    <h2 style={{ margin: 0, fontSize: "1.02rem" }}>{selectedBot.name}</h2>
                    <span className={`office-state-pill ${STATE_BADGE[selectedBot.state].toneClass}`}>
                      {STATE_BADGE[selectedBot.state].text}
                    </span>
                  </div>
                  <div className="mono muted" style={{ fontSize: "0.75rem" }}>
                    @{selectedBot.bot_id} · v{selectedBot.version} · {selectedBot.routing_tier}
                    {selectedBot.playbook ? ` · Playbook v${selectedBot.playbook.version}` : ""}
                  </div>
                  <div style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>{selectedBot.duty}</div>
                </div>
              </div>

              <div className="office-detail-speech">
                <div style={{ fontWeight: 600, fontSize: "0.82rem", marginBottom: 4 }}>
                  当前动态：{selectedBot.activity_label}
                </div>
                <div style={{ fontSize: "0.85rem" }}>{selectedBot.speech_bubble}</div>
              </div>

              {selectedBot.pending_tasks.length > 0 ? (
                <section className="office-pending-section" aria-label="待老板拍板处理">
                  <div className="office-pending-head">
                    <strong>待老板拍板处理 ({selectedBot.pending_tasks.length})</strong>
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

              <div className="office-stats-grid">
                <div className="office-stat-box">
                  <span className="office-stat-num">{selectedBot.today_stats.posts}</span>
                  <span className="office-stat-label">今日发帖</span>
                </div>
                <div className="office-stat-box">
                  <span className="office-stat-num">{selectedBot.today_stats.engagements}</span>
                  <span className="office-stat-label">今日互动</span>
                </div>
                <div className="office-stat-box">
                  <span className="office-stat-num">{selectedBot.today_stats.browses}</span>
                  <span className="office-stat-label">今日调研</span>
                </div>
                <div className="office-stat-box">
                  <span className="office-stat-num">{selectedBot.today_stats.rests}</span>
                  <span className="office-stat-label">今日摸鱼</span>
                </div>
              </div>

              {selectedBot.heartbeat ? (
                <div className="office-schedule-box">
                  <div className="office-schedule-row">
                    <span>拟人作息</span>
                    <span className="mono">
                      {String(selectedBot.heartbeat.active_start_hour).padStart(2, "0")}:00–
                      {String(selectedBot.heartbeat.active_end_hour).padStart(2, "0")}:00（约{" "}
                      {selectedBot.heartbeat.interval_minutes} 分/轮）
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
                </div>
              ) : null}

              <div className="row-inline" style={{ marginTop: 4 }}>
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => onSelectBot(selectedBot.bot_id)}
                >
                  <MessageSquare size={14} aria-hidden="true" />
                  查看任务 / 发消息
                </button>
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
                      ? "唤醒中..."
                      : selectedBot.state === "error"
                      ? "立即重试恢复"
                      : "立即唤醒巡航"}
                  </button>
                ) : null}
                {selectedBot.pending_tasks.some((t) => t.source_channel === "web") ? (
                  <button type="button" className="btn" onClick={onOpenApprovals}>
                    <Wrench size={14} aria-hidden="true" />
                    在审批队列打开
                  </button>
                ) : null}
              </div>

              {selectedBot.recent_activities.length > 0 ? (
                <div className="office-subfeed">
                  <h3 className="office-subheading">Ta 的近期动作记录</h3>
                  <ul className="office-timeline-list">
                    {selectedBot.recent_activities.slice(0, 5).map((act) => (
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
                </div>
              ) : null}
            </section>
          ) : null}

          <section className="office-feed-card" aria-label="全员实况动态播报">
            <h2 className="office-subheading" style={{ marginTop: 0 }}>
              全员自主巡航播报 ({snapshot?.recent_feed.length ?? 0})
            </h2>
            {snapshot && snapshot.recent_feed.length > 0 ? (
              <ul className="office-timeline-list">
                {snapshot.recent_feed.slice(0, 12).map((item) => (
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
        </aside>
      </div>
    </div>
  );
}
