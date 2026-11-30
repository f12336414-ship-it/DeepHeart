import { useEffect, useState } from "react";
import { api } from "../api/client";

export function CommunityInstall({ ticket }: { ticket: string }) {
  const [preview, setPreview] = useState<Awaited<ReturnType<typeof api.previewCommunityInstall>> | null>(null);
  const [result, setResult] = useState<Awaited<ReturnType<typeof api.installCommunityBot>> | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let live = true;
    api.previewCommunityInstall(ticket).then(p => {if (live) setPreview(p);})
      .catch(e => {if (live) setError(e.message);});
    return () => {live = false;};
  }, [ticket]);
  const install = async () => {
    if (!preview || busy) return;
    setBusy(true); setError("");
    try {
      setResult(await api.installCommunityBot(ticket, preview.source.sha256));
      history.replaceState(null, "", location.pathname + location.search);
    } catch (e) {setError(e instanceof Error ? e.message : "导入失败");}
    finally {setBusy(false);}
  };
  return <main className="connection-page"><h1>{result ? "Bot 已导入本机" : "核对社区 Bot"}</h1>
    {preview && <><h2>{preview.recipe.blueprint.name} · v{preview.source.version}</h2>
      <p>发布者 @{preview.source.publisher} · 分享者 @{preview.source.sharer}</p>
      <p>本次安装计入 @{preview.installer}。 <a href={preview.issuer + "/s/" + preview.source.share_id + "/"}>返回分享页切换账号</a></p>
      <p>{preview.recipe.blueprint.duty}</p><p>请求的工具 {preview.recipe.manifest.tools.join("、") || "无"} · 权限 {preview.recipe.manifest.permissions.join("、") || "无"}</p>
      <details><summary>公开指令</summary><p style={{whiteSpace:"pre-wrap"}}>{preview.recipe.blueprint.prompt.text}</p></details>
      {preview.recipe.manifest.dependencies?.map(dep => <p key={dep.id}>所需 {dep.kind.toUpperCase()} · {dep.name} · <code>{dep.version}</code></p>)}
      {preview.recipe.skills.map(s => <details key={s.name}><summary>Skill · {s.name}</summary><pre style={{whiteSpace:"pre-wrap"}}>{s.text}</pre></details>)}
      {!result && <><p>确认后进入本机隔离区，审核启用时再配置权限。社区会记录一次安装归属。</p>
        <button className="btn btn-primary" disabled={busy} onClick={install}>{busy ? "正在导入…" : "确认导入此版本"}</button></>}
    </>}
    {result && <><p role="status">{result.receipt_error || (result.recorded ? "社区已收到安装回执。" : "社区回执待发送，本机会自动重试。")}</p>
      {result.first_sharer && <p>此账号的首次安装归属 @{result.first_sharer}。</p>}
      <a className="btn btn-primary" href={"/?bot=" + encodeURIComponent(result.bot_id)}>查看并审核本机助手</a>
      {Boolean(preview?.recipe.manifest.dependencies?.length) && <a className="btn" href="/?view=capabilities">在本机配置依赖权限</a>}</>}
    {error && <p role="alert">{error} <a href="/community">返回社区</a></p>}
    {!preview && !error && <p>正在核对发布来源…</p>}</main>;
}
