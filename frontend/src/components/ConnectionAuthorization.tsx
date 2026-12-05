import { useEffect, useState, type FormEvent } from "react";
import { api, ApiError } from "../api/client";
import type { TaskSummary } from "../api/types";

type BrowserLoginMode = "window" | "cookies" | "credentials";

interface BrowserLoginMcpInfo {
  name: string;
  authorization_url: string;
}

interface BrowserLoginCliInfo {
  binary: string;
  login_command: string;
  installed?: boolean;
  authenticated?: boolean;
}

export interface BrowserLoginMeta {
  defaultMode: BrowserLoginMode;
  supportsCredentials: boolean;
  supportsWindow: boolean;
  supportsCookies: boolean;
  loginHint: string;
  mcpInfo: BrowserLoginMcpInfo | null;
  cliInfo: BrowserLoginCliInfo | null;
}

export function resolveBrowserLoginMeta(detail: Record<string, unknown> | null | undefined): BrowserLoginMeta {
  const url = String(detail?.url ?? "").toLowerCase();
  const sessionName = String(detail?.session_name ?? "").toLowerCase();
  const combined = `${url} ${sessionName}`;

  const isCsdn = combined.includes("csdn");
  const isXhs = combined.includes("xiaohongshu") || combined.includes("xhslink");
  const isLiepin = combined.includes("liepin");
  const isGithub = combined.includes("github");
  const isQrOrCliOnly = isCsdn || isXhs || isLiepin || isGithub;

  const supportsCredentials =
    typeof detail?.supports_credentials === "boolean" ? detail.supports_credentials : !isQrOrCliOnly;
  const supportsWindow =
    typeof detail?.supports_window === "boolean" ? detail.supports_window : true;
  const supportsCookies =
    typeof detail?.supports_cookies === "boolean" ? detail.supports_cookies : true;

  const rawMcp = detail?.mcp_info as Record<string, unknown> | undefined;
  let mcpInfo: BrowserLoginMcpInfo | null =
    rawMcp && typeof rawMcp === "object" && (rawMcp.authorization_url || rawMcp.source)
      ? {
          name: String(rawMcp.name ?? rawMcp.provider ?? "官方 MCP"),
          authorization_url: String(rawMcp.authorization_url ?? rawMcp.source ?? ""),
        }
      : null;
  if (!mcpInfo && isLiepin) {
    mcpInfo = { name: "猎聘求职 MCP", authorization_url: "https://www.liepin.com/mcp/auth" };
  }

  const rawCli = detail?.cli_info as Record<string, unknown> | undefined;
  let cliInfo: BrowserLoginCliInfo | null =
    rawCli && typeof rawCli === "object" && rawCli.login_command
      ? {
          binary: String(rawCli.binary ?? ""),
          login_command: String(rawCli.login_command),
          installed: Boolean(rawCli.installed),
          authenticated: Boolean(rawCli.authenticated),
        }
      : null;
  if (!cliInfo && isGithub) {
    cliInfo = { binary: "gh", login_command: "gh auth login" };
  }

  let loginHint = typeof detail?.login_hint === "string" ? detail.login_hint : "";
  if (!loginHint) {
    if (isCsdn) {
      loginHint = "CSDN 默认使用微信扫码 / 手机验证码 / APP 扫码登录（暂无官方 MCP/CLI），请优先使用「本机弹窗登录」。";
    } else if (isXhs) {
      loginHint = "小红书主要使用扫码 / 验证码登录（暂无官方 MCP/CLI），请优先使用「本机弹窗登录」。";
    } else if (isLiepin) {
      loginHint = "猎聘优先使用官方 MCP 授权，或使用「本机弹窗登录」扫码。";
    } else if (isGithub) {
      loginHint = "GitHub 优先使用官方 CLI（gh auth login），也可使用「本机弹窗登录」或粘贴 Cookie。";
    }
  }

  const rawDefault = String(detail?.default_mode ?? "");
  let defaultMode: BrowserLoginMode = supportsCredentials ? "credentials" : "window";
  if (rawDefault === "window" && supportsWindow) {
    defaultMode = "window";
  } else if (rawDefault === "cookies" && supportsCookies) {
    defaultMode = "cookies";
  } else if (rawDefault === "credentials" && supportsCredentials) {
    defaultMode = "credentials";
  } else if (!supportsCredentials) {
    defaultMode = supportsWindow ? "window" : "cookies";
  }

  return {
    defaultMode,
    supportsCredentials,
    supportsWindow,
    supportsCookies,
    loginHint,
    mcpInfo,
    cliInfo,
  };
}

