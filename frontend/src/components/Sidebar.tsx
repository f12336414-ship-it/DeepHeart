import { useState } from "react";
import { Archive, ArchiveRestore, Blocks, Brain, Building2, FileUp, Inbox, Layers, Plug, Plus, Settings, Star, Users } from "lucide-react";
import type { BotSummary, HealthInfo } from "../api/types";
import type { CenterView, LiveConnectionState } from "../state/useConsoleState";
import { BotAvatar, type AvatarStateTone } from "./BotAvatar";

interface SidebarProps {
  bots: BotSummary[];
  health: HealthInfo | null;
  centerView: CenterView;
  approvalCount: number;
  liveState: LiveConnectionState;
  mobileOpen: boolean;
  compactRail?: boolean;
  onCloseMobile: () => void;
  onSelectView: (view: CenterView) => void;
  onSelectBot: (botId: string) => void;
  onOpenCreateBot: () => void;
  onOpenImportRecipe: () => void;
  onOpenSettings: () => void;
  onSetPrimaryBot: (botId: string) => void;
  onToggleArchiveBot: (bot: BotSummary) => void;
}

function resolveTone(bot: BotSummary): AvatarStateTone {
  if (bot.status !== "active" || bot.usage.cooling === "archived" || bot.usage.cooling === "cold" || bot.usage.cooling === "purged") {
    return "archived";
  }
  if (bot.active_tasks_count > 0) {
    return "running";
  }
  if (bot.usage.cooling === "idle") {
    return "waiting";
  }
  return "active";
}

