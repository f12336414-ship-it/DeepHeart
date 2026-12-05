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
import { MemoryWorkspace } from "./components/MemoryWorkspace";
import { OfficeWorkspace } from "./components/OfficeWorkspace";
import { SettingsDialog } from "./components/SettingsDialog";
import { Sidebar } from "./components/Sidebar";
import { TaskCard } from "./components/TaskCard";
import { TaskComposer } from "./components/TaskComposer";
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
              aria-label="展开团队花名册"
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
                <div style={{ fontWeight: 700, fontSize: "0.98rem" }}>待人工审批与浏览器接管</div>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  仅高危动作或外部认证暂停的任务出现在此
                </div>
              </div>
            ) : centerView.kind === "memory" ? (
              <div>
                <div style={{ fontWeight: 700, fontSize: "0.98rem" }}>统一记忆中枢 (Global / Space / Bot)</div>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  管理核心投影规则、检索长期沉淀事实并审核候选记忆
                </div>
              </div>
            ) : centerView.kind === "office" ? (
              <div>
                <h1 className="registry-title">办公室实况 · 干活还是摸鱼</h1>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  实时透视每个数字员工此刻在工位敲代码、跑调研、等老板拍板，还是在茶水间摸鱼睡觉
                </div>
              </div>
            ) : centerView.kind === "capabilities" ? (
              <h1 className="registry-title">技能与 MCP 注册中心</h1>
            ) : centerView.kind === "acp" ? (
              <div>
                <div style={{ fontWeight: 700, fontSize: "0.98rem" }}>ACP 外部账号与 Bot 执行绑定</div>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  添加 Codex / AGY / Claude / OpenCode 等 ACP Agent，并绑定给 Coder / Reviewer 角色
                </div>
              </div>
            ) : (
              <div>
                <div style={{ fontWeight: 700, fontSize: "0.98rem" }}>全部任务与接力动态</div>
                <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                  状态目录：{health?.state_dir ?? "加载中..."}
                </div>
              </div>
            )}
          </div>

          <div className="header-actions">
            {centerView.kind === "bot" && activeBotSummary ? (
              <button
                type="button"
                className="btn"
                onClick={() => {
                  void selectBot(activeBotSummary.bot_id, true);
                }}
              >
                配置与版本
              </button>
            ) : null}
            {centerView.kind !== "capabilities" && centerView.kind !== "office" && (
              <button type="button" className="btn btn-icon" title="立即刷新" aria-label="刷新状态" onClick={() => void refreshCore()}>
                <RefreshCw size={15} aria-hidden="true" />
              </button>
            )}
            {!inspectorOpen && centerView.kind !== "capabilities" && centerView.kind !== "office" ? (
              <button
                type="button"
                className="btn"
                onClick={() => setInspectorOpen(true)}
                aria-label="打开右侧工作台检查器"
              >
                <PanelRight size={15} aria-hidden="true" />
                检查器
              </button>
            ) : null}
          </div>
        </header>

        <div className="workspace-scroll scroller">
          {error ? (
            <div className="banner-error" role="alert" style={{ maxWidth: 860, margin: "0 auto 14px" }}>
              <span>{error}</span>
              <button type="button" className="btn btn-icon" aria-label="清除错误提示" onClick={() => setError(null)}>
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
                <div className="empty-state">正在连接本地 DeepHeart 控制面...</div>
              ) : visibleTasks.length === 0 ? (
                <div className="empty-state">
                  {centerView.kind === "approvals"
                    ? "当前没有等待人工审批或浏览器接管的任务。"
                    : activeBotSummary
                    ? `「${activeBotSummary.name}」暂无任务记录。`
                    : "当前视图尚无任务记录。可在下方直接派发只读分析、编码接力或网页研究任务。"}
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
              {hasMore && <button type="button" className="btn" onClick={() => void loadMore()}>加载更早的任务</button>}
            </div>
          )}
        </div>

        {centerView.kind === "bot" && !activeBotSummary?.direct_task_mode ? (
          <div className="composer-dock">{activeBotSummary?.status === "archived"
            ? "该 Bot 已归档，恢复后可按其职责接单。"
            : activeBotSummary?.bot_id === "reviewer"
              ? "Reviewer 会在编码任务产生候选改动后接手复审。"
              : "该 Bot 当前没有可直接派发的任务入口。"}</div>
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
