import { useState } from "react";
import { ArrowRight, Download, FileCode2, GitBranch, Navigation, RotateCcw, XOctagon } from "lucide-react";
import { api } from "../api/client";
import type { TaskSummary } from "../api/types";
import type { InspectorTab } from "../state/useConsoleState";
import { ApprovalCard } from "./ApprovalCard";
import { NotificationStatus } from "./NotificationStatus";

interface TaskCardProps {
  task: TaskSummary;
  selected: boolean;
  onSelect: (taskId: string, tab?: InspectorTab) => void;
  onUpdated: () => Promise<void>;
  onError: (msg: string) => void;
}

export function TaskCard({ task, selected, onSelect, onUpdated, onError }: TaskCardProps) {
  const [steerOpen, setSteerOpen] = useState(false);
  const [steerText, setSteerText] = useState("");
  const [busy, setBusy] = useState(false);

  const payload = task.payload || {};
  const requestText =
    typeof payload.request === "string"
      ? payload.request
      : typeof payload.kind === "string"
        ? `[${payload.kind}] ${JSON.stringify(payload)}`
        : JSON.stringify(payload);
  const hops = task.relay?.trace ?? [];
  const summary =
    task.relay?.summary ||
    (task.result && typeof task.result.summary === "string" ? task.result.summary : "") ||
    (task.status === "failed" && typeof task.result?.public_error === "string" ? task.result.public_error : "") ||
    task.error ||
    "";

  const active = task.status === "queued" || task.status === "running" || task.status === "paused";
  const notificationAccess = task.result?.tool === "notifications.status" && payload.web_dialog
    ? (task.result.notification_access ?? { linked: false }) : null;
  const needsAccount = task.pause_detail?.kind === "connection_authorization" || task.pause_detail?.kind === "connection_identification";
  const specificPauseAction = needsAccount || ["clarification", "xiaohongshu_login"].includes(String(task.pause_detail?.kind));
  const canResume = task.status === "paused" && !task.pending_approval && !specificPauseAction;

  const submitSteer = async () => {
    if (!steerText.trim()) return;
    setBusy(true);
    try {
      await api.steerTask(task.task_id, {
        instruction: steerText.trim(),
        expected_version: task.control.steer_version,
      });
      setSteerText("");
      setSteerOpen(false);
      await onUpdated();
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCancel = async () => {
    setBusy(true);
    try {
      await api.cancelTask(task.task_id);
      await onUpdated();
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleResume = async () => {
    setBusy(true);
    try {
      await api.resumeTask(task.task_id, task.pause_version);
      await onUpdated();
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <article
      className={`card${selected ? " selected" : ""}`}
      aria-label={`任务 ${task.task_id}`}
      onClick={() => onSelect(task.task_id)}
    >
      <div className="card-header">
        <div className="row-inline" style={{ gap: 6 }}>
          <span className={`badge ${task.status}`}>{task.status}</span>
          <span className="badge mono">pool:{task.pool}</span>
          <span className="badge mono">P{task.priority}</span>
          {typeof payload.routed_from === "string" && typeof payload.bot_id === "string" ? (
            <span className="badge mono" title="接单 Bot">@{payload.bot_id}</span>
          ) : null}
          {task.control.steer_version > 0 ? (
            <span className="badge mono">steer_v{task.control.steer_version}</span>
          ) : null}
          {task.cancel_requested && task.status !== "cancelled" ? (
            <span className="badge failed">取消请求中</span>
          ) : null}
        </div>
        <span className="mono" style={{ fontSize: "0.75rem", color: "var(--text-muted)" }}>
          {task.task_id}
        </span>
      </div>

      <div style={{ fontSize: "0.94rem", fontWeight: 600, marginBottom: 4 }}>{requestText}</div>

      {task.status === "running" && (payload.choose_tool === true || payload.kind === "connection") && !payload.tool_call ? (
        <div role="status" style={{ color: "var(--text-muted)", fontSize: "0.82rem" }}>正在选择处理工具…</div>
      ) : null}

      {typeof payload.repo === "string" ? (
        <div className="row-inline mono" style={{ fontSize: "0.74rem", color: "var(--text-muted)" }}>
          <GitBranch size={13} aria-hidden="true" />
          <span>{payload.repo}</span>
        </div>
      ) : null}

      {hops.length > 0 ? (
        <div className="hop-strip" aria-label="接力时间线">
          {hops.map((hop, idx) => (
            <span key={`${hop.number}-${hop.role}`} className="row-inline" style={{ gap: 4 }}>
              {idx > 0 ? <ArrowRight size={13} aria-hidden="true" style={{ color: "var(--text-muted)" }} /> : null}
              <span className="hop-node">
                <strong>棒{hop.number}</strong>
                <span>{hop.role}</span>
                <span className="mono" style={{ color: "var(--text-muted)" }}>
                  v{hop.bot_version}
                </span>
                <span className={`badge ${hop.outcome}`}>{hop.outcome}</span>
              </span>
            </span>
          ))}
          {task.relay?.next_role ? (
            <span className="row-inline" style={{ gap: 4 }}>
              <ArrowRight size={13} aria-hidden="true" />
              <span className="hop-node">下一棒: {task.relay.next_role}</span>
            </span>
          ) : null}
        </div>
      ) : null}

      {notificationAccess && typeof notificationAccess === "object" && "linked" in notificationAccess ? (
        <NotificationStatus key={task.task_id} taskId={task.task_id} summary={summary}
          linked={notificationAccess.linked === true} onError={onError} />
      ) : summary ? <div className="summary-box">{summary}</div> : null}

      <div onClick={(e) => e.stopPropagation()}>
        <ApprovalCard task={task} onUpdated={onUpdated} onError={onError} />
      </div>

      {steerOpen ? (
        <div
          className="row-inline"
          style={{ marginTop: 10 }}
          onClick={(e) => e.stopPropagation()}
        >
          <input
            type="text"
            className="input"
            placeholder="输入新的纠偏指令，将在下一个接棒边界生效..."
            aria-label="纠偏指令"
            value={steerText}
            onChange={(e) => setSteerText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                void submitSteer();
              }
            }}
          />
          <button type="button" className="btn btn-primary" disabled={busy || !steerText.trim()} onClick={submitSteer}>
            发送纠偏
          </button>
          <button type="button" className="btn" onClick={() => setSteerOpen(false)}>
            收起
          </button>
        </div>
      ) : null}

      <div
        className="row-inline"
        style={{ marginTop: 10, justifyContent: "space-between" }}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="row-inline" style={{ gap: 6 }}>
          {active && payload.kind !== "connection" ? (
            <button type="button" className="btn" disabled={busy} onClick={() => setSteerOpen((v) => !v)}>
              <Navigation size={13} aria-hidden="true" />
              中途纠偏
            </button>
          ) : null}
          {canResume ? (
            <button type="button" className="btn" disabled={busy} onClick={handleResume}>
              <RotateCcw size={13} aria-hidden="true" />
              恢复
            </button>
          ) : null}
          {active ? (
            <button type="button" className="btn btn-danger" disabled={busy} onClick={handleCancel}>
              <XOctagon size={13} aria-hidden="true" />
              取消任务
            </button>
          ) : null}
        </div>
        <div className="row-inline" style={{ gap: 6 }}>
          {task.status === "completed" && typeof task.result?.file_artifact === "string" && task.result.file_artifact ? (
            <a className="btn" href={`/api/v1/tasks/${encodeURIComponent(task.task_id)}/result/file`} download>
              <Download size={13} aria-hidden="true" />
              下载生成的文件
            </a>
          ) : null}
          <button type="button" className="btn" onClick={() => onSelect(task.task_id, "artifacts")}>
            <FileCode2 size={13} aria-hidden="true" />
            {task.relay?.approved_patch_id ? "查看 Diff 与发布" : "产物与事件"}
          </button>
        </div>
      </div>
    </article>
  );
}
