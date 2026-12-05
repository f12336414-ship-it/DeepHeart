import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api, ApiError } from "../api/client";
import type { TaskSummary } from "../api/types";
import { AcpWorkspace } from "../components/AcpWorkspace";
import { BotAvatar } from "../components/BotAvatar";
import { ModalDialog } from "../components/primitives/ModalDialog";
import { TaskCard } from "../components/TaskCard";
import { NotificationStatus } from "../components/NotificationStatus";
import { TaskComposer } from "../components/TaskComposer";
import { ConnectionAuthorization } from "../components/ConnectionAuthorization";
import { applyThemePreference, readStoredTheme } from "../state/theme";

it("submits once while Enter repeats, and preserves the draft for an explicit retry after failure", async () => {
  let rejectPost!: (reason: Error) => void;
  const dispatch = vi.spyOn(api, "submitReadonly").mockImplementation(
    () => new Promise((_resolve, reject) => { rejectPost = reject; }),
  );
  const onError = vi.fn();
  try {
    render(<TaskComposer health={null} onSubmitted={vi.fn()} onError={onError} />);
    const input = screen.getByRole("textbox", { name: "任务需求输入" });
    fireEvent.change(input, { target: { value: "总结刚才的任务" } });
    const submit = () => fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    submit();
    submit();
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "派发中..." })).toBeDisabled();
    rejectPost(new Error("暂时离线"));
    await waitFor(() => expect(onError).toHaveBeenCalledWith("暂时离线"));
    expect(input).toHaveValue("总结刚才的任务");
    submit();
    expect(dispatch).toHaveBeenCalledTimes(2);
    expect(dispatch.mock.calls[1]).toEqual(dispatch.mock.calls[0]);
    expect(dispatch.mock.calls[1][0].task_id).toBeTruthy();
    rejectPost(new Error("暂时离线"));
    await waitFor(() => expect(onError).toHaveBeenCalledTimes(2));
  } finally {
    dispatch.mockRestore();
  }
});

it("refreshes notification status after a private approval and allows the browser to revoke it", async () => {
  vi.spyOn(api, "requestNotificationLink").mockResolvedValue({ command: "确认共享通知记录 demo" });
  const status = vi.spyOn(api, "notificationStatus")
    .mockResolvedValueOnce({ summary: "查信成功，本次未发现新邮件", notification_access: { linked: true } })
    .mockResolvedValueOnce({ summary: "没有可见订阅", notification_access: { linked: false } });
  render(<NotificationStatus taskId="mail-task" summary="没有可见订阅" linked={false} onError={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "关联接收提醒的私聊" }));
  expect(await screen.findByText("确认共享通知记录 demo")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "刷新通知状态" }));
  expect(await screen.findByText("查信成功，本次未发现新邮件")).toBeVisible();
  expect(screen.queryByText("确认共享通知记录 demo")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "解除本网页的通知关联" }));
  expect(await screen.findByText("没有可见订阅")).toBeVisible();
  expect(status).toHaveBeenLastCalledWith("mail-task", true);
});

it("shows tool selection only while a running task is still choosing", () => {
  const task: TaskSummary = {
    task_id: "route", status: "running", payload: { request: "推送了吗", choose_tool: true },
    priority: 1, pool: "light", resource_key: null, result: null, error: null, pause_version: 0,
    pause_detail: null, approval: null, cancel_requested: false, pending_approval: null, relay: null,
    control: { cancel_requested: false, steer_version: 0, steer_payload: null },
  };
  const props = { selected: false, onSelect: vi.fn(), onUpdated: vi.fn(), onError: vi.fn() };
  const { rerender } = render(<TaskCard {...props} task={task} />);
  expect(screen.getByRole("status")).toHaveTextContent("正在选择处理工具");
  rerender(<TaskCard {...props} task={{ ...task, payload: { ...task.payload, tool_call: { tool: "notifications.status" } } }} />);
  expect(screen.queryByText("正在选择处理工具…")).toBeNull();
  rerender(<TaskCard {...props} task={{ ...task, status: "failed", error: "adapter timeout", result: { public_error: "选工具超时，尚未执行查询。" } }} />);
  expect(screen.getByText("选工具超时，尚未执行查询。")).toBeVisible();
  expect(screen.queryByText("adapter timeout")).toBeNull();
});

