import { useEffect, useState, type FormEvent } from "react";
import { api, ApiError } from "../api/client";
import type { TaskSummary } from "../api/types";

export function ConnectionAuthorization({ taskId }: { taskId: string }) {
  const [task, setTask] = useState<TaskSummary | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [account, setAccount] = useState("");
  useEffect(() => {
    let active = true;
    setTask(null);
    setError("");
    api.getTask(taskId).then(next => { if (active) setTask(next); })
      .catch(() => { if (active) setError("无法加载授权任务。"); });
    return () => { active = false; };
  }, [taskId]);
  const waitingForAccount = task?.status === "paused" && task.pause_detail?.kind === "connection_authorization"
    && task.pause_detail.connector === "account_mcp";
  useEffect(() => {
    if (busy || (!waitingForAccount && task?.status !== "queued" && task?.status !== "running")) return;
    let active = true;
    let refreshing = false;
    const refresh = async () => {
      if (refreshing || document.hidden) return;
      refreshing = true;
      try {
        const next = await api.getTask(taskId);
        if (active) setTask(next);
      } catch (err) {
        if (active && err instanceof ApiError && err.status === 404) {
          setTask(null);
          setError("这张授权页已失效，请回到原对话查看任务进度。");
        }
      } finally {
        refreshing = false;
      }
    };
    const timer = window.setInterval(refresh, waitingForAccount ? 5000 : 1500);
    window.addEventListener("focus", refresh);
    return () => {
      active = false;
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
    };
  }, [busy, waitingForAccount, task?.status, taskId]);
  const plan = task?.pause_detail?.plan as Record<string, string> | undefined;
  const authorize = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!task || busy) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    setBusy(true);
    setError("");
    try {
      if (task.pause_detail?.kind === "connection_identification") {
        setTask(await api.identifyConnection(taskId, task.pause_version, account.trim()));
      } else {
        setTask(await api.authorizeConnection(taskId, task.pause_version, account.trim(), String(fields.get("secret") ?? "")));
        form.reset();
        setAccount("");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "授权未完成。");
    } finally {
      setBusy(false);
    }
  };
  return <main className="connection-page">
    <h1>{task?.status === "completed" ? "账号已连接" : "授权 DeepHeart 连接账号"}</h1>
    {task && <p>任务交给 @{String(task.payload.bot_id)} · {task.task_id}</p>}
    {task?.status === "completed" ? <p role="status">{String(task.result?.summary)}</p>
      : task?.status === "paused" && task.pause_detail?.kind === "connection_identification" ?
        <form onSubmit={authorize} className="field">
          <label>{String(task.pause_detail.account_label)}
            <input className="input" name="account" value={account} onChange={e => setAccount(e.target.value)} required maxLength={320} />
          </label>
          <button type="submit" className="btn btn-primary" disabled={busy}>继续授权</button>
        </form>
      : task?.status === "paused" && task.pause_detail?.kind === "connection_authorization" && plan ? <>
        <p>服务 <strong>{plan.provider}</strong> · {plan.endpoint} · {plan.scope}</p>
        {plan.reason && <p role="status">{plan.reason}</p>}
        {plan.authorization_url?.startsWith("https://") && <p><a className="btn"
          href={plan.authorization_url} target="_blank" rel="noreferrer">前往服务方授权</a></p>}
        <form onSubmit={authorize} className="field" autoComplete="off">
          {plan.account_label && <label>{plan.account_label}
            <input className="input" name="account" autoComplete="off" value={account}
              onChange={e => setAccount(e.target.value)} required maxLength={320} /></label>}
          <label>{plan.secret_label}
            <input className="input" name="secret" type="password" autoComplete="off" required maxLength={2048} /></label>
          {task.pause_detail.connector !== "account_mcp" &&
            <p>验证通过后，只有当前用户和当前 Bot 可以复用这份账号授权。</p>}
          <button className="btn btn-primary" type="submit" disabled={busy}>{busy ? "正在验证…" : "授权并验证连接"}</button>
        </form>
      </> : <p>{!task ? (error ? null : "正在加载授权任务…") : task.status === "queued" || task.status === "running"
        ? "正在查找服务方的连接方式…" : String(task.pause_detail?.summary ?? "此任务当前没有待处理的账号授权。")}</p>}
    {error && <p role="alert">{error}</p>}
  </main>;
}
