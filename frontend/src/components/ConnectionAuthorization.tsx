import { useEffect, useState, type FormEvent } from "react";
import { api } from "../api/client";
import type { TaskSummary } from "../api/types";

export function ConnectionAuthorization({ taskId }: { taskId: string }) {
  const [task, setTask] = useState<TaskSummary | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [account, setAccount] = useState("");
  useEffect(() => {
    api.getTask(taskId).then(setTask).catch(() => setError("无法加载授权任务。"));
  }, [taskId]);
  useEffect(() => {
    if (task?.status !== "queued" && task?.status !== "running") return;
    let active = true;
    const timer = window.setInterval(() => {
      api.getTask(taskId).then((next) => { if (active) setTask(next); })
        .catch(() => { if (active) setError("暂时无法获取发现进度。"); });
    }, 1500);
    return () => { active = false; window.clearInterval(timer); };
  }, [task?.status, taskId]);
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
        {plan.authorization_url?.startsWith("https://") && <p><a className="btn"
          href={plan.authorization_url} target="_blank" rel="noreferrer">前往服务方授权</a></p>}
        <form onSubmit={authorize} className="field" autoComplete="off">
          {plan.account_label && <label>{plan.account_label}
            <input className="input" name="account" autoComplete="off" value={account}
              onChange={e => setAccount(e.target.value)} required maxLength={320} /></label>}
          <label>{plan.secret_label}
            <input className="input" name="secret" type="password" autoComplete="off" required maxLength={2048} /></label>
          <p>验证通过后，DeepHeart 会为当前 Bot 加密保存授权。</p>
          <button className="btn btn-primary" type="submit" disabled={busy}>{busy ? "正在验证…" : "授权并验证连接"}</button>
        </form>
      </> : <p>{!task ? "正在加载授权任务…" : task.status === "queued" || task.status === "running"
        ? "正在查找服务方的连接方式…" : String(task.pause_detail?.summary ?? "此任务当前没有待处理的账号授权。")}</p>}
    {error && <p role="alert">{error}</p>}
  </main>;
}