it("offers the task result download only when a completed reply has a file", () => {
  const task: TaskSummary = {
    task_id: "office-task", payload: { request: "做一份工作簿" }, priority: 1, pool: "light", resource_key: null,
    status: "completed", result: { summary: "已生成工作簿", file_artifact: "artifact-id" }, error: null, pause_version: 0,
    pause_detail: null, approval: null, cancel_requested: false, pending_approval: null, relay: null,
    control: { cancel_requested: false, steer_version: 0, steer_payload: null },
  };
  const props = { selected: false, onSelect: vi.fn(), onUpdated: vi.fn(), onError: vi.fn() };
  const { rerender } = render(<TaskCard {...props} task={task} />);
  const download = screen.getByRole("link", { name: "下载生成的文件" });
  expect(download).toHaveAttribute("href", "/api/v1/tasks/office-task/result/file");
  expect(download).toHaveAttribute("download");
  rerender(<TaskCard {...props} task={{ ...task, result: { summary: "已回复" } }} />);
  expect(screen.queryByRole("link", { name: "下载生成的文件" })).toBeNull();
});

it("opens the Xiaohongshu login window only for the displayed pause and reports a rejected resume", async () => {
  const task: TaskSummary = {
    task_id: "xhs-feed", payload: { request: "从推荐页读一篇笔记" }, status: "paused",
    pause_detail: { kind: "xiaohongshu_login", summary: "请在这台电脑上扫码登录。" }, pause_version: 3,
    result: null, error: null, approval: null, pending_approval: null, relay: null,
    priority: 1, pool: "light", resource_key: null, cancel_requested: false,
    control: { cancel_requested: false, steer_version: 0, steer_payload: null },
  };
  const props = { selected: false, onSelect: vi.fn(), onUpdated: vi.fn(), onError: vi.fn() };
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(new Response('{"error":"找不到该任务"}', { status: 404 }))
    .mockResolvedValueOnce(new Response("{}"));
  try {
    const { rerender } = render(<TaskCard {...props} task={task} />);
    expect(fetch).not.toHaveBeenCalled();
    const button = screen.getByRole("button", { name: "打开小红书登录窗口" });
    expect(screen.queryByRole("button", { name: /恢复|Resume/ })).toBeNull();
    fireEvent.click(button);
    await waitFor(() => expect(props.onError).toHaveBeenCalledWith("找不到该任务"));
    expect(props.onUpdated).not.toHaveBeenCalled();
    fireEvent.click(button);
    await waitFor(() => expect(props.onUpdated).toHaveBeenCalledOnce());
    for (const [url, options] of fetch.mock.calls) {
      expect(url).toBe("/api/v1/tasks/xhs-feed/resume");
      expect(options?.method).toBe("POST");
      expect(JSON.parse(String(options?.body))).toEqual({ pause_version: 3 });
    }
    rerender(<TaskCard {...props} task={{ ...task, status: "running" }} />);
    expect(screen.queryByRole("button", { name: "打开小红书登录窗口" })).toBeNull();
  } finally {
    fetch.mockRestore();
  }
});

it("answers the assigned specialist on the same task and pause version", async () => {
  const task: TaskSummary = {
    task_id: "site-task", payload: { kind: "connection", request: "帮我操作网站", bot_id: "auto-site", routed_from: "analyst" },
    priority: 1, pool: "light", resource_key: null, status: "paused", result: null, error: null,
    pause_version: 2, pause_detail: { kind: "clarification", summary: "想在网站上做什么？" }, approval: null,
    cancel_requested: false, control: { cancel_requested: false, steer_version: 0, steer_payload: null },
    pending_approval: null, relay: null,
  };
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({}));
  try {
    const updated = vi.fn().mockResolvedValue(undefined);
    render(<TaskCard task={task} selected={false} onSelect={vi.fn()} onUpdated={updated} onError={vi.fn()} />);
    expect(screen.getByText("@auto-site")).toBeInTheDocument();
    const send = screen.getByRole("button", { name: "补充并继续" });
    expect(send).toBeDisabled();
    fireEvent.change(screen.getByLabelText("想在网站上做什么？"), { target: { value: "搜索文章" } });
    fireEvent.click(send);
    await waitFor(() => expect(updated).toHaveBeenCalled());
    expect(fetch.mock.calls[0][0]).toBe("/api/v1/tasks/site-task/resume");
    expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toEqual({ pause_version: 2, clarification: "搜索文章" });
  } finally {
    fetch.mockRestore();
  }
});

it("sends a scoped request to the selected bot and keeps team modes in the team composer", async () => {
  const request = vi.spyOn(api, "submitReadonly").mockRejectedValue(new Error("fixture"));
  try {
    const props = { health: null, onSubmitted: vi.fn(), onError: vi.fn() };
    const { rerender } = render(<TaskComposer {...props}
      recipient={{ bot_id: "mail", name: "邮箱通知", direct_task_mode: "readonly" }} />);
    expect(screen.queryByRole("button", { name: "编码接力" })).toBeNull();
    fireEvent.change(screen.getByPlaceholderText(/给「邮箱通知」/), { target: { value: "摘要" } });
    fireEvent.click(screen.getByRole("button", { name: "发给邮箱通知" }));
    await waitFor(() => expect(request).toHaveBeenCalledWith(expect.objectContaining({ bot_id: "mail", request: "摘要" }), true));
    rerender(<TaskComposer {...props} key="team" defaultBotId="desk" />);
    expect(screen.getByRole("button", { name: "编码接力" })).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText(/默认 Bot @desk/), { target: { value: "你好" } });
    fireEvent.click(screen.getByRole("button", { name: "派发任务" }));
    await waitFor(() => expect(request).toHaveBeenLastCalledWith(
      expect.objectContaining({ bot_id: undefined, request: "你好" }), true));
  } finally {
    request.mockRestore();
  }
});

