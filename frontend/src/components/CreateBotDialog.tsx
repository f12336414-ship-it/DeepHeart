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
  const [submitting, setSubmitting] = useState(false);

  const toggleTool = (toolName: string) => {
    setTools((prev) => (prev.includes(toolName) ? prev.filter((item) => item !== toolName) : [...prev, toolName]));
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
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmedId = botId.trim();
    if (!trimmedId || !name.trim() || !duty.trim() || !systemPrompt.trim()) {
      return;
    }
    const permissions = Array.from(new Set(tools.map((t) => TOOL_PERM_MAP[t]).filter(Boolean)));
    setSubmitting(true);
    try {
      await api.createBot({
        bot_id: trimmedId,
        name: name.trim(),
        duty: duty.trim(),
        system_prompt: systemPrompt.trim(),
        tools,
        permissions,
        model_tier: (modelTier || null) as ModelTier | null,
        shape,
        color,
        primary: primary && tools.length === 0,
      });
      reset();
      onClose();
      await onCreated(trimmedId);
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
      title="新建数字队友 Bot"
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button type="submit" form={formId} className="btn btn-primary" disabled={submitting}>
            {submitting ? "创建中..." : "创建并入册"}
          </button>
        </>
      }
    >
      <form id={formId} onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <div
          className="card"
          style={{ display: "flex", alignItems: "center", gap: 14, background: "var(--bg-elevated)" }}
        >
          <BotAvatar profile={{ shape, color, primary }} size={48} label="Bot 头像预览" />
          <div style={{ flex: 1 }}>
            <div className="row-inline" style={{ gap: 6, marginBottom: 6 }}>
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
            <div className="row-inline" style={{ gap: 6 }}>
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
            label="Bot ID *"
            hint="仅允许字母、数字、下划线或连字符（最长 64 字符）"
            errorText="请输入合法的 Bot ID（如 security-auditor）"
          >
            {(props) => (
              <input
                {...props}
                className="input mono"
                required
                pattern={"[a-zA-Z0-9_][a-zA-Z0-9_\\-]{0,63}"}
                placeholder="security-auditor"
                value={botId}
                onChange={(e) => setBotId(e.target.value)}
                autoFocus
              />
            )}
          </FormField>
          <FormField label="显示名称 *" errorText="请填写 Bot 的显示名称">
            {(props) => (
              <input
                {...props}
                className="input"
                required
                placeholder="安全审计专家"
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            )}
          </FormField>
        </div>

        <FormField
          label="职责描述 *"
          hint="接力时通过通讯录关键词检索此字段来匹配下一棒"
          errorText="请填写职责描述"
        >
          {(props) => (
            <input
              {...props}
              className="input"
              required
              placeholder="负责依赖安全检查、权限边界复审与风险提示"
              value={duty}
              onChange={(e) => setDuty(e.target.value)}
            />
          )}
        </FormField>

        <div className="grid-2">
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
        </div>

        <FormField label="System Prompt *" errorText="请填写该 Bot 的核心行为准则">
          {(props) => (
            <textarea
              {...props}
              className="textarea mono"
              style={{ minHeight: 110 }}
              required
              placeholder="详细描述该 Bot 的工作原则与交付要求..."
              value={systemPrompt}
              onChange={(e) => setSystemPrompt(e.target.value)}
            />
          )}
        </FormField>

        <label className="row-inline" style={{ fontSize: "0.82rem" }}>
          <input type="checkbox" checked={primary && tools.length === 0} disabled={tools.length > 0} onChange={(e) => setPrimary(e.target.checked)} />
            设为默认对话入口
        </label>
      </form>
    </ModalDialog>
  );
}
