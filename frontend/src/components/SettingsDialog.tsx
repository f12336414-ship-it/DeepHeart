import { useState } from "react";
import { Trash2 } from "lucide-react";
import { api } from "../api/client";
import type { GcReport, HealthInfo } from "../api/types";
import type { ThemePreference } from "../state/theme";
import { ModalDialog } from "./primitives/ModalDialog";

interface SettingsDialogProps {
  open: boolean;
  onClose: () => void;
  health: HealthInfo | null;
  preference: ThemePreference;
  systemDark: boolean;
  onChangeTheme: (next: ThemePreference) => void;
  onOpenAcpWorkspace?: () => void;
  onGcDone: () => Promise<void>;
  onError: (msg: string) => void;
}

export function SettingsDialog({
  open,
  onClose,
  health,
  preference,
  systemDark,
  onChangeTheme,
  onOpenAcpWorkspace,
  onGcDone,
  onError,
}: SettingsDialogProps) {
  const [gcBusy, setGcBusy] = useState(false);
  const [gcReport, setGcReport] = useState<GcReport | null>(null);

  const runGcNow = async () => {
    setGcBusy(true);
    try {
      const report = await api.runGc(30 * 86400);
      setGcReport(report);
      await onGcDone();
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setGcBusy(false);
    }
  };

  return (
    <ModalDialog
      open={open}
      onClose={onClose}
      title="控制面设置与运行环境诊断"
      footer={
        <button type="button" className="btn btn-primary" onClick={onClose}>
          完成
        </button>
      }
    >
      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>外观主题</div>
        <div className="segmented" role="group" aria-label="外观模式切换">
          <button
            type="button"
            aria-pressed={preference === "system"}
            onClick={() => onChangeTheme("system")}
          >
            跟随系统（当前{systemDark ? "暗色" : "亮色"}）
          </button>
          <button
            type="button"
            aria-pressed={preference === "dark"}
            onClick={() => onChangeTheme("dark")}
          >
            暗色
          </button>
          <button
            type="button"
            aria-pressed={preference === "light"}
            onClick={() => onChangeTheme("light")}
          >
            亮色
          </button>
        </div>
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>控制面状态与沙箱预检</div>
        {health ? (
          <>
            <div className="mono" style={{ fontSize: "0.75rem", wordBreak: "break-all" }}>
              state_dir: {health.state_dir}
            </div>
            <div className="mono" style={{ fontSize: "0.75rem" }}>
              platform: {health.platform} · preflight: {health.preflight.ok ? "ok (cgroup v2)" : "unavailable"}
            </div>
            {health.preflight.detail ? (
              <div style={{ fontSize: "0.76rem", color: "var(--warn-fg)" }}>{health.preflight.detail}</div>
            ) : null}
            {Object.entries(health.queue_summary.workers ?? {}).map(([pool, worker]) => (
              <div key={pool} className="mono" style={{ fontSize: "0.76rem" }}>
                {pool} · 在线 {worker.online} · 排队 {worker.queued}
                {worker.expired_leases > 0 && ` · 待接管 ${worker.expired_leases}`}
                {worker.oldest_wait_seconds !== null && ` · 最长等待 ${worker.oldest_wait_seconds} 秒`}
                {` · 最近心跳 ${worker.last_seen ? new Date(worker.last_seen * 1000).toLocaleTimeString() : "尚未收到"}`}
              </div>
            ))}
          </>
        ) : (
          <div style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>尚未读取到健康状态。</div>
        )}
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>
          模型路由器目录 ({health?.models.length ?? 0})
        </div>
        {!health?.models_configured ? (
          <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
            未设置 DEEPHEART_MODEL_ROUTER_CONFIG；任务派发可使用环境变量默认模型或等待配置。
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            {health.models.map((spec) => (
              <div
                key={spec.id}
                className="row-inline"
                style={{ justifyContent: "space-between", fontSize: "0.76rem" }}
              >
                <span className="mono">
                  {spec.id} → {spec.name}
                </span>
                <span className="badge">
                  {spec.protocol}/{spec.tier}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div className="row-inline" style={{ justifyContent: "space-between" }}>
          <div>
            <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>
              ACP 外部账号与绑定 ({health?.acp?.agents.length ?? 0})
            </div>
            <div className="mono" style={{ fontSize: "0.75rem", color: "var(--text-muted)" }}>
              {health?.acp?.global_binding?.enabled
                ? `全局统一: acp:${health.acp.global_binding.effective_agent_id || health.acp.default_agent || "default"}`
                : "全局统一: 未启用（按 Bot 各自配置）"}
              {" · "}
              coder: {health?.acp?.coder_tool ?? "codex"}
              {health?.acp?.coder_tool === "acp" ? `:${health.acp.coder_acp_agent || health.acp.default_agent || "default"}` : ""}
              {" · "}
              reviewer: {health?.acp?.reviewer_tool ?? "codex"}
              {health?.acp?.reviewer_tool === "acp"
                ? `:${health.acp.reviewer_acp_agent || health.acp.default_agent || "default"}`
                : ""}
            </div>
          </div>
          {onOpenAcpWorkspace ? (
            <button
              type="button"
              className="btn"
              onClick={() => {
                onClose();
                onOpenAcpWorkspace();
              }}
            >
              打开 ACP 账号与绑定
            </button>
          ) : null}
        </div>
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div className="row-inline" style={{ justifyContent: "space-between" }}>
          <div>
            <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>自动保洁 GC</div>
            <div style={{ fontSize: "0.75rem", color: "var(--text-muted)" }}>
              清理过期工作区拷贝、内层检查点、过期候选记忆与 Bot 闲置降温
            </div>
          </div>
          <button type="button" className="btn" disabled={gcBusy} onClick={runGcNow}>
            <Trash2 size={14} aria-hidden="true" />
            {gcBusy ? "清理中..." : "立即执行 GC"}
          </button>
        </div>
        {gcReport ? (
          <pre className="summary-box mono" style={{ fontSize: "0.74rem", margin: 0 }}>
            {JSON.stringify(gcReport, null, 2)}
          </pre>
        ) : null}
      </div>
    </ModalDialog>
  );
}