it("keeps the authorization form open after a rejected grant and displays the verification receipt on success", async () => {
  const task = { task_id: "mail-binding", payload: { bot_id: "mail" }, status: "paused", pause_version: 2,
    pause_detail: { kind: "connection_authorization", plan: { provider: "example.org", endpoint: "imap.example.org",
      scope: "只读打开收件箱", account_label: "邮箱地址", secret_label: "应用授权码" } } };
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json(task))
    .mockResolvedValueOnce(Response.json({ error: "授权未通过" }, { status: 400 }))
    .mockResolvedValueOnce(Response.json({ ...task, status: "completed", result: { summary: "EXAMINE INBOX 返回 OK" } }));
  try {
    render(<ConnectionAuthorization taskId="mail-binding" />);
    fireEvent.change(await screen.findByLabelText("邮箱地址"), { target: { value: "user@example.org" } });
    expect(screen.getByLabelText("应用授权码")).toHaveAttribute("type", "password");
    fireEvent.change(screen.getByLabelText("应用授权码"), { target: { value: "fixture" } });
    fireEvent.click(screen.getByRole("button", { name: "授权并验证连接" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("授权未通过");
    fireEvent.click(screen.getByRole("button", { name: "授权并验证连接" }));
    expect(await screen.findByRole("status")).toHaveTextContent("EXAMINE INBOX 返回 OK");
    expect(screen.queryByLabelText("应用授权码")).toBeNull();
  } finally {
    fetch.mockRestore();
  }
});

it.each(["此账号可由当前 Bot 在相同用户的后续任务复用。", "凭证仅用于此任务。"])(
  "shows the controller's account authorization scope: %s", async (scope) => {
    const task = { task_id: "account", payload: { bot_id: "reader" }, status: "paused",
      pause_detail: { kind: "connection_authorization", connector: "account_mcp",
        plan: { provider: "example.org", endpoint: "mcp.example.org", scope, reason: "服务方已拒绝原凭据。", secret_label: "授权凭证" } } };
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(task));
    try {
      render(<ConnectionAuthorization taskId="account" />);
      expect(await screen.findByText(scope, { exact: false })).toBeInTheDocument();
      expect(screen.getByRole("status")).toHaveTextContent("服务方已拒绝原凭据。");
      expect(screen.queryByText(/授权仅用于本次任务，加密保存/)).toBeNull();
    } finally {
      fetch.mockRestore();
    }
  }
);

it("closes the account form when another task has already supplied the shared authorization", async () => {
  const task = { task_id: "waiting", payload: { bot_id: "reader" }, status: "paused",
    pause_detail: { kind: "connection_authorization", connector: "account_mcp",
      plan: { provider: "example.org", scope: "只读", secret_label: "授权凭证" } } };
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json(task))
    .mockResolvedValueOnce(Response.json({ ...task, status: "completed", result: { summary: "已读回" } }));
  try {
    render(<ConnectionAuthorization taskId="waiting" />);
    expect(await screen.findByLabelText("授权凭证")).toBeInTheDocument();
    fireEvent.focus(window);
    expect(await screen.findByRole("status")).toHaveTextContent("已读回");
    expect(screen.queryByLabelText("授权凭证")).toBeNull();
    expect(fetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
  } finally {
    fetch.mockRestore();
  }
});

it("renders the browser_login card with credentials, cookie import, and local window actions", async () => {
  const task = {
    task_id: "x-login",
    payload: { bot_id: "dafeiyu" },
    status: "paused",
    pause_version: 2,
    pause_detail: { kind: "browser_login", url: "https://x.com/", session_name: "x" },
  };
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json(task))
    .mockResolvedValueOnce(Response.json({ ...task, status: "completed", result: { summary: "已刷到最新动态" } }));
  try {
    render(<ConnectionAuthorization taskId="x-login" />);
    expect(await screen.findByText("https://x.com/")).toBeInTheDocument();
    expect(screen.getByLabelText("账号 / 邮箱 / 用户名")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "粘贴 Cookie" }));
    fireEvent.change(screen.getByLabelText(/Cookie/), { target: { value: "auth_token=abc; ct0=def" } });
    fireEvent.click(screen.getByRole("button", { name: "导入 Cookie 并继续" }));
    expect(await screen.findByRole("status")).toHaveTextContent("已刷到最新动态");
  } finally {
    fetch.mockRestore();
  }
});

