import { useEffect, useState, type FormEvent } from "react";
import { Archive, ArchiveRestore, Download, Plug, RotateCcw, ShieldCheck, Star, Trash2, UploadCloud } from "lucide-react";
import { api } from "../api/client";
import type { AcpStatusInfo, AvatarColor, AvatarShape, BotDetail, ModelTier } from "../api/types";
import { BotAvatar } from "./BotAvatar";
import { CommunityPackage } from "./CommunityPackage";

const SHAPES: AvatarShape[] = ["circle", "squircle", "hex", "diamond", "orbit", "prism"];
const COLORS: AvatarColor[] = ["cyan", "emerald", "amber", "violet", "rose", "sky"];

interface BotDetailPanelProps {
  bot: BotDetail | null;
  acp?: AcpStatusInfo | null;
  onOpenAcpWorkspace?: () => void;
  onUpdated: (botId: string) => Promise<void>;
  onDeleted?: (botId: string) => Promise<void>;
  onError: (msg: string) => void;
}

export function BotDetailPanel({ bot, acp, onOpenAcpWorkspace, onUpdated, onDeleted, onError }: BotDetailPanelProps) {
  const [name, setName] = useState("");
  const [duty, setDuty] = useState("");
  const [prompt, setPrompt] = useState("");
  const [modelTier, setModelTier] = useState<string>("");
  const [promoteImmediately, setPromoteImmediately] = useState(true);
  const [evidence, setEvidence] = useState("ui:operator-edit");
  const [busy, setBusy] = useState(false);

  // Import approval state
  const [reviewer, setReviewer] = useState("operator");
  const [importEvidence, setImportEvidence] = useState("ui:reviewed");
  const [exportedRecipe, setExportedRecipe] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);

  useEffect(() => {
    if (!bot) return;
    setName(bot.name);
    setDuty(bot.duty);
    setPrompt(bot.system_prompt);
    setModelTier(bot.model_tier ?? "");
    setExportedRecipe(null);
    setConfirmDelete(false);
  }, [bot?.bot_id, bot?.version, bot?.status]);

  if (!bot) {
    return (
      <div className="empty-state">
        在左侧团队花名册中点击任意 Bot，即可在此查看和编辑详细配置、系统提示词、版本历史、配方和评估记录。
      </div>
    );
  }

  const updateAppearance = async (patch: { shape?: AvatarShape; color?: AvatarColor; primary?: boolean }) => {
    setBusy(true);
    try {
      await api.updateBotProfile(bot.bot_id, patch);
      await onUpdated(bot.bot_id);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSaveVersion = async (e: FormEvent) => {
    e.preventDefault();
    if (!prompt.trim() || !name.trim() || !duty.trim()) {
      onError("名称、职责和 System Prompt 不能为空");
      return;
    }
    setBusy(true);
    try {
      await api.proposeBotVersion(bot.bot_id, {
        expected_version: bot.version,
        name: name.trim(),
        duty: duty.trim(),
        system_prompt: prompt,
        model_tier: (modelTier || null) as ModelTier | null,
        promote_immediately: promoteImmediately,
        evidence: evidence.trim() || "ui:operator-edit",
      });
      await onUpdated(bot.bot_id);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleVersionAction = async (version: number, kind: "promote" | "rollback") => {
    setBusy(true);
    try {
      const payload = { expected_version: bot.version, evidence: `ui:${kind}:v${version}` };
      if (kind === "promote") {
        await api.promoteBotVersion(bot.bot_id, version, payload);
      } else {
        await api.rollbackBotVersion(bot.bot_id, version, payload);
      }
      await onUpdated(bot.bot_id);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleArchiveToggle = async () => {
    setBusy(true);
    try {
      if (bot.status === "active") {
        await api.archiveBot(bot.bot_id);
      } else {
        await api.reviveBot(bot.bot_id);
      }
      await onUpdated(bot.bot_id);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleExport = async () => {
    setBusy(true);
    try {
      const recipe = await api.exportBotRecipe(bot.bot_id);
      setExportedRecipe(JSON.stringify(recipe, null, 2));
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleApproveImport = async () => {
    if (!bot.quarantined_import) return;
    setBusy(true);
    try {
      await api.approveBotImport(bot.bot_id, {
        sha256: bot.quarantined_import.digest,
        reviewer: reviewer.trim() || "operator",
        evidence: importEvidence.trim() || "ui:reviewed",
      });
      await onUpdated(bot.bot_id);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async () => {
    setBusy(true);
    try {
      await api.deleteBot(bot.bot_id);
      setConfirmDelete(false);
      await onDeleted?.(bot.bot_id);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const canDelete =
    typeof bot.can_delete === "boolean"
      ? bot.can_delete
      : !bot.is_builtin && !["coder", "reviewer", "analyst"].includes(bot.bot_id);

  const quarantine = bot.quarantined_import;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <CommunityPackage key={bot.bot_id + "/" + bot.version} bot={bot} />
      <div className="card">
        <div className="row-inline" style={{ justifyContent: "space-between", alignItems: "flex-start" }}>
          <div className="row-inline" style={{ gap: 10 }}>
            <BotAvatar profile={bot.ui_profile} size={40} />
            <div>
              <div style={{ fontWeight: 700, fontSize: "0.96rem" }}>{bot.name}</div>
              <div className="mono" style={{ fontSize: "0.75rem", color: "var(--text-muted)" }}>
                @{bot.bot_id} · v{bot.version} · {bot.lifecycle} · {bot.usage.cooling}
              </div>
            </div>
          </div>
          <div className="row-inline" style={{ gap: 6 }}>
            <button
              type="button"
              className="btn"
              disabled={busy || bot.ui_profile.primary || bot.direct_task_mode !== "readonly"}
              onClick={() => updateAppearance({ primary: true })}
              title="未指定 Bot 的对话先进入此 Bot"
            >
              <Star size={13} aria-hidden="true" />
              {bot.ui_profile.primary ? "主 Bot" : "设为主 Bot"}
            </button>
            <button type="button" className="btn" disabled={busy} onClick={handleArchiveToggle}>
              {bot.status === "active" ? (
                <>
                  <Archive size={13} aria-hidden="true" /> 归档
                </>
              ) : (
                <>
                  <ArchiveRestore size={13} aria-hidden="true" /> 复活
                </>
              )}
            </button>
            {canDelete ? (
              <button
                type="button"
                className="btn btn-danger-subtle"
                disabled={busy}
                onClick={() => setConfirmDelete((v) => !v)}
              >
                <Trash2 size={13} aria-hidden="true" /> 删除
              </button>
            ) : null}
          </div>
        </div>

        {confirmDelete && canDelete ? (
          <div className="banner-error" role="alert" style={{ marginTop: 10 }}>
            <div style={{ flex: 1, fontSize: "0.78rem", lineHeight: 1.4 }}>
              确认彻底删除「<strong>{bot.name}</strong>」(<span className="mono">@{bot.bot_id}</span>
              )？将清理其巡航、探针、健康告警与外观配置，且不可恢复。
            </div>
            <div className="row-inline" style={{ gap: 6 }}>
              <button type="button" className="btn btn-danger" disabled={busy} onClick={() => void handleDelete()}>
                确认彻底删除
              </button>
              <button type="button" className="btn" disabled={busy} onClick={() => setConfirmDelete(false)}>
                取消
              </button>
            </div>
          </div>
        ) : null}

        <div className="row-inline" style={{ marginTop: 10, gap: 6 }}>
          <span className="badge">默认档位: {bot.routing_tier}</span>
          <span className="badge">工具: {bot.effective_tools.join(", ") || "仅只读分析"}</span>
          <span className="badge">权限: {bot.permissions.join(", ") || "无写权限"}</span>
        </div>

        <div style={{ marginTop: 12, paddingTop: 10, borderTop: "1px solid var(--border)" }}>
          <div className="field-label" style={{ marginBottom: 6 }}>
            外观形态与颜色（独立存于 ui_profiles.json，不改底层架构契约）
          </div>
          <div className="row-inline" style={{ gap: 6, marginBottom: 6 }}>
            {SHAPES.map((s) => (
              <button
                key={s}
                type="button"
                className={`btn${bot.ui_profile.shape === s ? " btn-primary" : ""}`}
                style={{ minHeight: 28, padding: "2px 8px", fontSize: "0.72rem" }}
                disabled={busy}
                onClick={() => updateAppearance({ shape: s })}
              >
                {s}
              </button>
            ))}
          </div>
          <div className="row-inline" style={{ gap: 6 }}>
            {COLORS.map((c) => (
              <button
                key={c}
                type="button"
                className={`btn${bot.ui_profile.color === c ? " btn-primary" : ""}`}
                style={{ minHeight: 28, padding: "2px 8px", fontSize: "0.72rem" }}
                disabled={busy}
                onClick={() => updateAppearance({ color: c })}
              >
                {c}
              </button>
            ))}
          </div>
        </div>
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div className="row-inline" style={{ justifyContent: "space-between" }}>
          <div className="row-inline" style={{ fontWeight: 700, fontSize: "0.86rem" }}>
            <Plug size={14} aria-hidden="true" />
            <span>执行引擎 / ACP 绑定</span>
          </div>
          <span className="badge mono">
            {(() => {
              const info = acp?.bot_bindings?.[bot.bot_id];
              if (info) {
                return info.effective_engine === "acp"
                  ? `acp:${info.effective_agent_id || acp?.default_agent || "default"} (${info.source})`
                  : `${info.effective_engine} (${info.source})`;
              }
              if (acp?.global_binding?.enabled) {
                return `acp:${acp.global_binding.effective_agent_id || acp.default_agent || "default"} (global)`;
              }
              return bot.bot_id === "coder" || bot.bot_id === "reviewer" ? "codex (default)" : "direct (default)";
            })()}
          </span>
        </div>
        <div style={{ fontSize: "0.76rem", color: "var(--text-muted)" }}>
          可在「ACP 账号与绑定」一键开启所有 Bot 共用同一个 ACP，或单独为 {bot.name} 覆盖绑定。
        </div>
        {onOpenAcpWorkspace ? (
          <div className="row-inline" style={{ justifyContent: "flex-end" }}>
            <button type="button" className="btn" onClick={onOpenAcpWorkspace}>
              配置 ACP 绑定
            </button>
          </div>
        ) : null}
      </div>

      {quarantine ? (
        <div className="approval-card">
          <div className="row-inline" style={{ fontWeight: 700, fontSize: "0.85rem", marginBottom: 6 }}>
            <ShieldCheck size={15} aria-hidden="true" />
            <span>隔离导入配方（必须先核准才可复活激活）</span>
          </div>
          <div className="mono" style={{ fontSize: "0.73rem", wordBreak: "break-all", marginBottom: 6 }}>
            digest: {quarantine.digest}
          </div>
          <div style={{ fontSize: "0.78rem", marginBottom: 8 }}>
            审核人：{quarantine.reviewer ? `${quarantine.reviewer} (${quarantine.approval_reference})` : "未审核"}
          </div>
          {quarantine.reviewer == null ? (
            <div className="grid-2">
              <input
                className="input"
                aria-label="审核人"
                value={reviewer}
                onChange={(e) => setReviewer(e.target.value)}
                placeholder="审核人"
              />
              <input
                className="input"
                aria-label="审核依据"
                value={importEvidence}
                onChange={(e) => setImportEvidence(e.target.value)}
                placeholder="审核单号/依据"
              />
              <button type="button" className="btn btn-primary" disabled={busy} onClick={handleApproveImport}>
                签核此导入配方
              </button>
            </div>
          ) : null}
        </div>
      ) : null}

      <form className="card" onSubmit={handleSaveVersion} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>编辑配置与创建新版本（基于 v{bot.version}）</div>
        <div className="grid-2">
          <div className="field">
            <label className="field-label" htmlFor="bot-edit-name">
              显示名称
            </label>
            <input id="bot-edit-name" className="input" value={name} onChange={(e) => setName(e.target.value)} required />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="bot-edit-tier">
              模型档位偏好
            </label>
            <select
              id="bot-edit-tier"
              className="select"
              value={modelTier}
              onChange={(e) => setModelTier(e.target.value)}
            >
              <option value="">默认 ({bot.routing_tier})</option>
              <option value="fast">fast</option>
              <option value="workhorse">workhorse</option>
              <option value="reasoning">reasoning</option>
              <option value="vision">vision</option>
            </select>
          </div>
        </div>
        <div className="field">
          <label className="field-label" htmlFor="bot-edit-duty">
            职责描述（供通讯录检索匹配）
          </label>
          <input id="bot-edit-duty" className="input" value={duty} onChange={(e) => setDuty(e.target.value)} required />
        </div>
        <div className="field">
          <label className="field-label" htmlFor="bot-edit-prompt">
            System Prompt
          </label>
          <textarea
            id="bot-edit-prompt"
            className="textarea mono"
            style={{ minHeight: 110 }}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            required
          />
        </div>
        <div className="row-inline" style={{ justifyContent: "space-between" }}>
          <label className="row-inline" style={{ fontSize: "0.8rem" }}>
            <input
              type="checkbox"
              checked={promoteImmediately}
              onChange={(e) => setPromoteImmediately(e.target.checked)}
            />
            提交后直接转正生效
          </label>
          {promoteImmediately ? (
            <input
              className="input mono"
              style={{ width: 170 }}
              aria-label="变更依据"
              value={evidence}
              onChange={(e) => setEvidence(e.target.value)}
              placeholder="ui:operator-edit"
            />
          ) : null}
        </div>
        <button type="submit" className="btn btn-primary" disabled={busy || bot.usage.cooling === "cold" || bot.usage.cooling === "purged"}>
          <UploadCloud size={14} aria-hidden="true" />
          {promoteImmediately ? "保存为新版本并启用" : "仅暂存候选版本 (Draft)"}
        </button>
      </form>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div className="row-inline" style={{ justifyContent: "space-between" }}>
          <span style={{ fontWeight: 700, fontSize: "0.88rem" }}>版本演化历史 ({bot.versions.length})</span>
          <button type="button" className="btn" disabled={busy} onClick={handleExport}>
            <Download size={13} aria-hidden="true" />
            导出脱敏配方
          </button>
        </div>
        {bot.versions
          .slice()
          .reverse()
          .map((ver) => {
            const isCurrent = ver.version === bot.version;
            const canPromote = !isCurrent && ver.based_on === bot.version && ver.evidence == null;
            const canRollback = !isCurrent && ver.evidence != null && ver.version < bot.version;
            return (
              <div
                key={ver.version}
                style={{
                  padding: "8px 10px",
                  borderRadius: "var(--radius-md)",
                  background: "var(--bg-elevated)",
                  border: "1px solid var(--border)",
                }}
              >
                <div className="row-inline" style={{ justifyContent: "space-between" }}>
                  <div className="row-inline" style={{ gap: 6 }}>
                    <strong className="mono">v{ver.version}</strong>
                    <span className="badge">{ver.routing_tier}</span>
                    {isCurrent ? <span className="badge completed">当前生效</span> : null}
                    {ver.evidence == null ? <span className="badge draft">候选稿</span> : null}
                  </div>
                  <div className="row-inline" style={{ gap: 6 }}>
                    {canPromote ? (
                      <button
                        type="button"
                        className="btn btn-primary"
                        style={{ minHeight: 26, padding: "2px 8px", fontSize: "0.72rem" }}
                        disabled={busy}
                        onClick={() => handleVersionAction(ver.version, "promote")}
                      >
                        转正
                      </button>
                    ) : null}
                    {canRollback ? (
                      <button
                        type="button"
                        className="btn"
                        style={{ minHeight: 26, padding: "2px 8px", fontSize: "0.72rem" }}
                        disabled={busy}
                        onClick={() => handleVersionAction(ver.version, "rollback")}
                      >
                        <RotateCcw size={12} aria-hidden="true" />
                        回滚
                      </button>
                    ) : null}
                  </div>
                </div>
                <div style={{ fontSize: "0.76rem", color: "var(--text-muted)", marginTop: 4 }}>
                  {ver.based_on ? `基于 v${ver.based_on} · ` : ""}
                  {ver.evidence || "尚未评测"}
                </div>
              </div>
            );
          })}
        {exportedRecipe ? (
          <pre className="summary-box mono" style={{ fontSize: "0.72rem", maxHeight: 200, overflow: "auto" }}>
            {exportedRecipe}
          </pre>
        ) : null}
      </div>

      {bot.optimization_trials.length > 0 || bot.performance.length > 0 || bot.skills.length > 0 ? (
        <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          <div style={{ fontWeight: 700, fontSize: "0.88rem" }}>评估 / 自优化 / 绑定技能</div>
          {bot.optimization_trials.map((trial) => (
            <div key={trial.id} className="row-inline" style={{ justifyContent: "space-between", fontSize: "0.78rem" }}>
              <span className="mono">
                trial#{trial.id} v{trial.baseline_version} → v{trial.candidate_version}
              </span>
              <span className={`badge ${trial.phase}`}>{trial.phase}</span>
            </div>
          ))}
          {bot.performance.slice(0, 5).map((sample) => (
            <div
              key={`${sample.task_id}-${sample.version}`}
              className="row-inline"
              style={{ justifyContent: "space-between", fontSize: "0.76rem" }}
            >
              <span className="mono">{sample.task_id}</span>
              <span>
                {sample.task_succeeded ? "成功" : "失败"} · hops:{sample.hops} · rework:{sample.reworks}
              </span>
            </div>
          ))}
          {bot.skills.map((skill) => (
            <div key={`${skill.task_id}-${skill.name}`} style={{ fontSize: "0.76rem", color: "var(--text-muted)" }}>
              Skill <strong className="mono">{skill.name}</strong> ({skill.reviewer})
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}
