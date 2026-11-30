import { useEffect, useState, type FormEvent } from "react";
import { RefreshCw } from "lucide-react";
import { api, ApiError } from "../api/client";
import type {
  BotSummary, CapabilityAccess, CapabilityEntry, CapabilityGrant, CapabilityInventory, CapabilityTarget,
} from "../api/types";

type BotChoice = Pick<BotSummary, "bot_id" | "name">;
type Update = (request: () => Promise<CapabilityInventory>, message: string) => Promise<void>;

const statusNames = { discovered: "待登记", registered: "已登记", disabled: "已停用" };
const channelNames = { local: "本机命令行", web: "当前网页用户", qq: "QQ 私聊", weixin: "微信私聊" };

function entryScope(target?: CapabilityTarget) {
  if (!target) return "已断开的绑定";
  const channel = channelNames[target.channel];
  if (target.channel !== "qq" && target.channel !== "weixin") return channel;
  const suffix = /^[a-f0-9]{64}$/i.test(target.binding) ? target.binding.slice(-6) : "";
  return suffix ? `${channel} · ${suffix}` : channel;
}

function RegistryItem({ entry, bots, targets, replacing, busy, update }: {
  entry: CapabilityEntry; bots: BotChoice[]; targets: CapabilityTarget[]; replacing: boolean; busy: boolean; update: Update;
}) {
  const [botId, setBotId] = useState("");
  const [binding, setBinding] = useState("");
  const botName = (id: string) => bots.find(bot => bot.bot_id === id)?.name || id;
  const available = targets.filter(target => !entry.grants.some(grant =>
    grant.bot_id === target.bot_id && grant.binding === target.binding));
  const eligibleBots = [...new Set(available.map(target => target.bot_id))];
  const selectedBot = eligibleBots.includes(botId) ? botId : "";
  const destinations = available.filter(target => target.bot_id === selectedBot);
  const selected = destinations.find(target => target.binding === binding);
  const dependencies = entry.dependencies ?? [];
  const grantChange = (grant: CapabilityGrant, enabled: boolean) =>
    update(() => api.setCapabilityGrant(entry.id, entry.version, entry.generation, grant, enabled),
      enabled ? `已授权 ${botName(grant.bot_id)} 使用此版本。` : `已撤销 ${botName(grant.bot_id)} 的这项授权。`);
  const registered = entry.status === "registered";
  const actionTitle = registered ? "停用" : replacing ? "切换到此版本" : entry.status === "disabled" ? "重新启用" : "登记此版本";

  return (
    <article className="card registry-entry" aria-label={entry.name}>
      <div className="card-header">
        <div>
          <h3>{entry.name}</h3>
          <span className="registry-kind">{entry.kind === "skill" ? "Skill" : "MCP"} · {entry.provider}</span>
        </div>
        <span className={`badge ${registered ? "completed" : entry.status === "discovered" ? "draft" : ""}`}>{statusNames[entry.status]}</span>
      </div>
      <p className="registry-permission">{entry.permission}</p>
      <dl className="registry-meta">
        <dt>来源</dt>
        <dd>{/^https:\/\//i.test(entry.source)
          ? <a href={entry.source} target="_blank" rel="noopener noreferrer">{entry.source}</a>
          : entry.source}</dd>
        <dt>版本</dt><dd><code>{entry.version}</code></dd>
        <dt>运行位置</dt><dd>{entry.runtime}</dd>
        {dependencies.length > 0 && <><dt>所需能力</dt><dd>{dependencies.join("、")}</dd></>}
        {entry.tools.length > 0 && <><dt>工具</dt><dd>{entry.tools.join("、")}</dd></>}
      </dl>
      <div className="registry-actions">
        {replacing && <small>切换版本后，使用它的 Bot 和账号需要重新授权。</small>}
        {registered && entry.grants.length > 0 && <small>停用会撤销已保存的 Bot 和账号授权。</small>}
        <button className={`btn ${registered ? "" : "btn-primary"}`} type="button" disabled={busy}
          onClick={() => update(() => api.setCapabilityState(entry.id, entry.version, entry.generation, registered ? "disabled" : "registered"),
            `${entry.name} ${registered ? "已停用" : "已登记此版本"}。`)}>{actionTitle}</button>
      </div>
      {(registered || entry.grants.length > 0) && (
        <details className="registry-grants">
          <summary>Bot 使用授权（{entry.grants.length}）</summary>
          {entry.grants.length > 0 && <ul>
            {entry.grants.map(grant => {
              const target = targets.find(item => item.bot_id === grant.bot_id && item.binding === grant.binding);
              const label = `${botName(grant.bot_id)} · ${entryScope(target)}`;
              return <li key={grant.bot_id + "/" + grant.binding}>
                <span>{label}</span>
                <button type="button" className="btn" aria-label={`撤销 ${label} 的授权`} disabled={busy}
                  onClick={() => grantChange(grant, false)}>撤销</button>
              </li>;
            })}
          </ul>}
          {registered && available.length > 0 && (
            <form className="registry-form" onSubmit={event => {
              event.preventDefault();
              if (selected && !busy) void grantChange(selected, true);
            }}>
              <label className="field"><span className="field-label">使用此版本的 Bot</span>
                <select className="select" value={selectedBot} disabled={busy} onChange={event => {
                  setBotId(event.target.value); setBinding("");
                }}>
                  <option value="">选择 Bot</option>
                  {eligibleBots.map(id => <option key={id} value={id}>{botName(id)} · @{id}</option>)}
                </select>
              </label>
              <label className="field"><span className="field-label">使用范围</span>
                <select className="select" value={selected?.binding ?? ""} disabled={busy || !selectedBot}
                  onChange={event => setBinding(event.target.value)}>
                  <option value="">选择用户入口</option>
                  {destinations.map(target => <option key={target.binding} value={target.binding}>{entryScope(target)}</option>)}
                </select>
              </label>
              <button className="btn" type="submit" disabled={busy || !selected}>授予使用权</button>
            </form>
          )}
          {registered && available.length === 0 && entry.grants.length === 0 && <p>当前没有可授权的 Bot 和用户入口。</p>}
        </details>
      )}
    </article>
  );
}