it("shows a friendly completion message instead of expired alert when polling gets 404 after submit", async () => {
  const task = {
    task_id: "x-done-404",
    payload: { bot_id: "dafeiyu" },
    status: "paused",
    pause_version: 1,
    pause_detail: { kind: "browser_login", url: "https://x.com/", session_name: "x-com" },
  };
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json(task))
    .mockResolvedValueOnce(Response.json({ ...task, status: "queued" }))
    .mockResolvedValueOnce(Response.json({ error: "找不到该任务" }, { status: 404 }));
  try {
    render(<ConnectionAuthorization taskId="x-done-404" />);
    expect(await screen.findByText("https://x.com/")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "粘贴 Cookie" }));
    fireEvent.change(screen.getByLabelText(/Cookie/), { target: { value: "auth_token=abc; ct0=def" } });
    fireEvent.click(screen.getByRole("button", { name: "导入 Cookie 并继续" }));
    await screen.findByText("正在查找服务方的连接方式…");
    fireEvent.focus(window);
    expect(await screen.findByRole("status")).toHaveTextContent("登录信息已提交，任务已继续执行并完成。请回到原对话查看结果。");
    expect(screen.queryByRole("alert")).toBeNull();
  } finally {
    fetch.mockRestore();
  }
});

it("defaults CSDN browser_login (including legacy pause_detail) to window mode and hides password form", async () => {
  const csdnTask = {
    task_id: "csdn-legacy-login",
    payload: { bot_id: "auto-csdn" },
    status: "paused",
    pause_version: 1,
    pause_detail: { kind: "browser_login", url: "https://mp.csdn.net/mp_blog/creation/editor", session_name: "csdn-net" },
  };
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json(csdnTask))
    .mockResolvedValueOnce(Response.json({ ...csdnTask, status: "queued" }));
  try {
    render(<ConnectionAuthorization taskId="csdn-legacy-login" />);
    expect(await screen.findByText("https://mp.csdn.net/mp_blog/creation/editor")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "打开本机浏览器登录窗口" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "账号密码登录" })).toBeNull();
    expect(screen.queryByLabelText("账号 / 邮箱 / 用户名")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "打开本机浏览器登录窗口" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    const [, postInit] = fetch.mock.calls[1]!;
    expect(JSON.parse(String(postInit?.body))).toEqual({
      pause_version: 1,
      mode: "window",
    });
  } finally {
    fetch.mockRestore();
  }
});

it("renders MCP and CLI priority callouts when pause_detail includes them", async () => {
  const liepinTask = {
    task_id: "liepin-mcp-login",
    payload: { bot_id: "analyst" },
    status: "paused",
    pause_version: 1,
    pause_detail: {
      kind: "browser_login",
      url: "https://www.liepin.com",
      session_name: "liepin-com",
      default_mode: "window",
      supports_credentials: false,
      mcp_info: { name: "猎聘求职 MCP", authorization_url: "https://www.liepin.com/mcp/auth" },
      cli_info: { binary: "gh", login_command: "gh auth login" },
    },
  };
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(liepinTask));
  try {
    render(<ConnectionAuthorization taskId="liepin-mcp-login" />);
    expect(await screen.findByText(/优先方式：官方 MCP 授权/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "前往官方 MCP 授权" })).toHaveAttribute("href", "https://www.liepin.com/mcp/auth");
    expect(screen.getByText("gh auth login")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "账号密码登录" })).toBeNull();
  } finally {
    fetch.mockRestore();
  }
});

describe("Theme state and <meta color-scheme> sync", () => {
  beforeEach(() => {
    localStorage.clear();
    let meta = document.querySelector('meta[name="color-scheme"]');
    if (!meta) {
      meta = document.createElement("meta");
      meta.setAttribute("name", "color-scheme");
      document.head.appendChild(meta);
    }
    meta.setAttribute("content", "light dark");
  });

  it("persists dark/light override and deletes key when reverted to system", () => {
    expect(readStoredTheme()).toBe("system");

    applyThemePreference("dark");
    expect(localStorage.getItem("color-scheme")).toBe("dark");
    expect(document.querySelector('meta[name="color-scheme"]')?.getAttribute("content")).toBe("dark");

    applyThemePreference("light");
    expect(localStorage.getItem("color-scheme")).toBe("light");
    expect(document.querySelector('meta[name="color-scheme"]')?.getAttribute("content")).toBe("light");

    applyThemePreference("system");
    expect(localStorage.getItem("color-scheme")).toBeNull();
    expect(document.querySelector('meta[name="color-scheme"]')?.getAttribute("content")).toBe("light dark");
  });
});

