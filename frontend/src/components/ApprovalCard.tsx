import { useState } from "react";
import { ShieldAlert } from "lucide-react";
import { api } from "../api/client";
import type { TaskSummary } from "../api/types";

interface ApprovalCardProps {
  task: TaskSummary;
  onUpdated: () => Promise<void>;
  onError: (message: string) => void;
}

export function ApprovalCard({ task, onUpdated, onError }: ApprovalCardProps) {
  const [busy, setBusy] = useState(false);
  const [fieldsJson, setFieldsJson] = useState("{}");
  const [answer, setAnswer] = useState("");

  if (task.status !== "paused") {
    return null;
  }

  const detail = task.pause_detail || {};
  const kind = typeof detail.kind === "string" ? detail.kind : "";
  const pending = task.pending_approval;

  if (kind === "clarification") {
    return (
      <form className="approval-card" onSubmit={async (event) => {
        event.preventDefault();
        if (!answer.trim() || busy) return;
        setBusy(true);
        try {
          await api.resumeTask(task.task_id, task.pause_version, answer.trim());
          setAnswer("");
          await onUpdated();
        } catch (err) {
          onError(err instanceof Error ? err.message : String(err));
        } finally {
          setBusy(false);
        }
      }}>
        <label className="field-label" htmlFor={`answer-${task.task_id}`}>{String(detail.summary)}</label>
        <input id={`answer-${task.task_id}`} className="input" maxLength={2000}
          value={answer} onChange={(event) => setAnswer(event.target.value)} />
        <button className="btn btn-primary" type="submit" disabled={busy || !answer.trim()}>补充并继续</button>
      </form>
    );
  }

  if (kind === "connection_authorization" || kind === "connection_identification") {
    return (
      <div className="approval-card">
        <p>{String(detail.summary)}</p>
        <a className="btn btn-primary" href={`?authorize=${encodeURIComponent(task.task_id)}`}
          target="_blank" rel="noopener noreferrer">打开账号授权</a>
      </div>
    );
  }

  const handleApprove = async () => {
    if (!pending) return;
    setBusy(true);
    try {
      await api.approveTask(task.task_id, {
        pause_version: pending.pause_version,
        action_sha256: pending.action_sha256,
      });
      await onUpdated();
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleBrowserContinue = async (skipInteraction: boolean) => {
    const browserState = typeof detail.browser === "object" && detail.browser ? (detail.browser as Record<string, unknown>) : {};
    const browserVersion = typeof browserState.version === "number" ? browserState.version : 1;
    let parsedFields: Record<string, string> | undefined;
    if (!skipInteraction) {
      try {
        const parsed = JSON.parse(fieldsJson);
        if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
          throw new Error("表单字段需要是 JSON 对象");
        }
        parsedFields = Object.fromEntries(Object.entries(parsed).map(([k, v]) => [k, String(v)]));
      } catch (err) {
        onError(err instanceof Error ? err.message : "表单字段 JSON 格式无效");
        return;
      }
    }
    setBusy(true);
    try {
      await api.continueBrowser(task.task_id, {
        pause_version: task.pause_version,
        browser_version: browserVersion,
        fields: parsedFields,
        skip_interaction: skipInteraction,
      });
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
    <div className="approval-card" role="region" aria-label="人工确认或接管操作">
      <div className="row-inline" style={{ justifyContent: "space-between", marginBottom: 6 }}>
        <span className="row-inline" style={{ fontWeight: 700, fontSize: "0.84rem" }}>
          <ShieldAlert size={16} aria-hidden="true" />
          <span>
            {kind === "approval_required"
              ? "高危动作待批准"
              : kind.startsWith("browser")
                ? `浏览器接管暂停 (${kind})`
                : `任务暂停 (v${task.pause_version})`}
          </span>
        </span>
        <span className="badge mono">pause_v{task.pause_version}</span>
      </div>

      {pending ? (
        <>
          <div className="mono" style={{ fontSize: "0.75rem", marginBottom: 6, wordBreak: "break-all" }}>
            sha256: {pending.action_sha256}
          </div>
          <pre
            className="summary-box mono"
            style={{ margin: "0 0 8px", fontSize: "0.75rem", maxHeight: 160, overflow: "auto" }}
          >
            {JSON.stringify(pending.action, null, 2)}
          </pre>
          <div className="row-inline">
            <button type="button" className="btn btn-primary" disabled={busy} onClick={handleApprove}>
              批准执行此动作
            </button>
          </div>
        </>
      ) : kind === "browser_handoff" || kind === "browser_authentication" ? (
        <>
          <div style={{ fontSize: "0.82rem", marginBottom: 8 }}>
            {typeof detail.summary === "string" ? detail.summary : "请在浏览器完成认证或表单交互后继续。"}
          </div>
          {kind === "browser_handoff" ? (
            <div style={{ marginBottom: 8 }}>
              <label className="field-label" htmlFor={`fields-${task.task_id}`}>
                提交表单字段（JSON，可选）
              </label>
              <textarea
                id={`fields-${task.task_id}`}
                className="textarea mono"
                value={fieldsJson}
                onChange={(e) => setFieldsJson(e.target.value)}
                style={{ minHeight: 54 }}
              />
            </div>
          ) : null}
          <div className="row-inline">
            {kind === "browser_handoff" ? (
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy}
                onClick={() => handleBrowserContinue(false)}
              >
                提交字段继续
              </button>
            ) : null}
            <button type="button" className="btn" disabled={busy} onClick={() => handleBrowserContinue(true)}>
              跳过交互 / 已手动完成
            </button>
          </div>
        </>
      ) : (
        <>
          <div style={{ fontSize: "0.82rem", marginBottom: 8 }}>
            {typeof detail.summary === "string"
              ? detail.summary
              : JSON.stringify(detail, null, 2)}
          </div>
          <button type="button" className="btn btn-primary" disabled={busy} onClick={handleResume}>
            重新入队恢复 (Resume)
          </button>
        </>
      )}
    </div>
  );
}
