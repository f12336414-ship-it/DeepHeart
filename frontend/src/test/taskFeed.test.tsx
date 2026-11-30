import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api/client";
import type { TaskSummary } from "../api/types";
import { useConsoleState } from "../state/useConsoleState";
import { useTaskFeed } from "../state/useTaskFeed";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("clears the previous bot's inspector immediately and restores the chosen history view after remount", async () => {
  let releaseSecond!: () => void;
  const waitForSecond = new Promise<void>(resolve => { releaseSecond = resolve; });
  vi.stubGlobal("EventSource", class extends EventTarget { close() {} });
  vi.stubGlobal("fetch", async (path: string) => {
    if (path === "/api/v1/bots/first") return Response.json({ bot_id: "first" });
    if (path === "/api/v1/bots/second") {
      await waitForSecond;
      return Response.json({ bot_id: "second" });
    }
    if (path.startsWith("/api/v1/events?")) return Response.json({ events: [], next_cursor: 0 });
    if (path === "/api/v1/health") return Response.json({ queue_summary: { approvals: 0 } });
    return Response.json([]);
  });
  const first = renderHook(() => useConsoleState());
  try {
    await waitFor(() => expect(first.result.current.loading).toBe(false));
    await act(() => first.result.current.selectBot("first"));
    expect(first.result.current.botDetail?.bot_id).toBe("first");
    act(() => { void first.result.current.selectBot("second"); });
    expect(first.result.current.botDetail).toBeNull();
    releaseSecond();
    await waitFor(() => expect(first.result.current.botDetail?.bot_id).toBe("second"));
    expect(new URLSearchParams(location.search).get("bot")).toBe("second");
    act(() => first.result.current.setFocused("second-conversation"));
    act(() => first.result.current.setFocused(null));
    first.unmount();
    const restored = renderHook(() => useConsoleState());
    await act(() => restored.result.current.selectBot("second"));
    expect(restored.result.current.focused).toBeNull();
    expect(sessionStorage.getItem("deepheart.dialog.bot.second")).toBe("second-conversation");
    restored.unmount();
  } finally {
    releaseSecond();
    sessionStorage.clear();
    window.history.replaceState(null, "", "/");
  }
});

it("loads the new bot while the old bot is offline and discards its late response", async () => {
  let finishOld!: (tasks: TaskSummary[]) => void;
  const load = vi.spyOn(api, "listTasks")
    .mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve; }))
    .mockResolvedValueOnce([]);
  const { result, rerender } = renderHook(({ filter }) => useTaskFeed(filter), {
    initialProps: { filter: { bot_id: "first" } },
  });
  const oldPage = result.current.read("first");
  await waitFor(() => expect(load).toHaveBeenCalledOnce());
  rerender({ filter: { bot_id: "second" } });
  const newPage = result.current.read("first");
  try {
    await waitFor(() => expect(load).toHaveBeenCalledWith(expect.objectContaining({ bot_id: "second" })));
    await act(async () => { await newPage; });
  } finally {
    finishOld([]);
    await act(async () => { await oldPage; });
  }
  expect(result.current.tasks).toEqual([]);
});

it("retries a missed card refresh after the final event without reloading the dashboard", async () => {
  let stream: EventTarget;
  vi.stubGlobal("EventSource", class extends EventTarget {
    constructor() { super(); stream = this; }
    close() {}
  });
  const task: TaskSummary = { task_id: "last", payload: {}, priority: 1, pool: "light", resource_key: null,
    status: "completed", result: {}, error: null, pause_version: 0, pause_detail: null, approval: null,
    cancel_requested: false, control: { cancel_requested: false, steer_version: 0, steer_payload: null },
    pending_approval: null, relay: null };
  const health = vi.spyOn(api, "getHealth").mockResolvedValue({ status: "ok", state_dir: "test", platform: "linux",
    preflight: { ok: true, bubblewrap: "", cgroup: null, detail: null }, models_configured: false, models: [],
    queue_summary: { total: 0, by_status: {}, by_pool: {}, latest_cursor: 0, approvals: 0, workers: {} },
    known_spaces: [], avatar_options: { shapes: [], colors: [] } });
  vi.spyOn(api, "listBots").mockResolvedValue([]);
  vi.spyOn(api, "listEvents").mockResolvedValue({ events: [], next_cursor: 0 });
  const reads = vi.spyOn(api, "listTasks").mockResolvedValueOnce([])
    .mockRejectedValueOnce(new Error("temporary offline")).mockResolvedValueOnce([task]);
  const { result, unmount } = renderHook(() => useConsoleState());
  await waitFor(() => expect(stream).toBeDefined());
  act(() => { stream.dispatchEvent(new MessageEvent("task_event", {
    data: JSON.stringify({ cursor: 1, task_id: "last", kind: "status_changed", body: {}, recorded_at: "" }),
  })); });
  await waitFor(() => expect(result.current.tasks[0]?.status).toBe("completed"), { timeout: 3000 });
  expect(result.current.error).toBeNull();
  expect(reads.mock.calls.slice(1).map(([q]) => q?.ids)).toEqual([["last"], ["last"]]);
  expect(health).toHaveBeenCalledTimes(1);
  unmount();
});
