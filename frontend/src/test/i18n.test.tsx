import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "../App";
import { CreateBotDialog } from "../components/CreateBotDialog";
import { SettingsDialog } from "../components/SettingsDialog";
import { setLocale } from "../state/i18n";
import { MESSAGES, SUPPORTED_LOCALES, type MessageKey } from "../state/locales";

afterEach(() => {
  setLocale("zh-CN");
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("ships complete non-empty translations across all 5 supported locales", () => {
  const baseKeys = Object.keys(MESSAGES["zh-CN"]) as MessageKey[];
  expect(SUPPORTED_LOCALES.map((l) => l.code)).toEqual(["zh-CN", "zh-TW", "en", "ja", "ko"]);
  for (const { code } of SUPPORTED_LOCALES) {
    for (const key of baseKeys) {
      const val = MESSAGES[code][key];
      expect(typeof val, `Missing ${code}.${key}`).toBe("string");
      expect(val.trim().length, `Empty ${code}.${key}`).toBeGreaterThan(0);
    }
  }
});

it("switches UI language live from the topbar selector and persists preference", async () => {
  vi.stubGlobal("EventSource", class extends EventTarget { close() {} });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/health") {
        return Response.json({
          preflight: { ok: true, detail: "" },
          models: [],
          acp: null,
          queue_summary: { total: 0, workers: {} },
          state_dir: "/state",
        });
      }
      if (url === "/api/v1/bots" || url === "/api/v1/tasks") return Response.json([]);
      if (url.startsWith("/api/v1/events")) return Response.json({ events: [], next_cursor: 0 });
      if (url === "/api/v1/office/live") {
        return Response.json({
          generated_at: 1_700_000_000,
          local_time: "21:30",
          bots: [],
          probes: [],
          delegations: [],
          recent_feed: [],
          summary: {
            total_active: 0,
            working: 0,
            slacking: 0,
            sleeping: 0,
            needs_boss: 0,
            error: 0,
            archived: 0,
            online_workers: 1,
          },
        });
      }
      return Response.json({});
    }),
  );

  render(<App />);
  expect(screen.getByText("全部任务与接力动态")).toBeInTheDocument();

  const switcher = screen.getByLabelText("切换界面语言") as HTMLSelectElement;
  expect(switcher.value).toBe("zh-CN");

  fireEvent.change(switcher, { target: { value: "en" } });

  await waitFor(() => expect(screen.getByText("All Tasks & Relay Feed")).toBeInTheDocument());
  expect(screen.getByRole("button", { name: "New Bot" })).toBeInTheDocument();
  expect(document.documentElement.lang).toBe("en");
  expect(localStorage.getItem("deepheart.locale")).toBe("en");

  fireEvent.change(screen.getByLabelText("Select interface language"), { target: { value: "ja" } });
  await waitFor(() => expect(screen.getByText("全タスク＆リレー履歴")).toBeInTheDocument());
  expect(document.documentElement.lang).toBe("ja");
});

it("lets users switch between zh-TW, ko, ja, en, and zh-CN inside SettingsDialog", () => {
  render(
    <SettingsDialog
      open
      onClose={() => {}}
      health={null}
      preference="dark"
      systemDark
      onChangeTheme={() => {}}
      onGcDone={async () => {}}
      onError={() => {}}
    />,
  );

  fireEvent.click(screen.getByRole("button", { name: "한국어" }));
  expect(screen.getByText("제어판 설정 및 실행 환경 진단")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "완료" })).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "繁體中文" }));
  expect(screen.getByText("控制面設定與執行環境診斷")).toBeInTheDocument();
});

it("renders CreateBotDialog in the active locale", () => {
  setLocale("en");
  render(<CreateBotDialog open onClose={() => {}} onCreated={async () => {}} onError={() => {}} />);

  expect(screen.getByText("New Bot")).toBeInTheDocument();
  expect(screen.getByLabelText("Name *")).toBeInTheDocument();
  expect(screen.getByLabelText("What should it do? *")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Create Now" })).toBeDisabled();

  fireEvent.click(screen.getByRole("button", { name: "Mail Secretary" }));
  expect(screen.getByLabelText("Name *")).toHaveValue("Mail Secretary");
  expect(screen.getByRole("button", { name: "Create Now" })).toBeEnabled();
});
