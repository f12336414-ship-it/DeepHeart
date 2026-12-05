import { useId, useState, type FormEvent } from "react";
import { api } from "../api/client";
import type { AvatarColor, AvatarShape, ModelTier } from "../api/types";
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

interface BotTemplate {
  key: string;
  label: string;
  name: string;
  duty: string;
  shape: AvatarShape;
  color: AvatarColor;
  tools: string[];
}

const BOT_TEMPLATES: BotTemplate[] = [
  {
    key: "social",
    label: "社媒运营",
    name: "社媒运营助手",
    duty: "持续关注行业热点，撰写并发布高质量内容，复盘互动数据并优化运营方向",
    shape: "orbit",
    color: "amber",
    tools: [],
  },
  {
    key: "mail",
    label: "邮箱秘书",
    name: "邮箱秘书",
    duty: "监听重要新邮件与通知，过滤广告杂音，第一时间整理重点摘要汇报给老板",
    shape: "circle",
    color: "sky",
    tools: [],
  },
  {
    key: "intel",
    label: "资讯情报",
    name: "AI 情报员",
    duty: "每天搜集 GitHub 热门项目与前沿技术动态，去重筛选后输出简明情报简报",
    shape: "hex",
    color: "emerald",
    tools: [],
  },
  {
    key: "coder",
    label: "代码助手",
    name: "研发专员",
    duty: "协助定位代码问题、编写改动与运行测试，交付前给出清晰的变更摘要",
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

  const applyTemplate = (tpl: BotTemplate) => {
    setActiveTemplate(tpl.key);
    setName(tpl.name);
    setDuty(tpl.duty);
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
    const permissions = Array.from(new Set(tools.map((t) => TOOL_PERM_MAP[t]).filter(Boolean)));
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
      title="新建 Bot"
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button type="submit" form={formId} className="btn btn-primary" disabled={!canSubmit}>
            {submitting ? "创建中..." : "立即创建"}
          </button>
        </>
      }
    >
      <form id={formId} onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <div className="field">
          <span className="field-label">快速模板（可选，点一下自动填好）</span>
          <div className="row-inline" style={{ gap: 6, flexWrap: "wrap", paddingTop: 4 }}>
            {BOT_TEMPLATES.map((tpl) => (
              <button
                key={tpl.key}
                type="button"
                className={`btn${activeTemplate === tpl.key ? " btn-primary" : ""}`}
                style={{ minHeight: 28, padding: "4px 10px", fontSize: "0.78rem" }}
                onClick={() => applyTemplate(tpl)}
              >
                {tpl.label}
              </button>
            ))}
          </div>
        </div>

        <FormField label="名称 *" errorText="请填写 Bot 名称">
          {(props) => (
            <input
              {...props}
              className="input"
              required
              placeholder="例如：AI 热点助手 / 邮箱秘书"
              value={name}
              onChange={(e) => {
                setName(e.target.value);
                if (activeTemplate) setActiveTemplate(null);
              }}
              autoFocus
            />
          )}
        </FormField>

        <FormField label="让它做什么 *" errorText="请用一句话描述职责">
          {(props) => (
            <textarea
              {...props}
              className="textarea"
              rows={2}
              style={{ minHeight: 68 }}
              required
              placeholder="一句话描述职责，例如：每天搜集 AI 热点并总结重点发给我"
              value={duty}
              onChange={(e) => {
                setDuty(e.target.value);
                if (activeTemplate) setActiveTemplate(null);
              }}
            />
          )}
        </FormField>

        <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
          Bot ID、系统提示词与头像将自动生成，创建后随时可改。
        </div>

        <div>
          <button
            type="button"
            className="btn"
            aria-expanded={advancedOpen}
            style={{ width: "100%", justifyContent: "space-between", fontSize: "0.8rem" }}
            onClick={() => setAdvancedOpen((prev) => !prev)}
          >
            <span>高级设置（ID / 提示词 / 模型 / 外观 / 权限）</span>
            <span>{advancedOpen ? "收起" : "展开"}</span>
          </button>
        </div>

        {advancedOpen ? (
          <div
            className="card"
            style={{ display: "flex", flexDirection: "column", gap: 12, background: "var(--bg-elevated)" }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
              <BotAvatar profile={{ shape, color, primary }} size={44} label="Bot 头像预览" />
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
                label="Bot ID"
                hint="留空自动生成；若填写则仅允许字母、数字、下划线或连字符"
                errorText="仅允许字母、数字、下划线或连字符（最长 64 字符）"
              >
                {(props) => (
                  <input
                    {...props}
                    className="input mono"
                    pattern={"[a-zA-Z0-9_][a-zA-Z0-9_\\-]{0,63}"}
                    placeholder="留空自动生成"
                    value={botId}
                    onChange={(e) => setBotId(e.target.value)}
                  />
                )}
              </FormField>

              <div className="field">
                <label className="field-label" htmlFor="create-bot-tier">
                  模型档位偏好
                </label>
                <select
                  id="create-bot-tier"
                  className="select"
                  value={modelTier}
                  onChange={(e) => setModelTier(e.target.value)}
                >
                  <option value="">默认自动 (workhorse)</option>
                  <option value="fast">fast</option>
                  <option value="workhorse">workhorse</option>
                  <option value="reasoning">reasoning</option>
                  <option value="vision">vision</option>
                </select>
              </div>
            </div>

            <div className="field">
              <span className="field-label">授权装备与权限（留空则为只读专才）</span>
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

            <FormField label="System Prompt" errorText="如需自定义，请填写有效提示词">
              {(props) => (
                <textarea
                  {...props}
                  className="textarea mono"
                  style={{ minHeight: 96 }}
                  placeholder="留空将根据名称和职责自动生成"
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
              设为默认对话入口
            </label>
          </div>
        ) : null}
      </form>
    </ModalDialog>
  );
}
