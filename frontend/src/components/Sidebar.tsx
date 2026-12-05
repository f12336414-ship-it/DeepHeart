import { useState } from "react";
import { Archive, ArchiveRestore, Blocks, Brain, Building2, FileUp, Inbox, Layers, Plug, Plus, Settings, Star, Users } from "lucide-react";
import type { BotSummary, HealthInfo } from "../api/types";
import { useI18n } from "../state/i18n";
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
  const { t } = useI18n();
  const [showArchived, setShowArchived] = useState(false);

  const activeBots = bots
    .filter((b) => b.status === "active")
    .sort((a, b) => Number(b.ui_profile.primary) - Number(a.ui_profile.primary) || a.bot_id.localeCompare(b.bot_id));
  const archivedBots = bots.filter((b) => b.status !== "active");

  if (compactRail && !mobileOpen) {
    return (
      <aside className="sidebar-rail sidebar-rail--compact" aria-label={t("sidebar.railAria")}>
        <div className="compact-rail-top">
          <div className="compact-brand" title={t("sidebar.brandTitle")}>
            DH
          </div>
          <button
            type="button"
            className="btn btn-primary compact-rail-btn"
            title={t("sidebar.newBotRailTitle")}
            aria-label={t("sidebar.newBot")}
            onClick={onOpenCreateBot}
          >
            <Plus size={17} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="btn compact-rail-btn"
            title={t("sidebar.importTitle")}
            aria-label={t("sidebar.importAria")}
            onClick={onOpenImportRecipe}
          >
            <FileUp size={16} aria-hidden="true" />
          </button>
        </div>

        <nav className="compact-rail-nav scroller" aria-label={t("sidebar.navAria")}>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "office" ? " active" : ""}`}
            aria-current={centerView.kind === "office" ? "page" : undefined}
            aria-label={t("sidebar.nav.office")}
            title={t("sidebar.nav.office")}
            onClick={() => onSelectView({ kind: "office" })}
          >
            <Building2 size={18} aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "all" ? " active" : ""}`}
            aria-label={t("sidebar.nav.all")}
            title={t("sidebar.nav.all")}
            onClick={() => onSelectView({ kind: "all" })}
          >
            <Layers size={18} aria-hidden="true" />
          </button>
          <a
            className="compact-rail-pill"
            href="/community"
            target="_blank"
            rel="noreferrer"
            aria-label={t("sidebar.nav.community")}
            title={t("sidebar.nav.community")}
          >
            <Users size={18} aria-hidden="true" />
          </a>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "approvals" ? " active" : ""}`}
            aria-label={approvalCount > 0 ? t("sidebar.nav.approvalsWithCount", { count: approvalCount }) : t("sidebar.nav.approvals")}
            title={t("sidebar.nav.approvals")}
            onClick={() => onSelectView({ kind: "approvals" })}
          >
            <Inbox size={18} aria-hidden="true" />
            {approvalCount > 0 ? <span className="compact-badge-dot" aria-hidden="true" /> : null}
          </button>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "memory" ? " active" : ""}`}
            aria-label={t("sidebar.nav.memory")}
            title={t("sidebar.nav.memory")}
            onClick={() => onSelectView({ kind: "memory" })}
          >
            <Brain size={18} aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "capabilities" ? " active" : ""}`}
            aria-label={t("sidebar.nav.capabilities")}
            title={t("sidebar.nav.capabilities")}
            onClick={() => onSelectView({ kind: "capabilities" })}
          >
            <Blocks size={18} aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`compact-rail-pill${centerView.kind === "acp" ? " active" : ""}`}
            aria-label={t("sidebar.nav.acp")}
            title={t("sidebar.nav.acp")}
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
            title={liveState === "live" ? t("sidebar.sseLive") : t("sidebar.sseChangingTitle")}
            aria-label={liveState === "live" ? t("sidebar.sseLive") : t("sidebar.sseReconnecting")}
          />
          <button
            type="button"
            className="compact-rail-pill"
            aria-label={t("sidebar.settings")}
            title={t("sidebar.settingsTitle")}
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
              {isPrimary ? <Star size={12} aria-label={t("sidebar.primaryAssistant")} fill="currentColor" /> : null}
            </div>
            <div className="roster-sub">
              @{bot.bot_id} · v{bot.version} · {bot.routing_tier}
              {bot.quarantined_import?.reviewer == null && bot.quarantined_import ? t("sidebar.pendingReview") : ""}
            </div>
          </div>
          {bot.active_tasks_count > 0 ? <span className="badge running">{bot.active_tasks_count}</span> : null}
        </button>
        <div className="bot-row-actions">
          {!isPrimary && bot.status === "active" && bot.direct_task_mode === "readonly" ? (
            <button
              type="button"
              className="btn btn-icon"
              title={t("sidebar.setPrimary")}
              aria-label={t("sidebar.setPrimaryAria", { name: bot.name })}
              onClick={() => onSetPrimaryBot(bot.bot_id)}
            >
              <Star size={13} aria-hidden="true" />
            </button>
          ) : null}
          <button
            type="button"
            className="btn btn-icon"
            title={bot.status === "active" ? t("sidebar.archiveBot") : t("sidebar.reviveBot")}
            aria-label={`${bot.status === "active" ? t("sidebar.archiveBot") : t("sidebar.reviveBot")} ${bot.name}`}
            onClick={() => onToggleArchiveBot(bot)}
          >
            {bot.status === "active" ? <Archive size={13} aria-hidden="true" /> : <ArchiveRestore size={13} aria-hidden="true" />}
          </button>
        </div>
      </div>
    );
  };

  return (
    <aside className={`sidebar-rail${mobileOpen ? " mobile-open" : ""}`} aria-label={t("sidebar.fullAria")}>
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
          <button type="button" className="btn" onClick={onOpenImportRecipe} title={t("sidebar.importTitle")}>
            {t("sidebar.import")}
          </button>
          <button
            type="button"
            className="btn btn-primary"
            onClick={onOpenCreateBot}
            title={t("sidebar.newBotTitle")}
          >
            <Plus size={14} aria-hidden="true" />
            {t("sidebar.newBot")}
          </button>
        </div>
      </div>

      <div className="sidebar-scroll scroller">
        <div>
          <div className="section-heading">
            <span>{t("sidebar.roster")}</span>
            <span>{activeBots.length}</span>
          </div>
          <div className="roster-list">
            {activeBots.length > 0 ? activeBots.map(renderBotRow) : <div className="roster-sub">{t("sidebar.noActiveBots")}</div>}
          </div>
        </div>

        {archivedBots.length > 0 ? (
          <div>
            <div className="section-heading">
              <span>{t("sidebar.archivedSection", { count: archivedBots.length })}</span>
              <button
                type="button"
                className="btn"
                style={{ minHeight: 24, padding: "2px 8px", fontSize: "0.7rem" }}
                onClick={() => setShowArchived((v) => !v)}
              >
                {showArchived ? t("common.collapse") : t("common.expand")}
              </button>
            </div>
            {showArchived ? <div className="roster-list">{archivedBots.map(renderBotRow)}</div> : null}
          </div>
        ) : null}

        <div>
          <div className="section-heading">
            <span>{t("sidebar.workspaceViews")}</span>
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
                <span>{t("sidebar.nav.office")}</span>
              </span>
              {activeBots.filter((b) => b.active_tasks_count > 0).length > 0 ? (
                <span className="badge running">
                  {t("sidebar.activeBadge", { count: activeBots.filter((b) => b.active_tasks_count > 0).length })}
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
                <span>{t("sidebar.nav.all")}</span>
              </span>
              {health ? <span className="badge">{health.queue_summary.total}</span> : null}
            </button>
            <a className="nav-pill" href="/community" target="_blank" rel="noreferrer">
              <span className="nav-pill-inner"><Users size={15} aria-hidden="true" />{t("sidebar.nav.community")}</span>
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
                <span>{t("sidebar.nav.approvals")}</span>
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
                <span>{t("sidebar.nav.memory")}</span>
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
              <span className="nav-pill-inner"><Blocks size={15} aria-hidden="true" />{t("sidebar.nav.capabilities")}</span>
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
                <span>{t("sidebar.nav.acp")}</span>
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
            <span>{liveState === "live" ? t("sidebar.sseLive") : liveState === "reconnecting" ? t("sidebar.sseReconnecting") : t("sidebar.sseConnecting")}</span>
          </span>
          <span className="badge" title={health?.preflight.detail || t("sidebar.sandboxTitle")}>
            {health?.preflight.ok ? "Sandbox OK" : t("sidebar.controlPlaneMode")}
          </span>
        </div>
        {health?.status === "degraded" && <button className="nav-pill" onClick={onOpenSettings}>
          {t("sidebar.degradedHint")}
        </button>}
        <button type="button" className="nav-pill" onClick={onOpenSettings}>
          <span className="nav-pill-inner">
            <Settings size={15} aria-hidden="true" />
            <span>{t("sidebar.settings")}</span>
          </span>
          <span className="mono" style={{ fontSize: "0.7rem", color: "var(--text-muted)" }}>
            Ctrl+,
          </span>
        </button>
      </div>
    </aside>
  );
}
