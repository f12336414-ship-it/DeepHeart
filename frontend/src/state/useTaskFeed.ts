import { useCallback, useRef, useState } from "react";
import { api } from "../api/client";
import type { TaskSummary } from "../api/types";

type Filter = { bot_id?: string; dialog_id?: string; status?: string };
const pageSize = 50;

export function useTaskFeed(filter: Filter) {
  const current = useRef(filter);
  current.current = filter;
  const [feed, setFeed] = useState({ filter, rows: [] as TaskSummary[], more: false });
  const cursor = useRef<string | undefined>(undefined);
  const pending = useRef({ view: filter, tail: Promise.resolve<unknown>(undefined) });

  // Serialize page reads and event updates so a slow snapshot cannot undo a newer event.
  const read = useCallback((operation: "first" | "older" | "events", ids?: string[]) => {
    const view = current.current;
    if (pending.current.view !== view) {
      cursor.current = undefined;
      pending.current = { view, tail: Promise.resolve(undefined) };
    }
    const run = async () => {
      if (current.current !== view || (operation === "older" && !cursor.current)) return [];
      const update = operation === "events";
      const rows = await api.listTasks({ ...view, ids, limit: update ? ids!.length : pageSize + 1,
        before: operation === "older" ? cursor.current : undefined });
      if (current.current !== view) return [];
      const page = update ? rows : rows.slice(0, pageSize);
      const more = rows.length > pageSize;
      if (!update) cursor.current = more ? page[page.length - 1].task_id : undefined;
      setFeed(prev => {
        if (operation === "first" || prev.filter !== view) return { filter: view, rows: page, more: update ? false : more };
        const returned = new Map(page.map(task => [task.task_id, task]));
        const existing = new Set(prev.rows.map(task => task.task_id));
        const added = page.filter(task => !existing.has(task.task_id));
        if (!update) return { filter: view, rows: [...prev.rows, ...added], more };
        const changed = new Set(ids);
        const kept = prev.rows.filter(task => !changed.has(task.task_id) || returned.has(task.task_id));
        return { ...prev, rows: [...added, ...kept.map(task => returned.get(task.task_id) ?? task)] };
      });
      return page;
    };
    const result = pending.current.tail.then(run, run);
    pending.current.tail = result.catch(() => {});
    return result;
  }, []);
  return { tasks: feed.filter === filter ? feed.rows : [], hasMore: feed.filter === filter && feed.more, read };
}