export function CapabilityWorkspace({ bots }: { bots: BotChoice[] }) {
  const [inventory, setInventory] = useState<CapabilityInventory | null>(null);
  const [service, setService] = useState("");
  const [access, setAccess] = useState<CapabilityAccess>("read");
  const [filter, setFilter] = useState("");
  const [busy, setBusy] = useState(true);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    api.listCapabilities(controller.signal).then(data => {
      if (!controller.signal.aborted) setInventory(data);
    }).catch((err: unknown) => {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : String(err));
    }).finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, []);

  const update: Update = async (request, successMessage) => {
    if (busy) return;
    setBusy(true); setError(""); setMessage("");
    try {
      setInventory(await request());
      setMessage(successMessage);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      if (err instanceof ApiError && err.status === 409) {
        try { setInventory(await api.listCapabilities()); } catch { /* Keep the original conflict visible. */ }
      }
    } finally {
      setBusy(false);
    }
  };

  const discover = (event: FormEvent) => {
    event.preventDefault();
    const slug = service.trim().toLowerCase();
    if (!slug || busy) return;
    setFilter("");
    void update(() => api.discoverCapabilities(slug, access), `已核查 ${slug} 的可登记版本。`);
  };
  const needle = filter.trim().toLowerCase();
  const entries = (inventory?.entries ?? []).filter(entry =>
    [entry.name, entry.provider, entry.kind, ...entry.tools].some(value => value.toLowerCase().includes(needle)));
  const sources = (inventory?.sources ?? []).filter(source => source.kind === (access === "guidance" ? "skill" : "mcp"));
  const activeIds = new Set(inventory?.entries.filter(entry => entry.status === "registered").map(entry => entry.id));

  return (
    <section className="stream-column registry" aria-label="技能与 MCP 管理" aria-busy={busy}>
      <form className="card registry-form" onSubmit={discover}>
        <label className="field"><span className="field-label">能力类型</span>
          <select className="select" value={access} disabled={busy} onChange={event => setAccess(event.target.value as CapabilityAccess)}>
            <option value="read">MCP · 读取</option><option value="write">MCP · 写入</option>
            <option value="guidance">Skill · 文档</option>
          </select>
        </label>
        <label className="field"><span className="field-label">服务或技能标识</span>
          <input className="input" value={service} onChange={event => setService(event.target.value)}
            placeholder={access === "guidance" ? "如 doc-coauthoring" : "如 liepin"} list="registry-sources"
            pattern="[a-zA-Z0-9][a-zA-Z0-9\-]{0,47}" title="使用英文、数字或短横线" maxLength={48} required disabled={busy} />
        </label>
        <datalist id="registry-sources">{sources.map(source => <option key={source.id} value={source.id}>{source.name}</option>)}</datalist>
        <button className="btn btn-primary" type="submit" disabled={busy || !service.trim()}>查找可登记版本</button>
      </form>
      <div className="registry-list-header">
        <label className="field"><span className="field-label">筛选目录</span>
          <input className="input" type="search" placeholder="按名称、服务方或工具筛选" value={filter}
            onChange={event => setFilter(event.target.value)} />
        </label>
        <button type="button" className="btn" disabled={busy}
          onClick={() => update(() => api.listCapabilities(), "目录已刷新。")}>
          <RefreshCw size={14} aria-hidden="true" />刷新目录
        </button>
      </div>
      {error && <div className="banner-error" role="alert">{error}</div>}
      {(busy || message) && <div className="registry-status" role="status">{busy ? "正在读取能力目录…" : message}</div>}
      {inventory && entries.length === 0 && <div className="empty-state">
        {needle ? "没有匹配的能力。" : "目录中暂无版本。可从上方查找并登记。"}
      </div>}
      {inventory && entries.map(entry => <RegistryItem key={entry.id + "/" + entry.version} entry={entry}
        bots={bots} targets={inventory.targets} replacing={entry.status !== "registered" && activeIds.has(entry.id)}
        busy={busy} update={update} />)}
    </section>
  );
}