describe("ModalDialog accessibility & lifecycle", () => {
  it("opens via showModal(), resets returnValue on close, and invokes onClose once", () => {
    const onClose = vi.fn();
    render(
      <ModalDialog open={true} onClose={onClose} title="测试弹窗">
        <p>Body</p>
      </ModalDialog>,
    );
    const dialog = document.querySelector("dialog")!;
    expect(dialog).toHaveAttribute("open");
    expect(dialog).not.toHaveAttribute("role");
    expect(dialog).not.toHaveAttribute("aria-modal");

    dialog.returnValue = "confirm";
    fireEvent.click(screen.getByLabelText("关闭弹窗"));
    expect(dialog.returnValue).toBe("");
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe("BotAvatar & TaskCard", () => {
  it("renders accessible geometric glyph and active state dot", () => {
    const { container } = render(
      <BotAvatar profile={{ shape: "hex", color: "cyan", primary: true }} stateTone="running" label="Coder 头像" />,
    );
    expect(screen.getByRole("img", { name: "Coder 头像" })).toBeInTheDocument();
    expect(container.querySelector(".avatar-state-dot.running")).toBeInTheDocument();
  });

  it("renders relay hops and submits steer instruction through API client", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ task: {}, control: { steer_version: 1 } }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const task: TaskSummary = {
      task_id: "task-demo-1",
      payload: { kind: "coding", request: "Fix login check", repo: "/repo" },
      priority: 1,
      pool: "code",
      resource_key: "/repo",
      status: "running",
      result: null,
      error: null,
      pause_version: 0,
      pause_detail: null,
      approval: null,
      cancel_requested: false,
      control: { cancel_requested: false, steer_version: 0, steer_payload: null },
      pending_approval: null,
      relay: {
        task_id: "queue:task-demo-1",
        status: "paused",
        next_role: "reviewer",
        trace: [
          { number: 1, role: "coder", outcome: "candidate", summary: "Implemented check", artifact_ids: [], bot_version: 2 },
        ],
        summary: "Ready for review",
        base_commit: "abc",
        space_id: "repo-1",
        last_test_returncode: 0,
        approved_tree: null,
        approved_patch_id: null,
        steer_version: 0,
      },
    };
    const onUpdated = vi.fn().mockResolvedValue(undefined);
    render(
      <TaskCard
        task={task}
        selected={false}
        onSelect={vi.fn()}
        onUpdated={onUpdated}
        onError={vi.fn()}
      />,
    );
    expect(screen.getByText("Fix login check")).toBeInTheDocument();
    expect(screen.getByText("棒1")).toBeInTheDocument();

    fireEvent.click(screen.getByText("中途纠偏"));
    fireEvent.change(screen.getByLabelText("纠偏指令"), { target: { value: "Add empty string guard" } });
    fireEvent.click(screen.getByText("发送纠偏"));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/tasks/task-demo-1/steer");
    expect(onUpdated).toHaveBeenCalledTimes(1);

    vi.unstubAllGlobals();
  });

  it("raises typed ApiError on structured server failure", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(
        () => Promise.resolve(new Response(JSON.stringify({ error: "Conflict", code: "approval_required" }), { status: 409 })),
      ),
    );
    await expect(api.getHealth()).rejects.toMatchObject({ name: "ApiError", status: 409, code: "approval_required" });
    try {
      await api.getHealth();
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
    }
    vi.unstubAllGlobals();
  });
});

