import { useId, useState, type FormEvent } from "react";
import { api } from "../api/client";
import { FormField } from "./primitives/FormField";
import { ModalDialog } from "./primitives/ModalDialog";

interface ImportRecipeDialogProps {
  open: boolean;
  onClose: () => void;
  onImported: (botId: string) => Promise<void>;
  onError: (msg: string) => void;
}

export function ImportRecipeDialog({ open, onClose, onImported, onError }: ImportRecipeDialogProps) {
  const formId = useId();
  const [botId, setBotId] = useState("");
  const [recipeJson, setRecipeJson] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!recipeJson.trim()) return;
    let parsed: Record<string, unknown>;
    try {
      const value = JSON.parse(recipeJson);
      if (typeof value !== "object" || value === null || Array.isArray(value)) {
        throw new Error("配方必须是 JSON 对象");
      }
      parsed = value as Record<string, unknown>;
    } catch (err) {
      onError(err instanceof Error ? err.message : "配方 JSON 格式无效");
      return;
    }
    setSubmitting(true);
    try {
      if (parsed.format === "deepheart.community.bot/1") {
        const {url} = await api.verifyCommunityFile(parsed);
        window.location.assign(url);
        return;
      }
      if (parsed.format === "deepheart.bot/1") {
        throw new Error("这是待发布包。请先去「Bot 社区」确认发布，再从分享页下载带归属的 Bot 包。");
      }
      const created = await api.importBotRecipe({
        recipe: parsed,
        bot_id: botId.trim() || null,
      });
      setBotId("");
      setRecipeJson("");
      onClose();
      await onImported(created.bot_id);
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
      title="导入 Bot 配方（默认进入隔离区，需人工签核后才可启用）"
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button type="submit" form={formId} className="btn btn-primary" disabled={submitting || !recipeJson.trim()}>
            {submitting ? "导入中..." : "隔离导入"}
          </button>
        </>
      }
    >
      <form id={formId} onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <label className="field">选择 Bot 包文件
          <input type="file" accept=".json,application/json" onChange={async e => {
            const file = e.currentTarget.files?.[0];
            if (!file) return;
            if (file.size > 2 * 1024 * 1024) { onError("Bot 包超过 2 MiB。"); return; }
            try { setRecipeJson(await file.text()); } catch { onError("读取 Bot 包失败。"); }
          }} />
        </label>
        <FormField
          label="指定覆盖 Bot ID（可选）"
          hint="留空则使用配方 blueprint.bot_id；导入后默认处于 archived 状态"
          errorText="Bot ID 格式无效"
        >
          {(props) => (
            <input
              {...props}
              className="input mono"
              pattern={"[a-zA-Z0-9_][a-zA-Z0-9_\\-]{0,63}"}
              placeholder="imported-bot"
              value={botId}
              onChange={(e) => setBotId(e.target.value)}
            />
          )}
        </FormField>

        <FormField label="Schema v2 配方 JSON *" errorText="请粘贴有效的 Bot 配方 JSON">
          {(props) => (
            <textarea
              {...props}
              className="textarea mono"
              style={{ minHeight: 190 }}
              required
              placeholder='{"schema":2,"blueprint":{...},"manifest":{"tools":[],"permissions":[]},"skills":[],"env.spec":[]}'
              value={recipeJson}
              onChange={(e) => setRecipeJson(e.target.value)}
              autoFocus
            />
          )}
        </FormField>
      </form>
    </ModalDialog>
  );
}
