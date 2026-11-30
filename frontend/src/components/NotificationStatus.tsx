import { useState } from "react";
import { api } from "../api/client";

interface Props {
  taskId: string;
  summary: string;
  linked: boolean;
  onError: (message: string) => void;
}

export function NotificationStatus({ taskId, summary, linked, onError }: Props) {
  const [report, setReport] = useState({ summary, linked });
  const [command, setCommand] = useState("");
  const [busy, setBusy] = useState(false);

  async function update(action: "link" | "refresh" | "revoke") {
    setBusy(true);
    try {
      if (action === "link") {
        setCommand((await api.requestNotificationLink(taskId)).command);
      } else {
        const result = await api.notificationStatus(taskId, action === "revoke");
        setReport({ summary: result.summary, linked: result.notification_access.linked });
        if (result.notification_access.linked || action === "revoke") setCommand("");
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div onClick={(event) => event.stopPropagation()}>
      <div className="summary-box" aria-live="polite">{report.summary}</div>
      <div className="row-inline">
        <button className="btn" disabled={busy} onClick={() => void update("refresh")}>刷新通知状态</button>
        <button className="btn" disabled={busy} onClick={() => void update("link")}>
          {command ? "重新生成确认指令" : "关联接收提醒的私聊"}
        </button>
        {report.linked || command ? (
          <button className="btn" disabled={busy} onClick={() => void update("revoke")}>
            {report.linked ? "解除本网页的通知关联" : "取消关联申请"}
          </button>
        ) : null}
      </div>
      {command ? (
        <div className="summary-box">
          在接收提醒的 QQ 或微信私聊发送以下指令，允许本网页查看该 Bot 的通知设置和回执。指令 10 分钟有效。
          <div><code>{command}</code></div>
          <button className="btn" onClick={async () => {
            try { await navigator.clipboard.writeText(command); } catch { onError("请手动复制上方指令。"); }
          }}>
            复制确认指令
          </button>
        </div>
      ) : null}
    </div>
  );
}
