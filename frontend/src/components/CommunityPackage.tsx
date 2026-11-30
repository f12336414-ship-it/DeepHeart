import { useState } from "react";
import { Package } from "lucide-react";
import { api } from "../api/client";
import type { BotDetail, CapabilityEntry } from "../api/types";
import { ModalDialog } from "./primitives/ModalDialog";

export function CommunityPackage({ bot }: { bot: BotDetail }) {
  const [open, setOpen] = useState(false);
  const [prompt, setPrompt] = useState("");
  const [skills, setSkills] = useState<string[]>([]);
  const [available, setAvailable] = useState<CapabilityEntry[] | null>(null);
  const [selected, setSelected] = useState<Record<string,string>>({});
  const [prepared, setPrepared] = useState<Awaited<ReturnType<typeof api.packageCommunityBot>> | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const source = bot.community_source;
  if (source) return <section className="card"><strong>社区来源</strong>
    <p>发布者 @{source.publisher} · 分享者 @{source.sharer} · 社区 v{source.version}</p>
    <a className="btn" href={source.issuer + "/s/" + source.share_id + "/"} target="_blank" rel="noreferrer">查看版本与转发</a></section>;

  const prepare = async () => {
    setBusy(true); setError("");
    try { setPrepared(await api.packageCommunityBot({bot_id: bot.bot_id, version: bot.version, public_prompt: prompt, skills, dependencies:selected})); }
    catch (err) { setError(err instanceof Error ? err.message : "打包失败"); }
    finally { setBusy(false); }
  };
  const download = () => {
    if (!prepared) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(prepared.package)], {type: "application/json"}));
    const a = document.createElement("a");
    a.href = url; a.download = bot.bot_id + ".draft.bot.json"; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  return <><button className="btn" type="button" onClick={async () => {
    setPrompt(bot.system_prompt); setSkills([]); setPrepared(null); setError(""); setAvailable(null); setSelected({});
    setOpen(true); setBusy(true);
    try {
      const inventory = await api.listCapabilities();
      const granted = inventory.entries.filter(entry => entry.status === "registered" && entry.grants.some(g => g.bot_id === bot.bot_id));
      setAvailable(granted); setSelected(Object.fromEntries(granted.map(e => [e.id, e.version])));
    } catch { setError("未能读取本机依赖，请重新打开打包窗口。"); }
    finally { setBusy(false); }
  }}><Package size={15} />打包为社区 Bot</button>
  <ModalDialog open={open} onClose={() => setOpen(false)} title={"打包「" + bot.name + "」"}>
    <p>{bot.duty}</p><p>工具 {bot.tools.join("、") || "无"} · 权限 {bot.permissions.join("、") || "无"}</p>
    <label className="field">公开指令<textarea className="textarea" rows={6} maxLength={20000} value={prompt} disabled={busy}
      onChange={(e) => {setPrompt(e.target.value); setPrepared(null);}} /></label>
    {bot.skills.filter(s => !s.task_id).map(s => <label key={s.sha256}><input type="checkbox" disabled={busy}
      checked={skills.includes(s.sha256)} onChange={e => {
        setSkills(e.target.checked ? [...skills, s.sha256] : skills.filter(v => v !== s.sha256)); setPrepared(null);
      }} />附带已核准的 {s.name} 文档</label>)}
    {available?.map(dep => <label key={dep.id}><input type="checkbox" checked={Boolean(selected[dep.id])} disabled={busy}
      onChange={e => {
        const next = {...selected}; if (e.target.checked) next[dep.id] = dep.version; else delete next[dep.id];
        setSelected(next); setPrepared(null);
      }} />声明依赖 {dep.name} · {dep.kind.toUpperCase()} · {dep.version.slice(0,12)}</label>)}
    <p>打包内容会供安装者查看。在社区确认发布前，可以修改公开指令。</p>
    {error && <p role="alert">{error}</p>}
    {prepared ? <div className="row-inline"><form action={prepared.issuer + "/handoff/"} method="post" target="_blank" rel="noopener">
      <input type="hidden" name="package" value={JSON.stringify(prepared.package)} /><button className="btn btn-primary">到社区预览发布</button>
    </form><button className="btn" type="button" onClick={download}>下载待发布包</button></div>
    : <button className="btn btn-primary" disabled={busy || !available || !prompt.trim()} onClick={prepare}>生成 Bot 包</button>}
  </ModalDialog></>;
}
