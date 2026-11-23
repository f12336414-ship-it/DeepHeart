import { useCallback, useEffect, useState, type FormEvent } from "react";
import { CheckCircle2, Plus, Search, XCircle } from "lucide-react";
import { api } from "../api/client";
import type { BotSummary, MemoryCandidate, MemoryEntry } from "../api/types";

interface MemoryWorkspaceProps {
  bots: BotSummary[];
  onError: (msg: string) => void;
}

export function MemoryWorkspace({ bots, onError }: MemoryWorkspaceProps) {
  const [query, setQuery] = useState("");
  const [scopeFilter, setScopeFilter] = useState("");
  const [spaceFilter, setSpaceFilter] = useState("");
  const [spaces, setSpaces] = useState<string[]>([]);
  const [rules, setRules] = useState<MemoryEntry[]>([]);
  const [entries, setEntries] = useState<MemoryEntry[]>([]);
  const [candidates, setCandidates] = useState<MemoryCandidate[]>([]);
  const [busy, setBusy] = useState(false);

  // Rule form
  const [ruleKey, setRuleKey] = useState("");
  const [ruleText, setRuleText] = useState("");
  const [ruleScope, setRuleScope] = useState<"global" | "space" | "bot">("global");
  const [ruleRepo, setRuleRepo] = useState("");
  const [ruleBotId, setRuleBotId] = useState("coder");
  const [verifier, setVerifier] = useState("operator");

  const loadMemory = useCallback(async () => {
    try {
      const [rulesRes, entriesRes, candRes] = await Promise.all([
        api.listMemoryRules({
          scope: scopeFilter || undefined,
          space_id: spaceFilter || undefined,
        }),
        api.searchMemory({
          query: query.trim() || undefined,
          scope: scopeFilter || undefined,
          space_id: spaceFilter || undefined,
        }),
        api.listMemoryCandidates({
          space_id: spaceFilter || undefined,
        }),
      ]);
      setRules(rulesRes.rules);
      setEntries(entriesRes.entries);
      setCandidates(candRes.candidates);
      setSpaces(Array.from(new Set([...rulesRes.spaces, ...entriesRes.spaces, ...candRes.spaces])));
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    }
  }, [onError, query, scopeFilter, spaceFilter]);

  useEffect(() => {
    void loadMemory();
  }, [loadMemory]);

  const handlePublishRule = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const form = e.currentTarget;
    if (!ruleKey.trim() || !ruleText.trim()) return;
    setBusy(true);
    try {
      await api.createMemoryRule({
        key: ruleKey.trim(),
        text: ruleText.trim(),
        verifier: verifier.trim() || "operator",
        source_ref: "ui:memory-hub",
        scope: ruleScope,
        repo: ruleScope === "global" ? null : ruleRepo.trim() || null,
        bot_id: ruleScope === "bot" ? ruleBotId : null,
      });
      setRuleKey("");
      setRuleText("");
      form.reset();
      await loadMemory();
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirm = async (id: string) => {
    setBusy(true);
    try {
      await api.confirmCandidate(id, { verifier: verifier.trim() || "operator", evidence: "ui:confirmed" });
      await loadMemory();
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleReject = async (id: string) => {
    setBusy(true);
    try {
      await api.rejectCandidate(id, { reviewer: verifier.trim() || "operator", reason: "rejected in UI" });
      await loadMemory();
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="stream-column">
      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <div style={{ fontWeight: 700, fontSize: "0.95rem" }}>记忆中枢检索 (Global / Space / Bot ACL)</div>
        <div className="row-inline">
          <div style={{ flex: 1, minWidth: 200 }}>
            <input
              className="input"
              aria-label="记忆搜索关键词"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="按 FTS5 或键名过滤长期记忆条目..."
            />
          </div>
          <select
            className="select"
            style={{ width: 130 }}
            aria-label="按作用域过滤"
            value={scopeFilter}
            onChange={(e) => setScopeFilter(e.target.value)}
          >
            <option value="">全部作用域</option>
            <option value="global">global</option>
            <option value="space">space</option>
            <option value="bot">bot</option>
          </select>
          <select
            className="select"
            style={{ width: 180 }}
            aria-label="按项目空间过滤"
            value={spaceFilter}
            onChange={(e) => setSpaceFilter(e.target.value)}
          >
            <option value="">全部 Space ({spaces.length})</option>
            {spaces.map((sp) => (
              <option key={sp} value={sp}>
                {sp}
              </option>
            ))}
          </select>
          <button type="button" className="btn" onClick={() => void loadMemory()}>
            <Search size={14} aria-hidden="true" />
            检索
          </button>
        </div>
      </div>

      <form className="card" onSubmit={handlePublishRule} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <div style={{ fontWeight: 700, fontSize: "0.9rem" }}>发布可信核心规则 (自动投影至 CLAUDE.md / AGENTS.md / USER.md)</div>
        <div className="grid-2">
          <input
            className="input mono"
            aria-label="规则 Key"
            placeholder="规则 Key（如 test-policy）"
            value={ruleKey}
            onChange={(e) => setRuleKey(e.target.value)}
            required
          />
          <select
            className="select"
            aria-label="规则作用域"
            value={ruleScope}
            onChange={(e) => setRuleScope(e.target.value as "global" | "space" | "bot")}
          >
            <option value="global">global（全局通用）</option>
            <option value="space">space（项目仓库级）</option>
            <option value="bot">bot（指定 Bot 私有）</option>
          </select>
        </div>
        {ruleScope !== "global" ? (
          <div className="grid-2">
            <input
              className="input mono"
              aria-label="关联 Git 仓库绝对路径"
              placeholder="关联 Git 仓库绝对路径 *"
              value={ruleRepo}
              onChange={(e) => setRuleRepo(e.target.value)}
              required
            />
            {ruleScope === "bot" ? (
              <select className="select" aria-label="规则所属 Bot" value={ruleBotId} onChange={(e) => setRuleBotId(e.target.value)}>
                {bots.map((b) => (
                  <option key={b.bot_id} value={b.bot_id}>
                    {b.name} (@{b.bot_id})
                  </option>
                ))}
              </select>
            ) : null}
          </div>
        ) : null}
        <textarea
          className="textarea"
          aria-label="规则正文"
          placeholder="输入必须严格遵守的团队或项目规范正文..."
          value={ruleText}
          onChange={(e) => setRuleText(e.target.value)}
          required
        />
        <div className="row-inline" style={{ justifyContent: "space-between" }}>
          <input
            className="input mono"
            style={{ width: 200 }}
            aria-label="核准人名称"
            value={verifier}
            onChange={(e) => setVerifier(e.target.value)}
            placeholder="核准人 (operator)"
          />
          <button type="submit" className="btn btn-primary" disabled={busy}>
            <Plus size={14} aria-hidden="true" />
            发布核心规则
          </button>
        </div>
      </form>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div style={{ fontWeight: 700, fontSize: "0.9rem" }}>待审核候选记忆 ({candidates.length})</div>
        {candidates.length === 0 ? (
          <div style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>当前没有待审核的候选沉淀记忆。</div>
        ) : (
          candidates.map((cand) => (
            <div key={cand.id} className="approval-card" style={{ marginTop: 0 }}>
              <div className="row-inline" style={{ justifyContent: "space-between", marginBottom: 4 }}>
                <span className="mono" style={{ fontWeight: 700, fontSize: "0.82rem" }}>
                  {cand.key} ({cand.scope}/{cand.kind})
                </span>
                <span className="badge">{cand.source_bot}</span>
              </div>
              <div style={{ fontSize: "0.84rem", marginBottom: 8 }}>{cand.value}</div>
              <div className="row-inline" style={{ justifyContent: "space-between" }}>
                <span className="mono" style={{ fontSize: "0.72rem", color: "var(--text-muted)" }}>
                  来源: {cand.origin} · {cand.source_ref}
                </span>
                <div className="row-inline" style={{ gap: 6 }}>
                  <button type="button" className="btn btn-primary" disabled={busy} onClick={() => handleConfirm(cand.id)}>
                    <CheckCircle2 size={13} aria-hidden="true" />
                    转正确认
                  </button>
                  <button type="button" className="btn btn-danger" disabled={busy} onClick={() => handleReject(cand.id)}>
                    <XCircle size={13} aria-hidden="true" />
                    驳回
                  </button>
                </div>
              </div>
            </div>
          ))
        )}
      </div>

      <div className="card" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div style={{ fontWeight: 700, fontSize: "0.9rem" }}>
          生效规则与长期条目 ({rules.length} 条规则 / {entries.length} 条匹配记忆)
        </div>
        {entries.length === 0 ? (
          <div style={{ fontSize: "0.8rem", color: "var(--text-muted)" }}>当前作用域下尚无长期记忆记录。</div>
        ) : (
          entries.map((entry) => (
            <div
              key={`${entry.id}`}
              style={{
                padding: "8px 10px",
                borderRadius: "var(--radius-md)",
                background: "var(--bg-elevated)",
                border: "1px solid var(--border)",
              }}
            >
              <div className="row-inline" style={{ justifyContent: "space-between", marginBottom: 4 }}>
                <span className="mono" style={{ fontWeight: 700, fontSize: "0.8rem" }}>
                  {entry.key}
                </span>
                <div className="row-inline" style={{ gap: 6 }}>
                  <span className="badge">{entry.scope}</span>
                  <span className="badge">{entry.kind}</span>
                  {entry.revision ? <span className="badge mono">rev.{entry.revision}</span> : null}
                </div>
              </div>
              <div style={{ fontSize: "0.83rem", whiteSpace: "pre-wrap" }}>{entry.text}</div>
            </div>
          ))
        )}
      </div>
    </div>
  );
}
