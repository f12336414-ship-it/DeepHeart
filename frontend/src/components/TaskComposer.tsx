import { useEffect, useRef, useState, type FormEvent } from "react";
import { ChevronDown, ChevronUp, Send } from "lucide-react";
import { api } from "../api/client";
import type { BotSummary, HealthInfo } from "../api/types";

type TaskMode = "readonly" | "coding" | "browser";

interface TaskComposerProps {
  health: HealthInfo | null;
  defaultBotId?: string;
  recipient?: Pick<BotSummary, "bot_id" | "name" | "direct_task_mode"> | null;
  onSubmitted: (taskId: string) => Promise<void>;
  onConversation?: (id: string | null) => void;
  focused?: boolean;
  onError: (msg: string) => void;
}

export function TaskComposer({ health, recipient, defaultBotId = "analyst", onSubmitted, onError, onConversation, focused }: TaskComposerProps) {
  const storageKey = "deepheart.dialog." + (recipient ? "bot." + recipient.bot_id : "team");
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const [teamMode, setMode] = useState<TaskMode>("readonly");
  const mode = recipient?.direct_task_mode ?? teamMode;
  const modelRole = mode === "readonly" ? recipient?.bot_id ?? defaultBotId : "analyst";
  const [expanded, setExpanded] = useState(mode === "coding");
  const [request, setRequest] = useState("");
  const [taskId, setTaskId] = useState("");
  const [priority, setPriority] = useState(1);
  const [maxHops, setMaxHops] = useState(6);

  // Readonly fields
  const [inputsText, setInputsText] = useState("");
  const [documentsPath, setDocumentsPath] = useState("");
  const [memoryRepo, setMemoryRepo] = useState("");

  // Coding fields
  const [repo, setRepo] = useState("");
  const [testCmd, setTestCmd] = useState("pytest -q");
  const [followUp, setFollowUp] = useState("");
  const [publishRemote, setPublishRemote] = useState("");
  const [publishBranch, setPublishBranch] = useState("");
  const [requirePublishApproval, setRequirePublishApproval] = useState(false);

  // Browser fields
  const [url, setUrl] = useState("");
  const [attended, setAttended] = useState(false);
  const [loginOnly, setLoginOnly] = useState(false);
  const [chatCheck, setChatCheck] = useState(false);
  const [allowLoopback, setAllowLoopback] = useState(false);

  // Model overrides
  const [coderModel, setCoderModel] = useState("");
  const [reviewerModel, setReviewerModel] = useState("");
  const [analystModel, setAnalystModel] = useState("");

  const [submitting, setSubmitting] = useState(false);
  const inFlight = useRef(false);
  const retrySubmission = useRef<{ body: string; id: string } | null>(null);
  const pendingDialog = useRef<string | null>(null);

  function withTaskId<T extends object>(body: T) {
    if (taskId.trim()) return { ...body, task_id: taskId.trim() };
    const snapshot = JSON.stringify([mode, body]);
    if (retrySubmission.current?.body !== snapshot) {
      retrySubmission.current = { body: snapshot, id: crypto.randomUUID() };
    }
    return { ...body, task_id: retrySubmission.current.id };
  }

  const models = health?.models ?? [];

  const handleSubmit = async (e?: FormEvent) => {
    e?.preventDefault();
    if (inFlight.current) return;
    if (!request.trim()) {
      onError("请填写任务需求内容");
      return;
    }

    const overrides: Record<string, string> = {};
    if (mode === "coding" && coderModel) overrides.coder = coderModel;
    if (mode === "coding" && reviewerModel) overrides.reviewer = reviewerModel;
    if (mode !== "coding" && analystModel) overrides[modelRole] = analystModel;
    const modelOverrides = Object.keys(overrides).length > 0 ? overrides : undefined;

    inFlight.current = true;
    setSubmitting(true);
    try {
      let createdTaskId = "";
      if (mode === "readonly") {
        const inputs = inputsText
          .split(/\r?\n/)
          .map((line) => line.trim())
          .filter(Boolean);
        const id = sessionStorage.getItem(storageKey) || (pendingDialog.current ??= crypto.randomUUID());
        const created = await api.submitReadonly(withTaskId({
          request: request.trim(),
          conversation_id: id,
          bot_id: recipient?.bot_id,
          inputs,
          documents: documentsPath.trim() || null,
          memory_repo: memoryRepo.trim() || null,
          max_hops: maxHops,
          priority,
          model_overrides: modelOverrides,
        }), true);
        if (!mounted.current) return;
        pendingDialog.current = null;
        onConversation?.(id);
        createdTaskId = created.task_id;
      } else if (mode === "coding") {
        if (!repo.trim() || !testCmd.trim()) {
          setExpanded(true);
          throw new Error("编码任务必须提供 Git 源仓库路径和测试命令");
        }
        const argv = testCmd.trim().split(/\s+/).filter(Boolean);
        const created = await api.submitCoding(withTaskId({
          repo: repo.trim(),
          request: request.trim(),
          test_command: argv,
          max_hops: maxHops,
          priority,
          follow_up: followUp.trim() || null,
          publish_remote: publishRemote.trim() || null,
          publish_branch: publishBranch.trim() || null,
          require_publish_approval: requirePublishApproval,
          model_overrides: modelOverrides,
        }));
        createdTaskId = created.task_id;
      } else {
        if (!attended && !url.trim()) {
          setExpanded(true);
          throw new Error("网页研究任务请提供目标 URL 或勾选人工接管 DeepSeek");
        }
        const created = await api.submitBrowser(withTaskId({
          request: request.trim(),
          url: url.trim() || null,
          attended,
          login_only: loginOnly,
          chat_check: chatCheck,
          allow_loopback: allowLoopback,
          max_hops: maxHops,
          priority,
          model_overrides: modelOverrides,
        }));
        createdTaskId = created.task_id;
      }
      if (!mounted.current) return;
      retrySubmission.current = null;
      setRequest(current => current === request ? "" : current);
      setTaskId(current => current === taskId ? "" : current);
      if (mode !== "readonly") onConversation?.(null);
      await onSubmitted(createdTaskId);
    } catch (err) {
      if (mounted.current) onError(err instanceof Error ? err.message : String(err));
    } finally {
      inFlight.current = false;
      if (mounted.current) setSubmitting(false);
    }
  };

  return (
    <div className="composer-dock">
      <form className="composer-box" onSubmit={handleSubmit}>
        <div className="composer-tabs">
          {recipient ? <strong>{recipient.name}</strong> : <div className="segmented" role="group" aria-label="任务模式">
            <button type="button" aria-pressed={mode === "readonly"} onClick={() => setMode("readonly")}>
              通用任务
            </button>
            <button
              type="button"
              aria-pressed={mode === "coding"}
              onClick={() => {
                setMode("coding");
                setExpanded(true);
              }}
            >
              编码接力
            </button>
            <button
              type="button"
              aria-pressed={mode === "browser"}
              onClick={() => {
                setMode("browser");
                setExpanded(true);
              }}
            >
              网页研究
            </button>
          </div>}
          {mode === "readonly" && <button type="button" className="btn" disabled={submitting}
            onClick={() => { setRequest(""); setTaskId(""); onConversation?.(crypto.randomUUID()); }}>新对话</button>}
          {focused && <button type="button" className="btn" onClick={() => onConversation?.(null)}>查看任务流</button>}
          <button type="button" className="btn" onClick={() => setExpanded((v) => !v)}>
            {expanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronUp size={14} aria-hidden="true" />}
            {expanded ? "收起参数" : "授权与高级参数"}
          </button>
        </div>

        {expanded ? (
          <div style={{ padding: "6px 2px", borderTop: "1px solid var(--border)", display: "flex", flexDirection: "column", gap: 10 }}>
            <div className="grid-2">
              <div className="field">
                <label className="field-label" htmlFor="cmp-task-id">
                  自定义 Task ID（可选，用于幂等复投）
                </label>
                <input
                  id="cmp-task-id"
                  className="input mono"
                  value={taskId}
                  onChange={(e) => setTaskId(e.target.value)}
                  placeholder="留空自动生成"
                />
              </div>
              <div className="grid-2">
                <div className="field">
                  <label className="field-label" htmlFor="cmp-priority">
                    优先级
                  </label>
                  <select
                    id="cmp-priority"
                    className="select"
                    value={priority}
                    onChange={(e) => setPriority(Number(e.target.value))}
                  >
                    <option value={0}>P0（紧急）</option>
                    <option value={1}>P1（常规）</option>
                    <option value={2}>P2（低优）</option>
                    <option value={3}>P3（后台）</option>
                  </select>
                </div>
                <div className="field">
                  <label className="field-label" htmlFor="cmp-max-hops">
                    最大接棒数
                  </label>
                  <input
                    id="cmp-max-hops"
                    type="number"
                    min={1}
                    max={24}
                    className="input"
                    value={maxHops}
                    onChange={(e) => setMaxHops(Number(e.target.value) || 6)}
                  />
                </div>
              </div>
            </div>

            {mode === "readonly" ? (
              <div className="grid-2">
                <div className="field">
                  <label className="field-label" htmlFor="cmp-inputs">
                    只读输入文件路径（每行一个，绝对路径）
                  </label>
                  <textarea
                    id="cmp-inputs"
                    className="textarea mono"
                    style={{ minHeight: 54 }}
                    value={inputsText}
                    onChange={(e) => setInputsText(e.target.value)}
                    placeholder="/path/to/spec.md"
                  />
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  <div className="field">
                    <label className="field-label" htmlFor="cmp-docs">
                      只读文档目录 / 文件（可选）
                    </label>
                    <input
                      id="cmp-docs"
                      className="input mono"
                      value={documentsPath}
                      onChange={(e) => setDocumentsPath(e.target.value)}
                      placeholder="/path/to/docs"
                    />
                  </div>
                  <div className="field">
                    <label className="field-label" htmlFor="cmp-mem-repo">
                      关联项目记忆 Git 仓库（可选）
                    </label>
                    <input
                      id="cmp-mem-repo"
                      className="input mono"
                      value={memoryRepo}
                      onChange={(e) => setMemoryRepo(e.target.value)}
                      placeholder="/path/to/repo"
                    />
                  </div>
                </div>
              </div>
            ) : null}

            {mode === "coding" ? (
              <>
                <div className="grid-2">
                  <div className="field">
                    <label className="field-label" htmlFor="cmp-repo">
                      源 Git 仓库绝对路径 *
                    </label>
                    <input
                      id="cmp-repo"
                      className="input mono"
                      value={repo}
                      onChange={(e) => setRepo(e.target.value)}
                      placeholder="/path/to/git/repo"
                    />
                  </div>
                  <div className="field">
                    <label className="field-label" htmlFor="cmp-test">
                      显式验收测试命令 *
                    </label>
                    <input
                      id="cmp-test"
                      className="input mono"
                      value={testCmd}
                      onChange={(e) => setTestCmd(e.target.value)}
                      placeholder="python -m pytest -q"
                    />
                  </div>
                </div>
                <div className="grid-2">
                  <div className="field">
                    <label className="field-label" htmlFor="cmp-pub-remote">
                      自动发布远端（可选 bare 路径或 HTTPS）
                    </label>
                    <input
                      id="cmp-pub-remote"
                      className="input mono"
                      value={publishRemote}
                      onChange={(e) => setPublishRemote(e.target.value)}
                    />
                  </div>
                  <div className="field">
                    <label className="field-label" htmlFor="cmp-pub-branch">
                      自动发布分支（可选）
                    </label>
                    <input
                      id="cmp-pub-branch"
                      className="input mono"
                      value={publishBranch}
                      onChange={(e) => setPublishBranch(e.target.value)}
                    />
                  </div>
                </div>
                <div className="grid-2">
                  <div className="field">
                    <label className="field-label" htmlFor="cmp-followup">
                      审查通过后的只读总结提示（可选）
                    </label>
                    <input
                      id="cmp-followup"
                      className="input"
                      value={followUp}
                      onChange={(e) => setFollowUp(e.target.value)}
                    />
                  </div>
                  <label className="row-inline" style={{ alignSelf: "end", fontSize: "0.82rem", paddingBottom: 6 }}>
                    <input
                      type="checkbox"
                      checked={requirePublishApproval}
                      onChange={(e) => setRequirePublishApproval(e.target.checked)}
                    />
                    发布前暂停人工审批
                  </label>
                </div>
              </>
            ) : null}

            {mode === "browser" ? (
              <div className="grid-2">
                <div className="field">
                  <label className="field-label" htmlFor="cmp-url">
                    授权网址 URL {attended ? "（接管模式自动锁定官方 DeepSeek）" : "*"}
                  </label>
                  <input
                    id="cmp-url"
                    className="input mono"
                    disabled={attended}
                    value={url}
                    onChange={(e) => setUrl(e.target.value)}
                    placeholder="https://example.com/docs"
                  />
                </div>
                <div className="row-inline" style={{ alignSelf: "end", paddingBottom: 4 }}>
                  <label className="row-inline" style={{ fontSize: "0.8rem" }}>
                    <input
                      type="checkbox"
                      checked={attended}
                      onChange={(e) => {
                        setAttended(e.target.checked);
                        if (!e.target.checked) {
                          setLoginOnly(false);
                          setChatCheck(false);
                        }
                      }}
                    />
                    Attended DeepSeek
                  </label>
                  {attended ? (
                    <>
                      <label className="row-inline" style={{ fontSize: "0.8rem" }}>
                        <input
                          type="checkbox"
                          checked={loginOnly}
                          onChange={(e) => {
                            setLoginOnly(e.target.checked);
                            if (e.target.checked) setChatCheck(false);
                          }}
                        />
                        仅登录确认
                      </label>
                      <label className="row-inline" style={{ fontSize: "0.8rem" }}>
                        <input
                          type="checkbox"
                          checked={chatCheck}
                          onChange={(e) => {
                            setChatCheck(e.target.checked);
                            if (e.target.checked) setLoginOnly(false);
                          }}
                        />
                        Chat Check
                      </label>
                    </>
                  ) : (
                    <label className="row-inline" style={{ fontSize: "0.8rem" }}>
                      <input
                        type="checkbox"
                        checked={allowLoopback}
                        onChange={(e) => setAllowLoopback(e.target.checked)}
                      />
                      允许本地 Loopback 测试源
                    </label>
                  )}
                </div>
              </div>
            ) : null}

            {models.length > 0 ? (
              <div className="grid-2">
                {mode === "coding" ? (
                  <>
                    <div className="field">
                      <label className="field-label" htmlFor="cmp-coder-model">
                        coder 模型覆盖
                      </label>
                      <select
                        id="cmp-coder-model"
                        className="select"
                        value={coderModel}
                        onChange={(e) => setCoderModel(e.target.value)}
                      >
                        <option value="">自动路由</option>
                        {models.map((m) => (
                          <option key={m.id} value={m.id}>
                            {m.id} ({m.protocol}/{m.tier})
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="field">
                      <label className="field-label" htmlFor="cmp-reviewer-model">
                        reviewer 模型覆盖
                      </label>
                      <select
                        id="cmp-reviewer-model"
                        className="select"
                        value={reviewerModel}
                        onChange={(e) => setReviewerModel(e.target.value)}
                      >
                        <option value="">自动路由</option>
                        {models.map((m) => (
                          <option key={m.id} value={m.id}>
                            {m.id} ({m.protocol}/{m.tier})
                          </option>
                        ))}
                      </select>
                    </div>
                  </>
                ) : (
                  <div className="field">
                    <label className="field-label" htmlFor="cmp-analyst-model">
                      {recipient?.name ?? modelRole} 模型覆盖
                    </label>
                    <select
                      id="cmp-analyst-model"
                      className="select"
                      value={analystModel}
                      onChange={(e) => setAnalystModel(e.target.value)}
                    >
                      <option value="">自动路由</option>
                      {models.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.id} ({m.protocol}/{m.tier})
                        </option>
                      ))}
                    </select>
                  </div>
                )}
              </div>
            ) : null}
          </div>
        ) : null}

        <div className="row-inline" style={{ alignItems: "flex-end", gap: 8 }}>
          <textarea
            className="textarea"
            aria-label="任务需求输入"
            placeholder={
              recipient && mode === "readonly"
                ? `给「${recipient.name}」下达任务（Ctrl+Enter 提交）`
                : mode === "coding"
                ? "输入编码需求，由 coder -> reviewer 接力实现并验收 (Ctrl+Enter 提交)..."
                : mode === "browser"
                  ? "输入网页研究指令与需要核查的问题 (Ctrl+Enter 提交)..."
                  : `发给默认 Bot @${defaultBotId}（Ctrl+Enter 提交）`
            }
            value={request}
            onChange={(e) => setRequest(e.target.value)}
            onKeyDown={(e) => {
              if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                e.preventDefault();
                void handleSubmit();
              }
            }}
          />
          <button
            type="submit"
            className="btn btn-primary"
            disabled={submitting || !request.trim()}
            style={{ minWidth: 96, height: 42 }}
          >
            <Send size={14} aria-hidden="true" />
            {submitting ? "派发中..." : recipient ? `发给${recipient.name}` : "派发任务"}
          </button>
        </div>
      </form>
    </div>
  );
}
