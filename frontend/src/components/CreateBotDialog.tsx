import { useId, useState, type FormEvent } from "react";
import { api } from "../api/client";
import type { AvatarColor, AvatarShape, ModelTier } from "../api/types";
import { useI18n, type MessageKey } from "../state/i18n";
import { BotAvatar } from "./BotAvatar";
import { FormField } from "./primitives/FormField";
import { ModalDialog } from "./primitives/ModalDialog";

const SHAPES: AvatarShape[] = ["circle", "squircle", "hex", "diamond", "orbit", "prism"];
const COLORS: AvatarColor[] = ["cyan", "emerald", "amber", "violet", "rose", "sky"];

const TOOL_PERM_MAP: Record<string, string> = {
  code: "write_code",
  test: "run_tests",
  review: "review_code",
};

interface BotTemplateSpec {
  key: string;
  labelKey: MessageKey;
  nameKey: MessageKey;
  dutyKey: MessageKey;
  shape: AvatarShape;
  color: AvatarColor;
  tools: string[];
}

const BOT_TEMPLATE_SPECS: BotTemplateSpec[] = [
  {
    key: "social",
    labelKey: "createBot.tpl.social.label",
    nameKey: "createBot.tpl.social.name",
    dutyKey: "createBot.tpl.social.duty",
    shape: "orbit",
    color: "amber",
    tools: [],
  },
  {
    key: "mail",
    labelKey: "createBot.tpl.mail.label",
    nameKey: "createBot.tpl.mail.name",
    dutyKey: "createBot.tpl.mail.duty",
    shape: "circle",
    color: "sky",
    tools: [],
  },
  {
    key: "intel",
    labelKey: "createBot.tpl.intel.label",
    nameKey: "createBot.tpl.intel.name",
    dutyKey: "createBot.tpl.intel.duty",
    shape: "hex",
    color: "emerald",
    tools: [],
  },
  {
    key: "coder",
    labelKey: "createBot.tpl.coder.label",
    nameKey: "createBot.tpl.coder.name",
    dutyKey: "createBot.tpl.coder.duty",
    shape: "prism",
    color: "violet",
    tools: ["code", "test", "review"],
  },
];

interface CreateBotDialogProps {
  open: boolean;
  onClose: () => void;
  onCreated: (botId: string) => Promise<void>;
  onError: (msg: string) => void;
}

