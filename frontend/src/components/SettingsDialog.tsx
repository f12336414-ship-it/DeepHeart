import { useState } from "react";
import { Trash2 } from "lucide-react";
import { api } from "../api/client";
import type { GcReport, HealthInfo } from "../api/types";
import { useI18n } from "../state/i18n";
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
  const { locale, setLocale, t, locales } = useI18n();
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
      title={t("settings.title")}
      footer={
        <button type="button" className="btn btn-primary" onClick={onClose}>
          {t("common.done")}
        </button>
      }
    >
      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>{t("settings.language")}</div>
        <div className="segmented" role="group" aria-label={t("settings.languageGroupAria")} style={{ flexWrap: "wrap" }}>
          {locales.map((item) => (
            <button
              key={item.code}
              type="button"
              aria-pressed={locale === item.code}
              onClick={() => setLocale(item.code)}
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>{t("settings.theme")}</div>
        <div className="segmented" role="group" aria-label={t("settings.themeAria")}>
          <button
            type="button"
            aria-pressed={preference === "system"}
            onClick={() => onChangeTheme("system")}
          >
            {t("settings.themeSystem", { mode: systemDark ? t("settings.themeDark") : t("settings.themeLight") })}
          </button>
          <button
            type="button"
            aria-pressed={preference === "dark"}
            onClick={() => onChangeTheme("dark")}
          >
            {t("settings.themeDark")}
          </button>
          <button
            type="button"
            aria-pressed={preference === "light"}
            onClick={() => onChangeTheme("light")}
          >
            {t("settings.themeLight")}
          </button>
        </div>
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>{t("settings.envStatus")}</div>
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
                {pool} · online {worker.online} · queued {worker.queued}
                {worker.expired_leases > 0 && ` · expired ${worker.expired_leases}`}
                {worker.oldest_wait_seconds !== null && ` · wait ${worker.oldest_wait_seconds}s`}
                {` · ${worker.last_seen ? new Date(worker.last_seen * 1000).toLocaleTimeString() : "—"}`}
              </div>
            ))}
          </>
        ) : (
          <div style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>{t("settings.envNotLoaded")}</div>
        )}
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>
          {t("settings.modelsDir", { count: health?.models.length ?? 0 })}
        </div>
        {!health?.models_configured ? (
          <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
            {t("settings.modelsUnconfigured")}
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
              {t("settings.acpTitle", { count: health?.acp?.agents.length ?? 0 })}
            </div>
            <div className="mono" style={{ fontSize: "0.75rem", color: "var(--text-muted)" }}>
              {health?.acp?.global_binding?.enabled
                ? t("settings.acpGlobalEnabled", {
                    agent: health.acp.global_binding.effective_agent_id || health.acp.default_agent || "default",
                  })
                : t("settings.acpGlobalDisabled")}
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
              {t("settings.openAcp")}
            </button>
          ) : null}
        </div>
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div className="row-inline" style={{ justifyContent: "space-between" }}>
          <div>
            <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>{t("settings.gcTitle")}</div>
            <div style={{ fontSize: "0.75rem", color: "var(--text-muted)" }}>
              {t("settings.gcDesc")}
            </div>
          </div>
          <button type="button" className="btn" disabled={gcBusy} onClick={runGcNow}>
            <Trash2 size={14} aria-hidden="true" />
            {gcBusy ? t("settings.gcBusy") : t("settings.gcRun")}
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
