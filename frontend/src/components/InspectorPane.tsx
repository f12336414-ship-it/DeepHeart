import { useEffect, useState, type FormEvent } from "react";
import { Activity, Bot, FileText, Pause, Play, Send, X } from "lucide-react";
import { api } from "../api/client";
import type { AcpStatusInfo, BotDetail, TaskDetail, TaskEvent } from "../api/types";
import type { InspectorTab, LiveConnectionState } from "../state/useConsoleState";
import { BotDetailPanel } from "./BotDetailPanel";
import { DiffViewer } from "./DiffViewer";

interface InspectorPaneProps {
  open: boolean;
  tab: InspectorTab;
  onChangeTab: (tab: InspectorTab) => void;
  onClose: () => void;
  events: TaskEvent[];
  liveState: LiveConnectionState;
  task: TaskDetail | null;
  bot: BotDetail | null;
  acp?: AcpStatusInfo | null;
  onOpenAcpWorkspace?: () => void;
  onRefreshTask: (taskId: string) => Promise<void>;
  onRefreshBot: (botId: string) => Promise<void>;
  onDeleteBot?: (botId: string) => Promise<void>;
  onError: (msg: string) => void;
}

export function InspectorPane({
  open,
  tab,
  onChangeTab,
  onClose,
  events,
  liveState,
  task,
  bot,
  acp,
  onOpenAcpWorkspace,
  onRefreshTask,
  onRefreshBot,
  onDeleteBot,
  onError,
}: InspectorPaneProps) {
  const [frozenEvents, setFrozenEvents] = useState<TaskEvent[] | null>(null);
  const [filterByTask, setFilterByTask] = useState(false);
  const [patchText, setPatchText] = useState<string | null>(null);
  const [selectedArtifact, setSelectedArtifact] = useState<{ filename: string; text: string; is_binary: boolean } | null>(
    null,
  );
  const [pubRemote, setPubRemote] = useState("");
  const [pubBranch, setPubBranch] = useState("main");
  const [pubResult, setPubResult] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setPatchText(null);
    setSelectedArtifact(null);
    setPubResult(null);
    if (!task || task.status !== "completed" || !task.relay?.approved_patch_id) return;
    let active = true;
    api
      .getTaskPatch(task.task_id)
      .then((res) => {
        if (active) setPatchText(res.patch);
      })
      .catch(() => {
        if (active) setPatchText(null);
      });
    return () => {
      active = false;
    };
  }, [task?.task_id, task?.status, task?.relay?.approved_patch_id]);

  if (!open) {
    return null;
  }

  const eventSource = frozenEvents ?? events;
  const visibleEvents = (filterByTask && task ? eventSource.filter((e) => e.task_id === task.task_id) : eventSource)
    .slice(-80)
    .reverse();

  const inspectArtifact = async (artifactId: string) => {
    if (!task) return;
    setBusy(true);
    try {
      const res = await api.getTaskArtifact(task.task_id, artifactId);
      setSelectedArtifact({ filename: res.filename, text: res.text, is_binary: res.is_binary });
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handlePublish = async (e: FormEvent) => {
    e.preventDefault();
    if (!task || !pubRemote.trim() || !pubBranch.trim()) return;
    setBusy(true);
    try {
      const res = await api.publishTask(task.task_id, {
        remote: pubRemote.trim(),
        branch: pubBranch.trim(),
      });
      setPubResult(JSON.stringify(res, null, 2));
      await onRefreshTask(task.task_id);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <aside className="inspector-pane" aria-label="右侧 Bot 工作台检查器">
      <div className="inspector-tabs">
        <div className="segmented" role="tablist" aria-label="检查器面板">
          <button type="button" aria-pressed={tab === "events"} onClick={() => onChangeTab("events")}>
            <Activity size={13} aria-hidden="true" style={{ marginRight: 4 }} />
            实时事件
          </button>
          <button type="button" aria-pressed={tab === "artifacts"} onClick={() => onChangeTab("artifacts")}>
            <FileText size={13} aria-hidden="true" style={{ marginRight: 4 }} />
            Diff 与产物
          </button>
          <button type="button" aria-pressed={tab === "bot"} onClick={() => onChangeTab("bot")}>
            <Bot size={13} aria-hidden="true" style={{ marginRight: 4 }} />
            Bot 配置
          </button>
        </div>
        <button type="button" className="btn btn-icon" aria-label="收起右侧检查器" onClick={onClose}>
          <X size={15} aria-hidden="true" />
        </button>
      </div>

      <div className="inspector-body scroller">
        {tab === "events" ? (
          <>
            <div className="row-inline" style={{ justifyContent: "space-between" }}>
              <span className="badge">
                {liveState === "live" ? "Live SSE" : liveState === "reconnecting" ? "Stale / 重连中" : "连接中"}
              </span>
              <div className="row-inline" style={{ gap: 6 }}>
                <label className="row-inline" style={{ fontSize: "0.75rem" }}>
                  <input
                    type="checkbox"
                    checked={filterByTask}
                    onChange={(e) => setFilterByTask(e.target.checked)}
                    disabled={!task}
                  />
                  仅看当前任务
                </label>
                <button
                  type="button"
                  className="btn"
                  style={{ minHeight: 28, padding: "2px 8px", fontSize: "0.74rem" }}
                  onClick={() => setFrozenEvents((prev) => (prev === null ? events : null))}
                >
                  {frozenEvents !== null ? <Play size={12} aria-hidden="true" /> : <Pause size={12} aria-hidden="true" />}
                  {frozenEvents !== null ? "继续" : "暂停"}
                </button>
              </div>
            </div>
            {visibleEvents.length === 0 ? (
              <div className="empty-state">暂无队列事件记录。提交或控制任务后会实时推入此处。</div>
            ) : (
              visibleEvents.map((ev) => (
                <div key={ev.cursor} className="card" style={{ padding: "8px 10px" }}>
                  <div className="row-inline" style={{ justifyContent: "space-between", fontSize: "0.74rem" }}>
                    <span className="badge">{ev.kind}</span>
                    <span className="mono" style={{ color: "var(--text-muted)" }}>
                      #{ev.cursor}
                    </span>
                  </div>
                  <div className="mono" style={{ fontSize: "0.74rem", marginTop: 4, wordBreak: "break-all" }}>
                    {ev.task_id}
                  </div>
                  <div
                    className="mono"
                    style={{ fontSize: "0.72rem", color: "var(--text-muted)", marginTop: 4, whiteSpace: "pre-wrap", wordBreak: "break-all" }}
                  >
                    {JSON.stringify(ev.body)}
                  </div>
                </div>
              ))
            )}
          </>
        ) : null}

        {tab === "artifacts" ? (
          !task ? (
            <div className="empty-state">点击中间任意任务卡片，在此查看产物快照、Patch Diff 和受控 Git 发布面板。</div>
          ) : (
            <>
              <div className="card">
                <div className="row-inline" style={{ justifyContent: "space-between" }}>
                  <strong className="mono" style={{ fontSize: "0.82rem" }}>
                    {task.task_id}
                  </strong>
                  <span className={`badge ${task.status}`}>{task.status}</span>
                </div>
                <div style={{ fontSize: "0.76rem", color: "var(--text-muted)", marginTop: 4 }}>
                  产物数：{task.artifacts.length} · 事件数：{task.events.length}
                </div>
              </div>

              {patchText !== null ? <DiffViewer patch={patchText} taskId={task.task_id} /> : null}

              {task.status === "completed" && task.relay?.approved_patch_id ? (
                <form className="card" onSubmit={handlePublish} style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  <div style={{ fontWeight: 700, fontSize: "0.85rem" }}>受控 Git 发布 (Publish)</div>
                  <input
                    className="input mono"
                    placeholder="远端 HTTPS URL 或 bare 仓库绝对路径"
                    aria-label="发布远端仓库"
                    value={pubRemote}
                    onChange={(e) => setPubRemote(e.target.value)}
                    required
                  />
                  <div className="row-inline">
                    <input
                      className="input mono"
                      placeholder="目标分支"
                      aria-label="发布分支"
                      value={pubBranch}
                      onChange={(e) => setPubBranch(e.target.value)}
                      required
                    />
                    <button type="submit" className="btn btn-primary" disabled={busy}>
                      <Send size={13} aria-hidden="true" />
                      发布
                    </button>
                  </div>
                  {pubResult ? (
                    <pre className="summary-box mono" style={{ fontSize: "0.73rem" }}>
                      {pubResult}
                    </pre>
                  ) : null}
                </form>
              ) : null}

              <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                <div style={{ fontWeight: 700, fontSize: "0.85rem" }}>只读产物快照 ({task.artifacts.length})</div>
                {task.artifacts.length === 0 ? (
                  <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>当前任务无已存产物。</div>
                ) : (
                  task.artifacts.map((art) => (
                    <button
                      key={art.artifact_id}
                      type="button"
                      className="nav-pill"
                      onClick={() => inspectArtifact(art.artifact_id)}
                    >
                      <span className="mono" style={{ fontSize: "0.78rem" }}>
                        {art.filename}
                      </span>
                      <span className="badge mono">{art.size_bytes} B</span>
                    </button>
                  ))
                )}
                {selectedArtifact ? (
                  <div>
                    <div className="field-label" style={{ marginBottom: 4 }}>
                      预览：{selectedArtifact.filename}
                    </div>
                    <pre className="summary-box mono" style={{ fontSize: "0.74rem", maxHeight: 240, overflow: "auto" }}>
                      {selectedArtifact.is_binary ? "[二进制内容无法直接以 UTF-8 预览]" : selectedArtifact.text}
                    </pre>
                  </div>
                ) : null}
              </div>
            </>
          )
        ) : null}

        {tab === "bot" ? (
          <BotDetailPanel
            bot={bot}
            acp={acp}
            onOpenAcpWorkspace={onOpenAcpWorkspace}
            onUpdated={onRefreshBot}
            onDeleted={onDeleteBot}
            onError={onError}
          />
        ) : null}
      </div>
    </aside>
  );
}
