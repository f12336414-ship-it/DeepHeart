import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import type { BotDetail, BotSummary, HealthInfo, TaskDetail, TaskEvent } from "../api/types";
import { useTaskFeed } from "./useTaskFeed";

export type CenterView =
  | { kind: "all" }
  | { kind: "office" }
  | { kind: "approvals" }
  | { kind: "memory" }
  | { kind: "acp" }
  | { kind: "capabilities" }
  | { kind: "bot"; botId: string };

export type InspectorTab = "events" | "artifacts" | "bot";
export type LiveConnectionState = "connecting" | "live" | "reconnecting";

export function useConsoleState() {
  const [health, setHealth] = useState<HealthInfo | null>(null);
  const [bots, setBots] = useState<BotSummary[]>([]);
  const [botDetail, setBotDetail] = useState<BotDetail | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [selectedTaskDetail, setSelectedTaskDetail] = useState<TaskDetail | null>(null);
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [liveState, setLiveState] = useState<LiveConnectionState>("connecting");
  const [centerView, updateCenterView] = useState<CenterView>({ kind: "all" });
  const scope = centerView.kind === "bot" ? "bot." + centerView.botId : "team";
  const [dialogs, setDialogs] = useState<Record<string, string | null>>({});
  const focused = scope in dialogs ? dialogs[scope] : sessionStorage.getItem("deepheart.timeline." + scope)
    ? null : sessionStorage.getItem("deepheart.dialog." + scope);
  const bot = centerView.kind === "bot" ? centerView.botId : undefined;
  const approvals = centerView.kind === "approvals";
  const filter = useMemo(() => approvals ? { status: "paused" } : focused ? { dialog_id: focused } : { bot_id: bot },
    [approvals, focused, bot]);
  const { tasks, hasMore, read } = useTaskFeed(filter);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("events");
  const [inspectorOpen, setInspectorOpen] = useState<boolean>(true);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const selectedTaskRef = useRef<string | null>(null);
  selectedTaskRef.current = selectedTaskId;
  const centerViewRef = useRef<CenterView>(centerView);
  centerViewRef.current = centerView;
  const lastCursorRef = useRef<number>(0);

  const clearSelectedTask = useCallback(() => {
    selectedTaskRef.current = null;
    setSelectedTaskId(null);
    setSelectedTaskDetail(null);
  }, []);

  const setCenterView = useCallback((view: CenterView) => {
    const previous = centerViewRef.current;
    if (previous.kind !== view.kind || (view.kind === "bot" && previous.kind === "bot" && previous.botId !== view.botId)) {
      clearSelectedTask();
      setBotDetail(null);
    }
    const url = new URL(window.location.href);
    url.searchParams.delete("bot");
    url.searchParams.delete("view");
    if (view.kind === "bot") url.searchParams.set("bot", view.botId);
    else if (view.kind !== "all") url.searchParams.set("view", view.kind);
    if (url.href !== window.location.href) window.history.replaceState(window.history.state, "", url);
    centerViewRef.current = view;
    updateCenterView(view);
  }, [clearSelectedTask]);

  const setFocused = (id: string | null) => {
    if (id) {
      sessionStorage.setItem("deepheart.dialog." + scope, id);
      sessionStorage.removeItem("deepheart.timeline." + scope);
    } else {
      sessionStorage.setItem("deepheart.timeline." + scope, "1");
    }
    if (focused !== id) clearSelectedTask();
    setDialogs(prev => ({ ...prev, [scope]: id }));
  };

  const refreshCore = useCallback(async () => {
    const [nextHealth, nextBots, nextTasks] = await Promise.all([
      api.getHealth(),
      api.listBots(),
      read("first"),
    ]);
    setHealth(nextHealth);
    setBots(nextBots);

    const activeTask = selectedTaskRef.current;
    if (activeTask && nextTasks.some((t) => t.task_id === activeTask)) {
      const detail = await api.getTask(activeTask);
      if (selectedTaskRef.current === activeTask) setSelectedTaskDetail(detail);
    } else if (nextTasks.length > 0 && !activeTask) {
      setSelectedTaskId(nextTasks[0].task_id);
      selectedTaskRef.current = nextTasks[0].task_id;
      const detail = await api.getTask(nextTasks[0].task_id);
      if (selectedTaskRef.current === detail.task_id) setSelectedTaskDetail(detail);
    }

    const view = centerViewRef.current;
    if (view.kind === "bot") {
      try {
        const detail = await api.getBot(view.botId);
        if (centerViewRef.current === view) setBotDetail(detail);
      } catch {
        if (centerViewRef.current === view) setBotDetail(null);
      }
    }
  }, [read]);

  const selectTask = useCallback(async (taskId: string, openTab?: InspectorTab) => {
    if (selectedTaskRef.current !== taskId) setSelectedTaskDetail(null);
    selectedTaskRef.current = taskId;
    setSelectedTaskId(taskId);
    if (openTab) {
      setInspectorTab(openTab);
      setInspectorOpen(true);
    }
    try {
      const detail = await api.getTask(taskId);
      if (selectedTaskRef.current === taskId) setSelectedTaskDetail(detail);
    } catch (err) {
      if (selectedTaskRef.current === taskId) setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const selectBot = useCallback(async (botId: string, openInspectorTab = false) => {
    const view = { kind: "bot" as const, botId };
    setCenterView(view);
    if (openInspectorTab) {
      setInspectorTab("bot");
      setInspectorOpen(true);
    }
    try {
      const detail = await api.getBot(botId);
      if (centerViewRef.current === view) setBotDetail(detail);
    } catch (err) {
      if (centerViewRef.current === view) setError(err instanceof Error ? err.message : String(err));
    }
  }, [setCenterView]);

  // Initial load
  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const initialEvents = await api.listEvents({ recent: true, limit: 150 });
        if (!active) return;
        setEvents(initialEvents.events);
        lastCursorRef.current = initialEvents.next_cursor;
        await refreshCore();
        setError(null);
      } catch (err) {
        if (!active) return;
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (active) setLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, [refreshCore]);

  const previousFilter = useRef(filter);
  useEffect(() => {
    if (previousFilter.current !== filter) {
      previousFilter.current = filter;
      void read("first").catch(err => setError(String(err)));
    }
  }, [filter, read]);

  // Live SSE event stream
  useEffect(() => {
    if (loading) return;
    let closed = false;
    let source: EventSource | null = null;
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;

    const changed = new Set<string>();
    let refreshing = false;
    let retryDelay = 600;
    let refreshError: string | undefined;
    const flush = async () => {
      refreshTimer = undefined;
      if (refreshing || closed) return;
      refreshing = true;
      try {
        while (changed.size && !closed) {
          const ids = Array.from(changed).slice(0, 50);
          ids.forEach(id => changed.delete(id));
          try {
            await read("events", ids);
            const selected = selectedTaskRef.current;
            if (selected && ids.includes(selected)) {
              const detail = await api.getTask(selected);
              if (!closed && selectedTaskRef.current === selected) setSelectedTaskDetail(detail);
            }
            retryDelay = 600;
          } catch (err) {
            ids.forEach(id => changed.add(id));
            throw err;
          }
        }
        if (!closed && refreshError !== undefined) {
          const recovered = refreshError;
          refreshError = undefined;
          setError(previous => previous === recovered ? null : previous);
        }
      } catch (err) {
        if (!closed) {
          refreshError = String(err);
          setError(refreshError);
          refreshTimer = setTimeout(() => void flush(), retryDelay);
          retryDelay = Math.min(15000, retryDelay * 2);
        }
      } finally {
        refreshing = false;
      }
    };

    const connect = () => {
      if (closed) return;
      setLiveState("connecting");
      source = new EventSource(`/api/v1/events/stream?after=${lastCursorRef.current}`);
      source.onopen = () => {
        if (!closed) setLiveState("live");
      };
      source.addEventListener("task_event", (msg) => {
        if (closed) return;
        setLiveState("live");
        try {
          const ev = JSON.parse((msg as MessageEvent).data) as TaskEvent;
          if (ev.cursor <= lastCursorRef.current) return;
          lastCursorRef.current = Math.max(lastCursorRef.current, ev.cursor);
          setEvents((prev) => {
            if (prev.some((item) => item.cursor === ev.cursor)) return prev;
            const combined = [...prev, ev];
            return combined.length > 300 ? combined.slice(-300) : combined;
          });
          changed.add(ev.task_id);
          if (!refreshTimer && !refreshing) refreshTimer = setTimeout(() => void flush(), 180);
        } catch {
          // Ignore malformed event line cleanly.
        }
      });
      source.onerror = () => {
        if (!closed) setLiveState("reconnecting");
      };
    };

    connect();
    const healthTimer = setInterval(() => {
      void Promise.all([api.getHealth(), api.listBots()]).then(([info, list]) => {
        if (!closed) { setHealth(info); setBots(list); }
      }).catch(err => { if (!closed) setError(String(err)); });
    }, 15000);
    return () => {
      closed = true;
      clearTimeout(refreshTimer);
      clearInterval(healthTimer);
      source?.close();
    };
  }, [read, loading]);

  const approvalCount = health?.queue_summary.approvals ?? 0;

  return {
    health,
    bots,
    botDetail,
    tasks,
    selectedTaskId,
    selectedTaskDetail,
    events,
    liveState,
    centerView,
    setCenterView,
    inspectorTab,
    setInspectorTab,
    inspectorOpen,
    setInspectorOpen,
    loading,
    error,
    setError,
    approvalCount,
    focused, hasMore,
    setFocused,
    loadMore: () => read("older").catch(err => setError(String(err))),
    refreshCore,
    selectTask,
    selectBot,
  };
}
