import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "../App";
import type { CapabilityEntry, CapabilityInventory, TaskSummary } from "../api/types";
import { ApprovalCard } from "../components/ApprovalCard";
import { CapabilityWorkspace } from "../components/CapabilityWorkspace";

const qqBinding = "a".repeat(64);
const target = { bot_id: "recruiter", binding: qqBinding, channel: "qq" as const };
const entry: CapabilityEntry = {
  id: "mcp-liepin", kind: "mcp", name: "猎聘求职 MCP", provider: "liepin",
  source: "https://www.liepin.com/mcp/auth", version: "b".repeat(64), generation: 2, permission: "读取简历，写入逐次确认",
  status: "discovered", runtime: "远程 MCP（HTTPS）", tools: ["my-resume", "user-search-job"], grants: [],
};
const skill: CapabilityEntry = {
  id: "skill/doc", kind: "skill", name: "doc-coauthoring", provider: "本地技能目录", source: "本地已审核文档",
  version: "c".repeat(64), generation: 0, permission: "读取 SKILL.md", status: "registered", runtime: "只读沙箱", tools: [], grants: [],
};
const inventory = (entries: CapabilityEntry[]): CapabilityInventory => ({
  entries, sources: [{ id: "liepin", name: "猎聘求职", kind: "mcp" }],
  targets: [target, { ...target, binding: "web:browser-owner", channel: "web" },
    { ...target, binding: "local", channel: "local" }],
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("opens the registry from the main sidebar and manages an exact version for one bot and chat", async () => {
  vi.stubGlobal("EventSource", class extends EventTarget { close() {} });
  let current = inventory([skill]);
  const mutations: [string, Record<string, unknown>][] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.startsWith("/api/v1/capabilities")) {
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        mutations.push([url, body]);
        if (url.endsWith("/discover")) current = inventory([entry, skill]);
        if (url.endsWith("/state")) current = inventory([{ ...current.entries[0], generation: body.generation + 1, status: body.status }, skill]);
        if (url.endsWith("/grants")) current = inventory([{ ...current.entries[0], generation: body.generation + 1,
          grants: body.enabled ? [{ bot_id: body.bot_id, binding: body.binding }] : [] }, skill]);
      }
      return Response.json(current);
    }
    if (url === "/api/v1/health") return Response.json({
      preflight: { ok: true, detail: "" }, models: [], acp: null, queue_summary: { total: 0 }, state_dir: "/state",
    });
    if (url === "/api/v1/bots" || url === "/api/v1/tasks") return Response.json([]);
    if (url.startsWith("/api/v1/events")) return Response.json({ events: [], next_cursor: 0 });
    throw Error("Unexpected request " + url);
  }));

  render(<App />);
  fireEvent.click(screen.getByRole("button", { name: "技能与 MCP" }));
  expect(screen.getByRole("heading", { name: "技能与 MCP 注册中心" })).toBeInTheDocument();
  expect(await screen.findByRole("article", { name: "doc-coauthoring" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "派发任务" })).toBeNull();
  fireEvent.change(screen.getByLabelText("服务或技能标识"), { target: { value: "liepin" } });
  fireEvent.click(screen.getByRole("button", { name: "查找可登记版本" }));
  const item = within(await screen.findByRole("article", { name: entry.name }));
  expect(item.getByText("待登记")).toBeInTheDocument();
  expect(item.getByRole("link", { name: entry.source })).toHaveAttribute("href", entry.source);
  expect(item.queryByText(/Bot 使用授权/)).toBeNull();
  fireEvent.click(item.getByRole("button", { name: "登记此版本" }));
  fireEvent.click(await item.findByText("Bot 使用授权（0）"));
  const assign = item.getByRole("button", { name: "授予使用权" });
  expect(assign).toBeDisabled();
  fireEvent.change(item.getByLabelText("使用此版本的 Bot"), { target: { value: "recruiter" } });
  const scope = item.getByLabelText("使用范围");
  expect(within(scope).getByText("当前网页用户")).toBeInTheDocument();
  expect(within(scope).getByText("本机命令行")).toBeInTheDocument();
  expect(within(scope).getByText("QQ 私聊 · aaaaaa")).toBeInTheDocument();
  fireEvent.change(scope, { target: { value: qqBinding } });
  fireEvent.click(assign);
  const revoke = await item.findByRole("button", { name: "撤销 recruiter · QQ 私聊 · aaaaaa 的授权" });
  expect(item.queryByText(qqBinding)).toBeNull();
  fireEvent.click(revoke);
  await waitFor(() => expect(item.queryByRole("button", { name: /撤销/ })).toBeNull());
  fireEvent.click(item.getByRole("button", { name: "停用" }));
  expect(await item.findByText("已停用")).toBeInTheDocument();
  fireEvent.click(item.getByRole("button", { name: "重新启用" }));
  expect(await item.findByText("已登记")).toBeInTheDocument();
  expect(mutations).toEqual([
    ["/api/v1/capabilities/discover", { service: "liepin", requires: "read" }],
    ["/api/v1/capabilities/mcp-liepin/state", { version: entry.version, generation: 2, status: "registered" }],
    ["/api/v1/capabilities/mcp-liepin/grants", { version: entry.version, generation: 3, bot_id: "recruiter", binding: qqBinding, enabled: true }],
    ["/api/v1/capabilities/mcp-liepin/grants", { version: entry.version, generation: 4, bot_id: "recruiter", binding: qqBinding, enabled: false }],
    ["/api/v1/capabilities/mcp-liepin/state", { version: entry.version, generation: 5, status: "disabled" }],
    ["/api/v1/capabilities/mcp-liepin/state", { version: entry.version, generation: 6, status: "registered" }],
  ]);
});