export function ConnectionAuthorization({ taskId }: { taskId: string }) {
  const [task, setTask] = useState<TaskSummary | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [account, setAccount] = useState("");
  const [selectedLoginMode, setSelectedLoginMode] = useState<BrowserLoginMode | null>(null);
  const [username, setUsername] = useState("");
  const [cookies, setCookies] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const [submittedDone, setSubmittedDone] = useState(false);
  useEffect(() => {
    let active = true;
    setTask(null);
    setError("");
    setSelectedLoginMode(null);
    setSubmitted(false);
    setSubmittedDone(false);
    api.getTask(taskId).then(next => { if (active) setTask(next); })
      .catch(() => { if (active) setError("无法加载授权任务。"); });
    return () => { active = false; };
  }, [taskId]);
  const waitingForAccount = task?.status === "paused" && task.pause_detail?.kind === "connection_authorization"
    && task.pause_detail.connector === "account_mcp";
  const isBrowserLogin = task?.status === "paused" && task.pause_detail?.kind === "browser_login";
  const browserLoginMeta = resolveBrowserLoginMeta(isBrowserLogin ? task?.pause_detail : null);
  const isModeAllowed = (mode: BrowserLoginMode): boolean =>
    (mode === "window" && browserLoginMeta.supportsWindow) ||
    (mode === "cookies" && browserLoginMeta.supportsCookies) ||
    (mode === "credentials" && browserLoginMeta.supportsCredentials);
  const loginMode: BrowserLoginMode =
    selectedLoginMode && isModeAllowed(selectedLoginMode) ? selectedLoginMode : browserLoginMeta.defaultMode;
  const setLoginMode = (mode: BrowserLoginMode) => setSelectedLoginMode(mode);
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
          if (submitted) {
            setError("");
            setSubmittedDone(true);
          } else {
            setError("这张授权页已失效，请回到原对话查看任务进度。");
          }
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
  }, [busy, waitingForAccount, task?.status, taskId, submitted]);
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
        setSubmitted(true);
      } else {
        setTask(await api.authorizeConnection(taskId, task.pause_version, account.trim(), String(fields.get("secret") ?? "")));
        setSubmitted(true);
        form.reset();
        setAccount("");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "授权未完成。");
    } finally {
      setBusy(false);
    }
  };
  const submitBrowserLoginForm = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!task || busy) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    setBusy(true);
    setError("");
    setSubmittedDone(false);
    try {
      if (loginMode === "cookies") {
        setTask(await api.submitBrowserLogin(taskId, {
          pause_version: task.pause_version,
          mode: "cookies",
          cookies: cookies.trim(),
        }));
        setSubmitted(true);
        setCookies("");
      } else {
        setTask(await api.submitBrowserLogin(taskId, {
          pause_version: task.pause_version,
          mode: "credentials",
          username: username.trim(),
          password: String(fields.get("password") ?? ""),
        }));
        setSubmitted(true);
        form.reset();
        setUsername("");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "网站登录未完成。");
    } finally {
      setBusy(false);
    }
  };
  const openLocalBrowserWindow = async () => {
    if (!task || busy) return;
    setBusy(true);
    setError("");
    setSubmittedDone(false);
    try {
      setTask(await api.submitBrowserLogin(taskId, {
        pause_version: task.pause_version,
        mode: "window",
      }));
      setSubmitted(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "未能打开本机登录窗口。");
    } finally {
      setBusy(false);
    }
  };
  return <main className="connection-page">
    <h1>{task?.status === "completed" || submittedDone ? "已完成并继续" : isBrowserLogin ? "登录网站并继续任务" : "授权 DeepHeart 连接账号"}</h1>
    {task && <p>任务交给 @{String(task.payload.bot_id)} · {task.task_id}</p>}
    {task?.status === "completed" ? <p role="status">{String(task.result?.summary)}</p>
      : submittedDone ? <p role="status">登录信息已提交，任务已继续执行并完成。请回到原对话查看结果。</p>
      : isBrowserLogin ? <>
        <p>目标站点 <strong>{String(task.pause_detail?.url ?? "")}</strong> · 会话 {String(task.pause_detail?.session_name ?? "default")}</p>
        {browserLoginMeta.mcpInfo && <p role="status">
          优先方式：官方 MCP 授权（{browserLoginMeta.mcpInfo.name}）
          {browserLoginMeta.mcpInfo.authorization_url.startsWith("https://") && <>
            {" · "}
            <a className="btn" href={browserLoginMeta.mcpInfo.authorization_url} target="_blank" rel="noreferrer">前往官方 MCP 授权</a>
          </>}
        </p>}
        {browserLoginMeta.cliInfo && <p role="status">
          优先方式：官方 CLI 登录 · <code>{browserLoginMeta.cliInfo.login_command}</code>
        </p>}
        {browserLoginMeta.loginHint && <p>{browserLoginMeta.loginHint}</p>}
        <p className="row-inline" role="group" aria-label="登录方式">
          {browserLoginMeta.supportsWindow && <button type="button" className={loginMode === "window" ? "btn btn-primary" : "btn"}
            onClick={() => { setLoginMode("window"); setError(""); }}>本机弹窗登录</button>}
          {browserLoginMeta.supportsCookies && <button type="button" className={loginMode === "cookies" ? "btn btn-primary" : "btn"}
            onClick={() => { setLoginMode("cookies"); setError(""); }}>粘贴 Cookie</button>}
          {browserLoginMeta.supportsCredentials && <button type="button" className={loginMode === "credentials" ? "btn btn-primary" : "btn"}
            onClick={() => { setLoginMode("credentials"); setError(""); }}>账号密码登录</button>}
        </p>
        {loginMode === "credentials" && browserLoginMeta.supportsCredentials && <form onSubmit={submitBrowserLoginForm} className="field" autoComplete="off">
          <label>账号 / 邮箱 / 用户名
            <input className="input" name="username" autoComplete="off" value={username}
              onChange={e => setUsername(e.target.value)} required maxLength={320} /></label>
          <label>密码
            <input className="input" name="password" type="password" autoComplete="off" required maxLength={2048} /></label>
          <p>提交后仅在本机浏览器会话中尝试登录一次，不会把密码保存到数据库。</p>
          <button className="btn btn-primary" type="submit" disabled={busy}>{busy ? "正在登录验证…" : "提交登录并继续"}</button>
        </form>}
        {loginMode === "cookies" && browserLoginMeta.supportsCookies && <form onSubmit={submitBrowserLoginForm} className="field" autoComplete="off">
          <label>Cookie（如 auth_token=...; ct0=... 或 JSON Cookie 数组）
            <textarea className="input" name="cookies" rows={4} autoComplete="off" value={cookies}
              onChange={e => setCookies(e.target.value)} required maxLength={16384} /></label>
          <p>导入后会写入当前站点的独立浏览器配置并保存登录态（校验不通过会自动回滚），完成后自动继续任务。</p>
          <button className="btn btn-primary" type="submit" disabled={busy}>{busy ? "正在验证 Cookie…" : "导入 Cookie 并继续"}</button>
        </form>}
        {loginMode === "window" && browserLoginMeta.supportsWindow && <div className="field">
          <p>若站点使用微信扫码、手机验证码、APP 扫码或两步验证，请点击下方按钮在本机弹出 Chromium 窗口手动登录，登录完成后会自动接手继续。</p>
          <button type="button" className="btn btn-primary" disabled={busy} onClick={openLocalBrowserWindow}>
            {busy ? "正在启动登录窗口…" : "打开本机浏览器登录窗口"}
          </button>
        </div>}
      </>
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
