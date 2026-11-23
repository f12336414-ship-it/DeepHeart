import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import type { BotDetail, BotSummary, HealthInfo, TaskDetail, TaskEvent, TaskSummary } from "../api/types";

export type CenterView =
  | { kind: "all" }
  | { kind: "approvals" }
  | { kind: "memory" }
  | { kind: "acp" }
  | { kind: "bot"; botId: string };

export type InspectorTab = "events" | "artifacts" | "bot";
export type LiveConnectionState = "connecting" | "live" | "reconnecting";

export function useConsoleState() {
  const [health, setHealth] = useState<HealthInfo | null>(null);
  const [bots, setBots] = useState<BotSummary[]>([]);
  const [botDetail, setBotDetail] = useState<BotDetail | null>(null);
  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [selectedTaskDetail, setSelectedTaskDetail] = useState<TaskDetail | null>(null);
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [liveState, setLiveState] = useState<LiveConnectionState>("connecting");
  const [centerView, setCenterView] = useState<CenterView>({ kind: "all" });
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("events");
  const [inspectorOpen, setInspectorOpen] = useState<boolean>(true);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const selectedTaskRef = useRef<string | null>(null);
  selectedTaskRef.current = selectedTaskId;
  const centerViewRef = useRef<CenterView>(centerView);
  centerViewRef.current = centerView;
  const lastCursorRef = useRef<number>(0);

  const refreshCore = useCallback(async () => {
    const [nextHealth, nextBots, nextTasks] = await Promise.all([
      api.getHealth(),
      api.listBots(),
      api.listTasks(),
    ]);
    setHealth(nextHealth);
    setBots(nextBots);
    setTasks(nextTasks);

    const activeTask = selectedTaskRef.current;
    if (activeTask && nextTasks.some((t) => t.task_id === activeTask)) {
      const detail = await api.getTask(activeTask);
      setSelectedTaskDetail(detail);
    } else if (nextTasks.length > 0 && !activeTask) {
      setSelectedTaskId(nextTasks[0].task_id);
      setSelectedTaskDetail(await api.getTask(nextTasks[0].task_id));
    }

    const view = centerViewRef.current;
    if (view.kind === "bot") {
      try {
        setBotDetail(await api.getBot(view.botId));
      } catch {
        setBotDetail(null);
      }
    }
  }, []);

  const selectTask = useCallback(async (taskId: string, openTab?: InspectorTab) => {
    setSelectedTaskId(taskId);
    if (openTab) {
      setInspectorTab(openTab);
      setInspectorOpen(true);
    }
    try {
      setSelectedTaskDetail(await api.getTask(taskId));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const selectBot = useCallback(async (botId: string, openInspectorTab = false) => {
    setCenterView({ kind: "bot", botId });
    if (openInspectorTab) {
      setInspectorTab("bot");
      setInspectorOpen(true);
    }
    try {
      setBotDetail(await api.getBot(botId));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  // Initial load
  useEffect(() => {
    let active = true;
    (async () => {
      try {
        await refreshCore();
        const initialEvents = await api.listEvents({ after: 0, limit: 150 });
        if (!active) return;
        setEvents(initialEvents.events);
        lastCursorRef.current = initialEvents.next_cursor;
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

  // Live SSE event stream
  useEffect(() => {
    let closed = false;
    let source: EventSource | null = null;
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;

    const scheduleRefresh = () => {
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(() => {
        void refreshCore().catch(() => {});
      }, 180);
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
          lastCursorRef.current = Math.max(lastCursorRef.current, ev.cursor);
          setEvents((prev) => {
            if (prev.some((item) => item.cursor === ev.cursor)) return prev;
            const combined = [...prev, ev];
            return combined.length > 300 ? combined.slice(-300) : combined;
          });
          scheduleRefresh();
        } catch {
          // Ignore malformed event line cleanly.
        }
      });
      source.onerror = () => {
        if (!closed) setLiveState("reconnecting");
      };
    };

    connect();
    return () => {
      closed = true;
      clearTimeout(refreshTimer);
      source?.close();
    };
  }, [refreshCore]);

  const approvalCount = useMemo(
    () =>
      tasks.filter(
        (t) => t.status === "paused" && (t.pending_approval !== null || Boolean(t.pause_detail)),
      ).length,
    [tasks],
  );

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
    refreshCore,
    selectTask,
    selectBot,
  };
}