export function CreateBotDialog({ open, onClose, onCreated, onError }: CreateBotDialogProps) {
  const { t } = useI18n();
  const formId = useId();
  const [botId, setBotId] = useState("");
  const [name, setName] = useState("");
  const [duty, setDuty] = useState("");
  const [systemPrompt, setSystemPrompt] = useState("");
  const [modelTier, setModelTier] = useState<string>("");
  const [tools, setTools] = useState<string[]>([]);
  const [shape, setShape] = useState<AvatarShape>("squircle");
  const [color, setColor] = useState<AvatarColor>("cyan");
  const [primary, setPrimary] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [activeTemplate, setActiveTemplate] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const toggleTool = (toolName: string) => {
    setTools((prev) => (prev.includes(toolName) ? prev.filter((item) => item !== toolName) : [...prev, toolName]));
  };

  const applyTemplate = (tpl: BotTemplateSpec) => {
    setActiveTemplate(tpl.key);
    setName(t(tpl.nameKey));
    setDuty(t(tpl.dutyKey));
    setShape(tpl.shape);
    setColor(tpl.color);
    setTools([...tpl.tools]);
    if (tpl.tools.length > 0) {
      setPrimary(false);
    }
  };

  const reset = () => {
    setBotId("");
    setName("");
    setDuty("");
    setSystemPrompt("");
    setModelTier("");
    setTools([]);
    setShape("squircle");
    setColor("cyan");
    setPrimary(false);
    setAdvancedOpen(false);
    setActiveTemplate(null);
  };

  const trimmedName = name.trim();
  const trimmedDuty = duty.trim();
  const canSubmit = Boolean(trimmedName && trimmedDuty) && !submitting;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!trimmedName || !trimmedDuty) {
      return;
    }
    const trimmedId = botId.trim();
    const trimmedPrompt = systemPrompt.trim();
    const permissions = Array.from(new Set(tools.map((tool) => TOOL_PERM_MAP[tool]).filter(Boolean)));
    setSubmitting(true);
    try {
      const created = await api.createBot({
        ...(trimmedId ? { bot_id: trimmedId } : {}),
        name: trimmedName,
        duty: trimmedDuty,
        ...(trimmedPrompt ? { system_prompt: trimmedPrompt } : {}),
        tools,
        permissions,
        model_tier: (modelTier || null) as ModelTier | null,
        shape,
        color,
        primary: primary && tools.length === 0,
      });
      reset();
      onClose();
      await onCreated(created.bot_id);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <ModalDialog
      open={open}
      onClose={onClose}
      title={t("createBot.title")}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button type="submit" form={formId} className="btn btn-primary" disabled={!canSubmit}>
            {submitting ? t("createBot.submitting") : t("createBot.submit")}
          </button>
        </>
      }
    >
      <form id={formId} onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <div className="field">
          <span className="field-label">{t("createBot.templatesLabel")}</span>
          <div className="row-inline" style={{ gap: 6, flexWrap: "wrap", paddingTop: 4 }}>
            {BOT_TEMPLATE_SPECS.map((tpl) => (
              <button
                key={tpl.key}
                type="button"
                className={`btn${activeTemplate === tpl.key ? " btn-primary" : ""}`}
                style={{ minHeight: 28, padding: "4px 10px", fontSize: "0.78rem" }}
                onClick={() => applyTemplate(tpl)}
              >
                {t(tpl.labelKey)}
              </button>
            ))}
          </div>
        </div>

        <FormField label={t("createBot.nameLabel")} errorText={t("createBot.nameError")}>
          {(props) => (
            <input
              {...props}
              className="input"
              required
              placeholder={t("createBot.namePlaceholder")}
              value={name}
              onChange={(e) => {
                setName(e.target.value);
                if (activeTemplate) setActiveTemplate(null);
              }}
              autoFocus
            />
          )}
        </FormField>

        <FormField label={t("createBot.dutyLabel")} errorText={t("createBot.dutyError")}>
          {(props) => (
            <textarea
              {...props}
              className="textarea"
              rows={2}
              style={{ minHeight: 68 }}
              required
              placeholder={t("createBot.dutyPlaceholder")}
              value={duty}
              onChange={(e) => {
                setDuty(e.target.value);
                if (activeTemplate) setActiveTemplate(null);
              }}
            />
          )}
        </FormField>

        <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
          {t("createBot.autoHint")}
        </div>

        <div>
          <button
            type="button"
            className="btn"
            aria-expanded={advancedOpen}
            style={{ width: "100%", justifyContent: "space-between", fontSize: "0.8rem" }}
            onClick={() => setAdvancedOpen((prev) => !prev)}
          >
            <span>{t("createBot.advancedToggle")}</span>
            <span>{advancedOpen ? t("common.collapse") : t("common.expand")}</span>
          </button>
        </div>

        {advancedOpen ? (
          <div
            className="card"
            style={{ display: "flex", flexDirection: "column", gap: 12, background: "var(--bg-elevated)" }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
              <BotAvatar profile={{ shape, color, primary }} size={44} label="Avatar" />
              <div style={{ flex: 1 }}>
                <div className="row-inline" style={{ gap: 6, marginBottom: 6, flexWrap: "wrap" }}>
                  {SHAPES.map((item) => (
                    <button
                      key={item}
                      type="button"
                      className={`btn${shape === item ? " btn-primary" : ""}`}
                      style={{ minHeight: 26, padding: "2px 8px", fontSize: "0.72rem" }}
                      onClick={() => setShape(item)}
                    >
                      {item}
                    </button>
                  ))}
                </div>
                <div className="row-inline" style={{ gap: 6, flexWrap: "wrap" }}>
                  {COLORS.map((item) => (
                    <button
                      key={item}
                      type="button"
                      className={`btn${color === item ? " btn-primary" : ""}`}
                      style={{ minHeight: 26, padding: "2px 8px", fontSize: "0.72rem" }}
                      onClick={() => setColor(item)}
                    >
                      {item}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            <div className="grid-2">
              <FormField
                label={t("createBot.botIdLabel")}
                hint={t("createBot.botIdHint")}
                errorText={t("createBot.botIdError")}
              >
                {(props) => (
                  <input
                    {...props}
                    className="input mono"
                    pattern={"[a-zA-Z0-9_][a-zA-Z0-9_\\-]{0,63}"}
                    placeholder={t("createBot.botIdPlaceholder")}
                    value={botId}
                    onChange={(e) => setBotId(e.target.value)}
                  />
                )}
              </FormField>

              <div className="field">
                <label className="field-label" htmlFor="create-bot-tier">
                  {t("createBot.tierLabel")}
                </label>
                <select
                  id="create-bot-tier"
                  className="select"
                  value={modelTier}
                  onChange={(e) => setModelTier(e.target.value)}
                >
                  <option value="">{t("createBot.tierAuto")}</option>
                  <option value="fast">fast</option>
                  <option value="workhorse">workhorse</option>
                  <option value="reasoning">reasoning</option>
                  <option value="vision">vision</option>
                </select>
              </div>
            </div>

            <div className="field">
              <span className="field-label">{t("createBot.toolsLabel")}</span>
              <div className="row-inline" style={{ paddingTop: 4 }}>
                {(["code", "test", "review"] as const).map((toolName) => (
                  <label key={toolName} className="row-inline" style={{ fontSize: "0.8rem" }}>
                    <input
                      type="checkbox"
                      checked={tools.includes(toolName)}
                      onChange={() => toggleTool(toolName)}
                    />
                    {toolName}
                  </label>
                ))}
              </div>
            </div>

            <FormField label={t("createBot.promptLabel")} errorText={t("createBot.promptError")}>
              {(props) => (
                <textarea
                  {...props}
                  className="textarea mono"
                  style={{ minHeight: 96 }}
                  placeholder={t("createBot.promptPlaceholder")}
                  value={systemPrompt}
                  onChange={(e) => setSystemPrompt(e.target.value)}
                />
              )}
            </FormField>

            <label className="row-inline" style={{ fontSize: "0.82rem" }}>
              <input
                type="checkbox"
                checked={primary && tools.length === 0}
                disabled={tools.length > 0}
                onChange={(e) => setPrimary(e.target.checked)}
              />
              {t("createBot.primaryLabel")}
            </label>
          </div>
        ) : null}
      </form>
    </ModalDialog>
  );
}