it("displays a skill's platform and dependencies only when declared by the registry", async () => {
  const desktopSkill: CapabilityEntry = { ...skill, id: "resume-import", name: "resume-import",
    runtime: "仅限已配对的 Windows 桌面", dependencies: ["猎聘官方 MCP", "Windows UI Automation"] };
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(inventory([
    desktopSkill, { ...skill, dependencies: [] }, entry,
  ])));
  render(<CapabilityWorkspace bots={[]} />);
  const desktop = within(await screen.findByRole("article", { name: desktopSkill.name }));
  expect(desktop.getByText("仅限已配对的 Windows 桌面")).toBeInTheDocument();
  expect(desktop.getByText("所需能力")).toBeInTheDocument();
  expect(desktop.getByText("猎聘官方 MCP、Windows UI Automation")).toBeInTheDocument();
  for (const name of [skill.name, entry.name]) {
    expect(within(screen.getByRole("article", { name })).queryByText("所需能力")).toBeNull();
  }
});

it("shows a rejected stale registration and reloads the current version without granting anything", async () => {
  const changed = { ...entry, version: "d".repeat(64) };
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json(inventory([entry])))
    .mockResolvedValueOnce(Response.json({ error: "版本已变化" }, { status: 409 }))
    .mockResolvedValueOnce(Response.json(inventory([changed])));
  render(<CapabilityWorkspace bots={[]} />);
  fireEvent.click(await screen.findByRole("button", { name: "登记此版本" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("版本已变化");
  expect(await screen.findByText(changed.version)).toBeInTheDocument();
  expect(screen.queryByText(/Bot 使用授权/)).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("offers one-time or reusable permission only on registry approvals and sends the selected scope", async () => {
  const base: TaskSummary = {
    task_id: "cap-approve", payload: {}, status: "paused", pause_version: 3,
    pause_detail: { kind: "approval_required" }, priority: 1, pool: "light", resource_key: null,
    result: null, error: null, approval: null, cancel_requested: false, pending_approval: null, relay: null,
    control: { cancel_requested: false, steer_version: 0, steer_payload: null },
  };
  const task = (kind: string, registry = true): TaskSummary => ({ ...base, pending_approval: {
    task_id: base.task_id, pause_version: 3, action_sha256: "approved-hash",
    action: { kind, ...(registry ? { registry: { version: entry.version } } : {}) },
  } });
  const approve = vi.spyOn(globalThis, "fetch").mockImplementation(async () => Response.json({}));
  const props = { onUpdated: vi.fn().mockResolvedValue(undefined), onError: vi.fn() };
  const { rerender } = render(<ApprovalCard task={task("enable_capability")} {...props} />);
  expect(screen.getByRole("button", { name: "登记并以后允许" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "仅本次" }));
  await waitFor(() => expect(props.onUpdated).toHaveBeenCalledTimes(1));
  const action = { pause_version: 3, action_sha256: "approved-hash" };
  expect(JSON.parse(String(approve.mock.calls[0][1]?.body))).toEqual({ ...action, use_once: true });
  rerender(<ApprovalCard task={task("grant_capability")} {...props} />);
  fireEvent.click(screen.getByRole("button", { name: "以后允许" }));
  await waitFor(() => expect(props.onUpdated).toHaveBeenCalledTimes(2));
  expect(JSON.parse(String(approve.mock.calls[1][1]?.body))).toEqual(action);
  rerender(<ApprovalCard task={task("enable_capability", false)} {...props} />);
  expect(screen.getByRole("button", { name: "确认安装" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "仅本次" })).toBeNull();
  rerender(<ApprovalCard task={task("call_capability")} {...props} />);
  expect(screen.getByRole("button", { name: "确认执行" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "仅本次" })).toBeNull();
});