describe("AcpWorkspace official OAuth authorization, credential registration & inline binding", () => {
  it("inspects ACP authMethods, runs official OAuth flow without API key, issues credential, and binds all bots", async () => {
    const bots = [
      {
        bot_id: "analyst",
        name: "Analyst",
        direct_task_mode: "readonly" as const,
        duty: "Read-only Q&A",
        system_prompt: "Analyze",
        tools: [],
        effective_tools: [],
        permissions: [],
        lifecycle: "persistent" as const,
        status: "active" as const,
        version: 1,
        model_tier: null,
        routing_tier: "fast" as const,
        usage: { bot_id: "analyst", task_id: null, last_used: 0, cooling: "active" as const, pinned: false },
        ui_profile: { shape: "circle" as const, color: "emerald" as const, primary: true },
        active_tasks_count: 0,
        quarantined_import: null,
      },
      {
        bot_id: "researcher",
        name: "Researcher",
        direct_task_mode: "readonly" as const,
        duty: "Deep research",
        system_prompt: "Research",
        tools: [],
        effective_tools: [],
        permissions: [],
        lifecycle: "persistent" as const,
        status: "active" as const,
        version: 1,
        model_tier: null,
        routing_tier: "workhorse" as const,
        usage: { bot_id: "researcher", task_id: null, last_used: 0, cooling: "active" as const, pinned: false },
        ui_profile: { shape: "hex" as const, color: "cyan" as const, primary: false },
        active_tasks_count: 0,
        quarantined_import: null,
      },
    ];
    const discoveredProviders = [
      {
        provider_id: "agy",
        agent_id: "agy",
        name: "Antigravity / AGY ACP",
        description: "Antigravity CLI 官方 ACP 服务",
        detected: true,
        detection_mode: "wsl_interop" as const,
        recommended_command: ["/mnt/c/Users/fdl/AppData/Local/agy/bin/agy.exe", "acp"],
        api_key_env: "GEMINI_API_KEY",
        auth_hint: "官方 Google ACP OAuth 授权",
        recommended_policy: "allow_all" as const,
        install_hint: "agy acp",
      },
    ];
    const initial = {
      configured: false,
      default_agent: null,
      coder_tool: "codex" as const,
      coder_acp_agent: null,
      coder_overridden_by_env: false,
      reviewer_tool: "codex" as const,
      reviewer_acp_agent: null,
      reviewer_overridden_by_env: false,
      global_binding: { enabled: false, agent_id: null, effective_agent_id: null, overridden_by_env: false },
      bot_bindings: {
        analyst: {
          mode: "inherit" as const,
          agent_id: null,
          effective_engine: "direct" as const,
          effective_agent_id: null,
          source: "default" as const,
          overridden_by_env: false,
        },
        researcher: {
          mode: "inherit" as const,
          agent_id: null,
          effective_engine: "direct" as const,
          effective_agent_id: null,
          source: "default" as const,
          overridden_by_env: false,
        },
      },
      agents: [],
      error: null,
    };
    const inspectResult = {
      agent_id: "agy",
      resolved_command: ["/mnt/c/Users/fdl/AppData/Local/agy/bin/agy.exe", "acp"],
      executable_ok: true,
      handshake_ok: true,
      authenticated: false,
      auth_required: true,
      agent_name: "Antigravity ACP Server",
      agent_version: "1.5.9",
      load_session: true,
      supports_logout: true,
      auth_methods: [
        {
          id: "oauth-personal",
          name: "Log in with Google",
          description: "Log in with your Google account",
          kind: "agent" as const,
          args: [],
          has_env: false,
          is_api_key: false,
          recommended: false,
        },
        {
          id: "gemini-api-key",
          name: "Gemini API key",
          description: "Use an API key with Gemini Developer API",
          kind: "agent" as const,
          args: [],
          has_env: false,
          is_api_key: true,
          recommended: false,
        },
        {
          id: "terminal-login",
          name: "Log in from the terminal",
          description: "Paste callback URL from browser",
          kind: "terminal" as const,
          args: ["--login"],
          has_env: false,
          is_api_key: false,
          recommended: true,
        },
      ],
      recommended_method_id: "terminal-login",
      detail: "Authentication required",
    };
    const grant = {
      credential_id: "acpcred_deadbeef12345678",
      auth_method_id: "terminal-login",
      auth_method_name: "Log in from the terminal",
      agent_name: "Antigravity ACP Server",
      agent_version: "1.5.9",
      authorized_at: "2026-11-22T08:00:00Z",
      verified_at: "2026-11-22T08:00:05Z",
      fingerprint: "abcdef0123456789",
      status: "authorized" as const,
    };
    const authorizedStatus = {
      ...initial,
      configured: true,
      default_agent: "agy",
      coder_tool: "acp" as const,
      coder_acp_agent: "agy",
      reviewer_tool: "acp" as const,
      reviewer_acp_agent: "agy",
      global_binding: { enabled: true, agent_id: "agy", effective_agent_id: "agy", overridden_by_env: false },
      bot_bindings: {
        analyst: {
          mode: "inherit" as const,
          agent_id: null,
          effective_engine: "acp" as const,
          effective_agent_id: "agy",
          source: "global" as const,
          overridden_by_env: false,
        },
        researcher: {
          mode: "inherit" as const,
          agent_id: null,
          effective_engine: "acp" as const,
          effective_agent_id: "agy",
          source: "global" as const,
          overridden_by_env: false,
        },
      },
      agents: [
        {
          agent_id: "agy",
          name: "Antigravity / AGY ACP",
          executable: "agy.exe",
          auth_method: null,
          mode: null,
          model: null,
          permission_policy: "allow_all" as const,
          timeout_seconds: 600,
          available: true,
          source: "ui" as const,
          editable: true,
          command_argv: ["/mnt/c/Users/fdl/AppData/Local/agy/bin/agy.exe", "acp"],
          env_keys: [],
          passthrough_env: [],
          authorization: grant,
          authorized: true,
          has_broken_env: false,
        },
      ],
    };
    const waitingSession = {
      session_id: "authsess-1",
      agent_id: "agy",
      agent_name: "Antigravity / AGY ACP",
      method_id: "terminal-login",
      method_name: "Log in from the terminal",
      method_kind: "terminal" as const,
      state: "awaiting_input" as const,
      auth_url: "https://accounts.google.com/o/oauth2/auth?state=xyz",
      awaiting_input: true,
      input_prompt: "Paste authorization code",
      logs: ["Open this link in a browser"],
      error: null,
      grant: null,
      bind_scope: "all" as const,
      created_at: "2026-11-22T08:00:00Z",
      updated_at: "2026-11-22T08:00:01Z",
    };
    const completedSession = {
      ...waitingSession,
      state: "completed" as const,
      awaiting_input: false,
      grant,
      status: authorizedStatus,
    };
    const afterInlineSwitch = {
      ...authorizedStatus,
      bot_bindings: {
        ...authorizedStatus.bot_bindings,
        analyst: {
          mode: "direct" as const,
          agent_id: null,
          effective_engine: "direct" as const,
          effective_agent_id: null,
          source: "bot" as const,
          overridden_by_env: false,
        },
      },
    };
    const probeOk = {
      agent_id: "agy",
      ok: true,
      executable: "agy.exe",
      detail: null,
      handshake_checked: true,
      agent_name: "Antigravity ACP Server",
      agent_version: "1.5.9",
      reason_code: "ok" as const,
      authenticated: true,
      auth_required: false,
      auth_methods: [],
    };

    const fetchMock = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/api/v1/acp/discover") {
        return Promise.resolve(new Response(JSON.stringify({ providers: discoveredProviders }), { status: 200 }));
      }
      if (url === "/api/v1/acp/agents" && (!init?.method || init.method === "GET")) {
        return Promise.resolve(new Response(JSON.stringify(initial), { status: 200 }));
      }
      if (url === "/api/v1/acp/inspect" && init?.method === "POST") {
        return Promise.resolve(new Response(JSON.stringify(inspectResult), { status: 200 }));
      }
      if (url === "/api/v1/acp/auth/sessions" && init?.method === "POST") {
        return Promise.resolve(new Response(JSON.stringify(waitingSession), { status: 200 }));
      }
      if (url === "/api/v1/acp/auth/sessions/authsess-1/input" && init?.method === "POST") {
        return Promise.resolve(new Response(JSON.stringify(completedSession), { status: 200 }));
      }
      if (url === "/api/v1/acp/auth/sessions/authsess-1") {
        return Promise.resolve(new Response(JSON.stringify(waitingSession), { status: 200 }));
      }
      if (url === "/api/v1/acp/bindings" && init?.method === "PUT") {
        return Promise.resolve(new Response(JSON.stringify(afterInlineSwitch), { status: 200 }));
      }
      if (url === "/api/v1/acp/agents/agy/probe" && init?.method === "POST") {
        return Promise.resolve(new Response(JSON.stringify(probeOk), { status: 200 }));
      }
      return Promise.resolve(new Response("{}", { status: 404 }));
    });
    vi.stubGlobal("fetch", fetchMock);

    const onChanged = vi.fn().mockResolvedValue(undefined);
    render(<AcpWorkspace bots={bots} initialStatus={initial} onChanged={onChanged} onError={vi.fn()} />);

    await waitFor(() => expect(screen.getByText("WSL 已检测到")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: /Antigravity \/ AGY ACP/ }));
    await waitFor(() => expect(screen.getByText(/Antigravity ACP Server v1.5.9/)).toBeInTheDocument());

    // Primary UI shows official OAuth methods and does not surface API key cards.
    expect(screen.getByText("Log in from the terminal")).toBeInTheDocument();
    expect(screen.queryByText("Gemini API key")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "开始官方授权并自动注册凭证" }));
    await waitFor(() => expect(screen.getByRole("link", { name: /打开官方授权页面/ })).toBeInTheDocument());
    expect(screen.getByRole("link", { name: /打开官方授权页面/ })).toHaveAttribute(
      "href",
      "https://accounts.google.com/o/oauth2/auth?state=xyz",
    );

    fireEvent.change(screen.getByLabelText("授权回调地址或授权码"), { target: { value: "auth-code-xyz" } });
    fireEvent.click(screen.getByRole("button", { name: "提交授权并自动注册给全部 Bot" }));

    await waitFor(() => expect(screen.getByText(/已统一使用 @agy/)).toBeInTheDocument());
    expect(screen.getByText(`凭证 ${grant.credential_id}`)).toBeInTheDocument();
    expect(screen.getAllByText("acp:agy").length).toBeGreaterThanOrEqual(2);

    fireEvent.change(screen.getByLabelText("analyst 快捷绑定"), { target: { value: "direct" } });
    await waitFor(() => expect(screen.getByText("已将 @analyst 切换为 direct。")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "验证连接" }));
    await waitFor(() => expect(screen.getByText(/连接验证通过：ACP 会话已就绪/)).toBeInTheDocument());

    vi.unstubAllGlobals();
  });

  it("offers one-click authorize & auto-register directly on legacy un-authorized agent cards", async () => {
    const bots = [
      {
        bot_id: "analyst",
        name: "Analyst",
        direct_task_mode: "readonly" as const,
        duty: "Read-only Q&A",
        system_prompt: "Analyze",
        tools: [],
        effective_tools: [],
        permissions: [],
        lifecycle: "persistent" as const,
        status: "active" as const,
        version: 1,
        model_tier: null,
        routing_tier: "fast" as const,
        usage: { bot_id: "analyst", task_id: null, last_used: 0, cooling: "active" as const, pinned: false },
        ui_profile: { shape: "circle" as const, color: "emerald" as const, primary: true },
        active_tasks_count: 0,
        quarantined_import: null,
      },
    ];
    const brokenStatus = {
      configured: true,
      default_agent: "agy",
      coder_tool: "acp" as const,
      coder_acp_agent: "agy",
      coder_overridden_by_env: false,
      reviewer_tool: "acp" as const,
      reviewer_acp_agent: "agy",
      reviewer_overridden_by_env: false,
      global_binding: { enabled: true, agent_id: "agy", effective_agent_id: "agy", overridden_by_env: false },
      bot_bindings: {
        analyst: {
          mode: "inherit" as const,
          agent_id: null,
          effective_engine: "acp" as const,
          effective_agent_id: "agy",
          source: "global" as const,
          overridden_by_env: false,
        },
      },
      agents: [
        {
          agent_id: "agy",
          name: "Antigravity / Gemini ACP",
          executable: "agy",
          auth_method: null,
          mode: null,
          model: null,
          permission_policy: "allow_all" as const,
          timeout_seconds: 600,
          available: false,
          source: "ui" as const,
          editable: true,
          command_argv: ["agy", "acp"],
          env_keys: ["GEMINI_API_KEY"],
          passthrough_env: [],
          authorization: null,
          authorized: false,
          has_broken_env: true,
        },
      ],
      error: null,
    };
    const grant = {
      credential_id: "acpcred_1122334455667788",
      auth_method_id: "local-session",
      auth_method_name: "本机官方登录态",
      agent_name: "Antigravity ACP Server",
      agent_version: "1.5.9",
      authorized_at: "2026-11-22T08:05:00Z",
      verified_at: "2026-11-22T08:05:01Z",
      fingerprint: "1122334455667788",
      status: "authorized" as const,
    };
    const fixedStatus = {
      ...brokenStatus,
      agents: [
        {
          ...brokenStatus.agents[0],
          available: true,
          env_keys: [],
          command_argv: ["/mnt/c/Users/fdl/AppData/Local/agy/bin/agy.exe", "acp"],
          authorization: grant,
          authorized: true,
          has_broken_env: false,
        },
      ],
    };

    const fetchMock = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/api/v1/acp/discover") {
        return Promise.resolve(new Response(JSON.stringify({ providers: [] }), { status: 200 }));
      }
      if (url === "/api/v1/acp/agents" && (!init?.method || init.method === "GET")) {
        return Promise.resolve(new Response(JSON.stringify(brokenStatus), { status: 200 }));
      }
      if (url === "/api/v1/acp/inspect" && init?.method === "POST") {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              agent_id: "agy",
              resolved_command: ["/mnt/c/Users/fdl/AppData/Local/agy/bin/agy.exe", "acp"],
              executable_ok: true,
              handshake_ok: true,
              authenticated: true,
              auth_required: false,
              agent_name: "Antigravity ACP Server",
              agent_version: "1.5.9",
              load_session: true,
              supports_logout: true,
              auth_methods: [],
              recommended_method_id: null,
              detail: null,
            }),
            { status: 200 },
          ),
        );
      }
      if (url === "/api/v1/acp/auth/sessions" && init?.method === "POST") {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              session_id: "fast-1",
              agent_id: "agy",
              agent_name: "Antigravity ACP Server",
              method_id: "local-session",
              method_name: "本机官方登录态",
              method_kind: "local",
              state: "completed",
              auth_url: null,
              awaiting_input: false,
              input_prompt: null,
              logs: [],
              error: null,
              grant,
              bind_scope: "all",
              created_at: "2026-11-22T08:05:00Z",
              updated_at: "2026-11-22T08:05:01Z",
              status: fixedStatus,
            }),
            { status: 200 },
          ),
        );
      }
      return Promise.resolve(new Response("{}", { status: 404 }));
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<AcpWorkspace bots={bots} initialStatus={brokenStatus} onChanged={vi.fn()} onError={vi.fn()} />);

    expect(screen.getByText("待授权")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /立即授权并自动注册给全部 Bot/ }));

    await waitFor(() => expect(screen.getByText("已授权 · 凭证已注册")).toBeInTheDocument());
    expect(screen.getByText(`凭证 ${grant.credential_id}`)).toBeInTheDocument();

    vi.unstubAllGlobals();
  });
});