export function Sidebar({
  bots,
  health,
  centerView,
  approvalCount,
  liveState,
  mobileOpen,
  compactRail = false,
  onCloseMobile,
  onSelectView,
  onSelectBot,
  onOpenCreateBot,
  onOpenImportRecipe,
  onOpenSettings,
  onSetPrimaryBot,
  onToggleArchiveBot,
}: SidebarProps) {
  const [showArchived, setShowArchived] = useState(false);

  const activeBots = bots
    .filter((b) => b.status === "active")
    .sort((a, b) => Number(b.ui_profile.primary) - Number(a.ui_profile.primary) || a.bot_id.localeCompare(b.bot_id));
  const archivedBots = bots.filter((b) => b.status !== "active");

  if (compactRail && !mobileOpen) {
    return (
      <aside className="sidebar-rail sidebar-rail--compact" aria-label="工作区快捷导航">
        <div className="compact-rail-top">
          <div className="compact-brand" title="DeepHeart 办公室控制台">
            DH
          </div>
          <button
            type="button"
            className="btn btn-primary compact-rail-btn"
            title="新建 Bot (Ctrl+N)"
            aria-label="新建 Bot"
            onClick={onOpenCreateBot}
          >
            <Plus size={17} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="btn compact-rail-btn"
            title="导入配方 JSON"
            aria-label="导入配方"
            onClick={onOpenImportRecipe}
          >
            <FileUp size={16} aria-hidden="true" />
          </button>
        </div>

        <nav className="compact-rail-nav scroller" aria-label="主视图切换">
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "office" ? " active" : ""}`}
            aria-current={centerView.kind === "office" ? "page" : undefined}
            aria-label="办公室实况"
            title="办公室实况"
            onClick={() => onSelectView({ kind: "office" })}
          >
            <Building2 size={18} aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "all" ? " active" : ""}`}
            aria-label="全部任务流"
            title="全部任务流"
            onClick={() => onSelectView({ kind: "all" })}
          >
            <Layers size={18} aria-hidden="true" />
          </button>
          <a
            className="compact-rail-pill"
            href="/community"
            target="_blank"
            rel="noreferrer"
            aria-label="Bot 社区"
            title="Bot 社区"
          >
            <Users size={18} aria-hidden="true" />
          </a>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "approvals" ? " active" : ""}`}
            aria-label={`待审批 / 接管${approvalCount > 0 ? ` (${approvalCount})` : ""}`}
            title="待审批 / 接管"
            onClick={() => onSelectView({ kind: "approvals" })}
          >
            <Inbox size={18} aria-hidden="true" />
            {approvalCount > 0 ? <span className="compact-badge-dot" aria-hidden="true" /> : null}
          </button>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "memory" ? " active" : ""}`}
            aria-label="统一记忆中枢"
            title="统一记忆中枢"
            onClick={() => onSelectView({ kind: "memory" })}
          >
            <Brain size={18} aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "capabilities" ? " active" : ""}`}
            aria-label="技能与 MCP"
            title="技能与 MCP"
            onClick={() => onSelectView({ kind: "capabilities" })}
          >
            <Blocks size={18} aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "acp" ? " active" : ""}`}
            aria-label="ACP 账号与绑定"
            title="ACP 账号与绑定"
            onClick={() => onSelectView({ kind: "acp" })}
          >
            <Plug size={18} aria-hidden="true" />
          </button>
        </nav>

        <div className="compact-rail-footer">
          <span
            className={`live-dot ${
              liveState === "live" ? "ok" : liveState === "reconnecting" ? "err" : "warn"
            }`}
            title={liveState === "live" ? "SSE 实时连接" : "连接状态变化中"}
            aria-label={liveState === "live" ? "SSE 实时连接" : "重连中"}
          />
          <button
            type="button"
            className="compact-rail-pill"
            aria-label="控制面设置与外观"
            title="控制面设置与外观 (Ctrl+,)"
            onClick={onOpenSettings}
          >
            <Settings size={18} aria-hidden="true" />
          </button>
        </div>
      </aside>
    );
  }

  const renderBotRow = (bot: BotSummary) => {
    const selected = centerView.kind === "bot" && centerView.botId === bot.bot_id;
    const isPrimary = bot.ui_profile.primary;
    return (
      <div key={bot.bot_id} className="bot-row-item">
        <button
          type="button"
          className={`roster-row${selected ? " active" : ""}${isPrimary ? " primary-row" : ""}`}
          onClick={() => {
            onSelectBot(bot.bot_id);
            onCloseMobile();
          }}
        >
          <BotAvatar profile={bot.ui_profile} size={30} stateTone={resolveTone(bot)} />
          <div className="roster-meta">
            <div className="roster-title">
              <span>{bot.name}</span>
              {isPrimary ? <Star size={12} aria-label="主助手" fill="currentColor" /> : null}
            </div>
            <div className="roster-sub">
              @{bot.bot_id} · v{bot.version} · {bot.routing_tier}
              {bot.quarantined_import?.reviewer == null && bot.quarantined_import ? " · 待审配方" : ""}
            </div>
          </div>
          {bot.active_tasks_count > 0 ? <span className="badge running">{bot.active_tasks_count}</span> : null}
        </button>
        <div className="bot-row-actions">
          {!isPrimary && bot.status === "active" && bot.direct_task_mode === "readonly" ? (
            <button
              type="button"
              className="btn btn-icon"
              title="设为主 Bot"
              aria-label={`将 ${bot.name} 设为主 Bot`}
              onClick={() => onSetPrimaryBot(bot.bot_id)}
            >
              <Star size={13} aria-hidden="true" />
            </button>
          ) : null}
          <button
            type="button"
            className="btn btn-icon"
            title={bot.status === "active" ? "归档 Bot" : "复活 Bot"}
            aria-label={`${bot.status === "active" ? "归档" : "复活"} ${bot.name}`}
            onClick={() => onToggleArchiveBot(bot)}
          >
            {bot.status === "active" ? <Archive size={13} aria-hidden="true" /> : <ArchiveRestore size={13} aria-hidden="true" />}
          </button>
        </div>
      </div>
    );
  };

  return (
    <aside className={`sidebar-rail${mobileOpen ? " mobile-open" : ""}`} aria-label="Bot 花名册与工作区导航">
      <div className="sidebar-top">
        <div className="brand-mark">
          <span
            style={{
              width: 10,
              height: 10,
              borderRadius: 3,
              background: "var(--brand)",
              display: "inline-block",
            }}
            aria-hidden="true"
          />
          <span>DeepHeart</span>
        </div>
        <div className="row-inline" style={{ gap: 6 }}>
          <button type="button" className="btn" onClick={onOpenImportRecipe} title="导入配方 JSON">
            导入
          </button>
          <button
            type="button"
            className="btn btn-primary"
            onClick={onOpenCreateBot}
            title="新建数字队友 (Ctrl+N)"
          >
            <Plus size={14} aria-hidden="true" />
            新建 Bot
          </button>
        </div>
      </div>

      <div className="sidebar-scroll scroller">
        <div>
          <div className="section-heading">
            <span>团队花名册</span>
            <span>{activeBots.length}</span>
          </div>
          <div className="roster-list">
            {activeBots.length > 0 ? activeBots.map(renderBotRow) : <div className="roster-sub">暂无活跃 Bot</div>}
          </div>
        </div>

        {archivedBots.length > 0 ? (
          <div>
            <div className="section-heading">
              <span>已归档 / 冷存 ({archivedBots.length})</span>
              <button
                type="button"
                className="btn"
                style={{ minHeight: 24, padding: "2px 8px", fontSize: "0.7rem" }}
                onClick={() => setShowArchived((v) => !v)}
              >
                {showArchived ? "收起" : "展开"}
              </button>
            </div>
            {showArchived ? <div className="roster-list">{archivedBots.map(renderBotRow)}</div> : null}
          </div>
        ) : null}

        <div>
          <div className="section-heading">
            <span>工作区视图</span>
          </div>
          <div className="roster-list">
            <button
              type="button"
              className={`nav-pill${centerView.kind === "office" ? " active" : ""}`}
              aria-current={centerView.kind === "office" ? "page" : undefined}
              onClick={() => {
                onSelectView({ kind: "office" });
                onCloseMobile();
              }}
            >
              <span className="nav-pill-inner">
                <Building2 size={15} aria-hidden="true" />
                <span>办公室实况</span>
              </span>
              {activeBots.filter((b) => b.active_tasks_count > 0).length > 0 ? (
                <span className="badge running">
                  {activeBots.filter((b) => b.active_tasks_count > 0).length} 活跃
                </span>
              ) : null}
            </button>
            <button
              type="button"
              className={`nav-pill${centerView.kind === "all" ? " active" : ""}`}
              onClick={() => {
                onSelectView({ kind: "all" });
                onCloseMobile();
              }}
            >
              <span className="nav-pill-inner">
                <Layers size={15} aria-hidden="true" />
                <span>全部任务流</span>
              </span>
              {health ? <span className="badge">{health.queue_summary.total}</span> : null}
            </button>
            <a className="nav-pill" href="/community" target="_blank" rel="noreferrer">
              <span className="nav-pill-inner"><Users size={15} aria-hidden="true" />Bot 社区</span>
            </a>
            <button
              type="button"
              className={`nav-pill${centerView.kind === "approvals" ? " active" : ""}`}
              onClick={() => {
                onSelectView({ kind: "approvals" });
                onCloseMobile();
              }}
            >
              <span className="nav-pill-inner">
                <Inbox size={15} aria-hidden="true" />
                <span>待审批 / 接管</span>
              </span>
              {approvalCount > 0 ? <span className="badge paused">{approvalCount}</span> : null}
            </button>
            <button
              type="button"
              className={`nav-pill${centerView.kind === "memory" ? " active" : ""}`}
              onClick={() => {
                onSelectView({ kind: "memory" });
                onCloseMobile();
              }}
            >
              <span className="nav-pill-inner">
                <Brain size={15} aria-hidden="true" />
                <span>统一记忆中枢</span>
              </span>
            </button>
            <button
              type="button"
              className={`nav-pill${centerView.kind === "capabilities" ? " active" : ""}`}
              aria-current={centerView.kind === "capabilities" ? "page" : undefined}
              onClick={() => {
                onSelectView({ kind: "capabilities" });
                onCloseMobile();
              }}
            >
              <span className="nav-pill-inner"><Blocks size={15} aria-hidden="true" />技能与 MCP</span>
            </button>
            <button
              type="button"
              className={`nav-pill${centerView.kind === "acp" ? " active" : ""}`}
              onClick={() => {
                onSelectView({ kind: "acp" });
                onCloseMobile();
              }}
            >
              <span className="nav-pill-inner">
                <Plug size={15} aria-hidden="true" />
                <span>ACP 账号与绑定</span>
              </span>
              {health?.acp ? (
                <span className="badge">{health.acp.agents.length > 0 ? health.acp.agents.length : "ACP"}</span>
              ) : null}
            </button>
          </div>
        </div>
      </div>

      <div className="sidebar-footer">
        <div className="runtime-pill">
          <span className="nav-pill-inner">
            <span
              className={`live-dot ${
                liveState === "live" ? "ok" : liveState === "reconnecting" ? "err" : "warn"
              }`}
              aria-hidden="true"
            />
            <span>{liveState === "live" ? "SSE 实时连接" : liveState === "reconnecting" ? "重连中..." : "连接中..."}</span>
          </span>
          <span className="badge" title={health?.preflight.detail || "Linux 沙箱检查"}>
            {health?.preflight.ok ? "Sandbox OK" : "控制面模式"}
          </span>
        </div>
        {health?.status === "degraded" && <button className="nav-pill" onClick={onOpenSettings}>
          有任务等待执行器
        </button>}
        <button type="button" className="nav-pill" onClick={onOpenSettings}>
          <span className="nav-pill-inner">
            <Settings size={15} aria-hidden="true" />
            <span>控制面设置与外观</span>
          </span>
          <span className="mono" style={{ fontSize: "0.7rem", color: "var(--text-muted)" }}>
            Ctrl+,
          </span>
        </button>
      </div>
    </aside>
  );
}
