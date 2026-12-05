import { useEffect, useState } from "react";
import { Menu, PanelRight, RefreshCw, X } from "lucide-react";
import { api } from "./api/client";
import type { BotSummary } from "./api/types";
import { AcpWorkspace } from "./components/AcpWorkspace";
import { BotAvatar } from "./components/BotAvatar";
import { CapabilityWorkspace } from "./components/CapabilityWorkspace";
import { CreateBotDialog } from "./components/CreateBotDialog";
import { ImportRecipeDialog } from "./components/ImportRecipeDialog";
import { InspectorPane } from "./components/InspectorPane";
import { LanguageSwitcher } from "./components/LanguageSwitcher";
import { MemoryWorkspace } from "./components/MemoryWorkspace";
import { OfficeWorkspace } from "./components/OfficeWorkspace";
import { SettingsDialog } from "./components/SettingsDialog";
import { Sidebar } from "./components/Sidebar";
import { TaskCard } from "./components/TaskCard";
import { TaskComposer } from "./components/TaskComposer";
import { useI18n } from "./state/i18n";
import { useThemePreference } from "./state/theme";
import { useConsoleState } from "./state/useConsoleState";

export function App() {
  const {
    health,
    bots,
    botDetail,
    tasks,
    selectedTaskId,
    selectedTaskDetail,
    events,
    liveState,
    centerView,
    setCenterView,
    inspectorTab,
    setInspectorTab,
    inspectorOpen,
    setInspectorOpen,
    loading,
    error,
    setError,
    approvalCount,
    hasMore, loadMore, focused, setFocused,
    refreshCore,
    selectTask,
    selectBot,
  } = useConsoleState();

  const theme = useThemePreference();
  const { t } = useI18n();
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [createBotOpen, setCreateBotOpen] = useState(false);
  const [importRecipeOpen, setImportRecipeOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const bot = params.get("bot");
    const view = params.get("view");
    if (bot) void selectBot(bot, true).catch(e => setError(e.message));
    else if (view === "office" || view === "approvals" || view === "memory" || view === "acp" || view === "capabilities") setCenterView({kind: view});
  }, [selectBot, setCenterView, setError]);

  // Global keyboard shortcuts: Ctrl/Cmd+N (new bot), Ctrl/Cmd+, (settings)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (!(e.ctrlKey || e.metaKey)) return;
      if (e.key.toLowerCase() === "n") {
        e.preventDefault();
        setCreateBotOpen(true);
      } else if (e.key === ",") {
        e.preventDefault();
        setSettingsOpen(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const handleSetPrimaryBot = async (botId: string) => {
    try {
      await api.updateBotProfile(botId, { primary: true });
      await refreshCore();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleToggleArchiveBot = async (bot: BotSummary) => {
    try {
      if (bot.status === "active") {
        await api.archiveBot(bot.bot_id);
      } else {
        await api.reviveBot(bot.bot_id);
      }
      await refreshCore();
      if (centerView.kind === "bot" && centerView.botId === bot.bot_id) {
        await selectBot(bot.bot_id);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleBotDeleted = async (botId: string) => {
    try {
      if (centerView.kind === "bot" && centerView.botId === botId) {
        setCenterView({ kind: "office" });
      }
      await refreshCore();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const visibleTasks = centerView.kind === "approvals"
    ? tasks.filter(task => task.pending_approval || task.pause_detail) : tasks;

  const activeBotSummary = centerView.kind === "bot" ? bots.find((b) => b.bot_id === centerView.botId) ?? null : null;
  const isOfficeView = centerView.kind === "office";
  const showInspector = inspectorOpen && centerView.kind !== "capabilities" && !isOfficeView;

  return (
    <div className={`app-shell${showInspector ? "" : " inspector-collapsed"}${isOfficeView ? " office-immersive" : ""}`}>
      <Sidebar
        bots={bots}
        health={health}
        centerView={centerView}
        approvalCount={approvalCount}
        liveState={liveState}
        mobileOpen={mobileMenuOpen}
        compactRail={isOfficeView}
        onCloseMobile={() => setMobileMenuOpen(false)}
        onSelectView={setCenterView}
        onSelectBot={(botId) => {
          void selectBot(botId, true);
        }}
        onOpenCreateBot={() => setCreateBotOpen(true)}
        onOpenImportRecipe={() => setImportRecipeOpen(true)}
        onOpenSettings={() => setSettingsOpen(true)}
        onSetPrimaryBot={handleSetPrimaryBot}
        onToggleArchiveBot={handleToggleArchiveBot}
      />

      <main className="center-workspace">
        <header className="workspace-header">
          <div className="header-title-group">
            <button
              type="button"
              className="btn btn-icon"
              aria-label={t("app.expandRosterAria")}
              onClick={() => setMobileMenuOpen((v) => !v)}
            >
              <Menu size={16} aria-hidden="true" />
            </button>
            {centerView.kind === "bot" && activeBotSummary ? (
              <>
                <BotAvatar profile={activeBotSummary.ui_profile} size={34} />
                <div>
                  <div style={{ fontWeight: 700, fontSize: "0.96rem" }}>
                    {activeBotSummary.name}{" "}
                    <span className="mono" style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                      @{activeBotSummary.bot_id} · v{activeBotSummary.version}
                    </span>
                  </div>
                  <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>{activeBotSummary.duty}</div>
                </div>
              </>
            ) : centerView.kind === "approvals" ? (
              <div>
                <div style={{ fontWeight: 700, fontSize: "0.98rem" }}>{t("app.view.approvals.title")}</div>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  {t("app.view.approvals.sub")}
                </div>
              </div>
            ) : centerView.kind === "memory" ? (
              <div>
                <div style={{ fontWeight: 700, fontSize: "0.98rem" }}>{t("app.view.memory.title")}</div>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  {t("app.view.memory.sub")}
                </div>
              </div>
            ) : centerView.kind === "office" ? (
              <div>
                <h1 className="registry-title">{t("app.view.office.title")}</h1>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  {t("app.view.office.sub")}
                </div>
              </div>
            ) : centerView.kind === "capabilities" ? (
              <h1 className="registry-title">{t("app.view.capabilities.title")}</h1>
            ) : centerView.kind === "acp" ? (
              <div>
                <div style={{ fontWeight: 700, fontSize: "0.98rem" }}>{t("app.view.acp.title")}</div>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  {t("app.view.acp.sub")}
                </div>
              </div>
            ) : (
              <div>
                <div style={{ fontWeight: 700, fontSize: "0.98rem" }}>{t("app.view.all.title")}</div>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  {t("app.view.all.stateDir", { dir: health?.state_dir ?? t("common.loading") })}
                </div>
              </div>
            )}
          </div>

          <div className="header-actions">
            <LanguageSwitcher />
            {centerView.kind === "bot" && activeBotSummary ? (
              <button
                type="button"
                className="btn"
                onClick={() => {
                  void selectBot(activeBotSummary.bot_id, true);
                }}
              >
                {t("app.bot.configAndVersions")}
              </button>
            ) : null}
            {centerView.kind !== "capabilities" && centerView.kind !== "office" && (
              <button type="button" className="btn btn-icon" title={t("common.refreshNow")} aria-label={t("common.refresh")} onClick={() => void refreshCore()}>
                <RefreshCw size={15} aria-hidden="true" />
              </button>
            )}
            {!inspectorOpen && centerView.kind !== "capabilities" && centerView.kind !== "office" ? (
              <button
                type="button"
                className="btn"
                onClick={() => setInspectorOpen(true)}
                aria-label={t("common.openInspectorAria")}
              >
                <PanelRight size={15} aria-hidden="true" />
                {t("common.inspector")}
              </button>
            ) : null}
          </div>
        </header>

        <div className="workspace-scroll scroller">
          {error ? (
            <div className="banner-error" role="alert" style={{ maxWidth: 860, margin: "0 auto 14px" }}>
              <span>{error}</span>
              <button type="button" className="btn btn-icon" aria-label={t("common.closeError")} onClick={() => setError(null)}>
                <X size={14} aria-hidden="true" />
              </button>
            </div>
          ) : null}

          {centerView.kind === "office" ? (
            <OfficeWorkspace
              onSelectBot={(botId) => {
                void selectBot(botId, false);
              }}
              onOpenApprovals={() => setCenterView({ kind: "approvals" })}
              onOpenCreateBot={() => setCreateBotOpen(true)}
              onRefreshBots={() => {
                void refreshCore();
              }}
              onError={setError}
            />
          ) : centerView.kind === "capabilities" ? (
            <CapabilityWorkspace bots={bots} />
          ) : centerView.kind === "memory" ? (
            <MemoryWorkspace bots={bots} onError={setError} />
          ) : centerView.kind === "acp" ? (
            <AcpWorkspace bots={bots} initialStatus={health?.acp ?? null} onChanged={refreshCore} onError={setError} />
          ) : (
            <div className="stream-column">
              {loading ? (
                <div className="empty-state">{t("app.connecting")}</div>
              ) : visibleTasks.length === 0 ? (
                <div className="empty-state">
                  {centerView.kind === "approvals"
                    ? t("app.empty.approvals")
                    : activeBotSummary
                    ? t("app.empty.bot", { name: activeBotSummary.name })
                    : t("app.empty.all")}
                </div>
              ) : (
                visibleTasks.map((task) => (
                  <TaskCard
                    key={task.task_id}
                    task={task}
                    selected={selectedTaskId === task.task_id}
                    onSelect={(id, tab) => void selectTask(id, tab)}
                    onUpdated={refreshCore}
                    onError={setError}
                  />
                ))
              )}
              {hasMore && <button type="button" className="btn" onClick={() => void loadMore()}>{t("app.loadMore")}</button>}
            </div>
          )}
        </div>

        {centerView.kind === "bot" && !activeBotSummary?.direct_task_mode ? (
          <div className="composer-dock">{activeBotSummary?.status === "archived"
            ? t("app.dock.archived")
            : activeBotSummary?.bot_id === "reviewer"
              ? t("app.dock.reviewer")
              : t("app.dock.unavailable")}</div>
        ) : centerView.kind !== "memory" && centerView.kind !== "acp" && centerView.kind !== "capabilities" && centerView.kind !== "office" ? (
          <TaskComposer
            key={activeBotSummary ? `bot:${activeBotSummary.bot_id}:${activeBotSummary.direct_task_mode}` : centerView.kind}
            recipient={activeBotSummary}
            defaultBotId={bots.find(bot => bot.ui_profile.primary)?.bot_id}
            health={health}
            onError={setError}
            focused={Boolean(focused)}
            onConversation={setFocused}
            onSubmitted={async (createdTaskId) => {
              setError(null);
              await Promise.all([selectTask(createdTaskId), refreshCore()]);
            }}
          />
        ) : null}
      </main>

      <InspectorPane
        key={JSON.stringify([centerView, focused])}
        open={showInspector}
        tab={inspectorTab}
        onChangeTab={setInspectorTab}
        onClose={() => setInspectorOpen(false)}
        events={focused || centerView.kind === "bot" || centerView.kind === "approvals"
          ? events.filter(event => visibleTasks.some(task => task.task_id === event.task_id)) : events}
        liveState={liveState}
        task={visibleTasks.some(task => task.task_id === selectedTaskDetail?.task_id) ? selectedTaskDetail : null}
        bot={botDetail}
        acp={health?.acp ?? null}
        onOpenAcpWorkspace={() => setCenterView({ kind: "acp" })}
        onRefreshTask={async (id) => {
          await refreshCore();
          await selectTask(id);
        }}
        onRefreshBot={async (botId) => {
          await refreshCore();
          await selectBot(botId);
        }}
        onDeleteBot={handleBotDeleted}
        onError={setError}
      />

      <CreateBotDialog
        open={createBotOpen}
        onClose={() => setCreateBotOpen(false)}
        onError={setError}
        onCreated={async (botId) => {
          await refreshCore();
          await selectBot(botId, true);
        }}
      />

      <ImportRecipeDialog
        open={importRecipeOpen}
        onClose={() => setImportRecipeOpen(false)}
        onError={setError}
        onImported={async (botId) => {
          await refreshCore();
          await selectBot(botId, true);
        }}
      />

      <SettingsDialog
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        health={health}
        preference={theme.preference}
        systemDark={theme.systemDark}
        onChangeTheme={theme.setPreference}
        onOpenAcpWorkspace={() => setCenterView({ kind: "acp" })}
        onGcDone={refreshCore}
        onError={setError}
      />
    </div>
  );
}
