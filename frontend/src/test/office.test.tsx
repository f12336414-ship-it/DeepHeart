import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import type { OfficeLiveSnapshot } from "../api/types";
import { OfficeWorkspace } from "../components/OfficeWorkspace";

const sampleSnapshot: OfficeLiveSnapshot = {
  generated_at: 1796398000,
  local_time: "23:40",
  summary: {
    total_active: 4,
    working: 1,
    working_only: 1,
    evolving: 0,
    queued: 0,
    needs_boss: 1,
    slacking: 1,
    sleeping: 1,
    error: 0,
    archived: 0,
    online_workers: 3,
  },
  queue_workers: {
    light: { online: 3, last_seen: 1796398000, queued: 0, expired_leases: 0, oldest_wait_seconds: null },
  },
  bots: [
    {
      bot_id: "coder",
      name: "Coder",
      duty: "写代码改 bug",
      status: "active",
      version: 1,
      routing_tier: "reasoning",
      ui_profile: { shape: "hex", color: "cyan", primary: false },
      active_tasks_count: 1,
      state: "needs_boss",
      zone: "meeting",
      is_working: false,
      activity_label: "等你审批拍板",
      speech_bubble: "请蟹老板批准合并补丁",
      current_task: {
        task_id: "t-code-1",
        kind: "coding",
        status: "paused",
        pool: "code",
        started_by_chat: false,
        summary: "请蟹老板批准合并补丁",
      },
      pending_tasks: [
        {
          task_id: "t-code-1",
          pause_version: 2,
          pause_kind: "approval_required",
          action_kind: "enable_heartbeat",
          action_sha256: "sha-code-1",
          registry_approval: false,
          summary: "请蟹老板批准开启定时巡航",
          source_channel: "chat",
          can_approve: true,
          can_clarify: false,
          can_resume: false,
          needs_form_auth: false,
        },
        {
          task_id: "t-clarify-1",
          pause_version: 1,
          pause_kind: "clarification",
          action_kind: null,
          action_sha256: null,
          registry_approval: false,
          summary: "要发中文还是全英文？",
          source_channel: "chat",
          can_approve: false,
          can_clarify: true,
          can_resume: false,
          needs_form_auth: false,
        },
      ],
      heartbeat: null,
      playbook: null,
      today_stats: {
        day: "2026-12-04",
        posts: 0,
        engagements: 0,
        browses: 0,
        reviews: 1,
        rests: 0,
        total: 1,
        minutes_since_last_post: null,
      },
      custom_tools_count: 0,
      recent_activities: [],
    },
    {
      bot_id: "analyst",
      name: "Analyst",
      duty: "分析与调研",
      status: "active",
      version: 1,
      routing_tier: "fast",
      ui_profile: { shape: "circle", color: "emerald", primary: true },
      active_tasks_count: 1,
      state: "working",
      zone: "workstation",
      is_working: true,
      activity_label: "回复老板私聊中",
      speech_bubble: "正在专心回复老板刚刚发来的消息…",
      current_task: {
        task_id: "t-chat-1",
        kind: "assistance",
        status: "running",
        pool: "light",
        started_by_chat: true,
        summary: "正在处理私聊对话",
      },
      pending_tasks: [],
      heartbeat: null,
      playbook: null,
      today_stats: {
        day: "2026-12-04",
        posts: 0,
        engagements: 0,
        browses: 2,
        reviews: 0,
        rests: 0,
        total: 2,
        minutes_since_last_post: null,
      },
      custom_tools_count: 0,
      recent_activities: [],
    },
    {
      bot_id: "dafeiyu",
      name: "派大星",
      duty: "陪蟹老板干活与自主运营",
      status: "active",
      version: 3,
      routing_tier: "workhorse",
      ui_profile: { shape: "orbit", color: "rose", primary: false },
      active_tasks_count: 0,
      state: "slacking",
      zone: "lounge",
      is_working: false,
      activity_label: "刚交差·喝咖啡摸鱼",
      speech_bubble: "刚发完英文技术帖，喝杯咖啡摸一会儿",
      current_task: null,
      pending_tasks: [],
      heartbeat: {
        id: "hb-1",
        mode: "autonomous",
        enabled: true,
        interval_minutes: 60,
        active_start_hour: 9,
        active_end_hour: 23,
        next_run_at: 1796401600,
        next_run_in_seconds: 1800,
        last_run_at: 1796397000,
        last_status: "ok",
        last_summary: "Posted thread on X",
        run_count: 12,
      },
      playbook: { version: 6, source: "owner", reason: "Crab boss", created_at: 1796395000 },
      today_stats: {
        day: "2026-12-04",
        posts: 2,
        engagements: 3,
        browses: 4,
        reviews: 1,
        rests: 2,
        total: 12,
        minutes_since_last_post: 45,
      },
      custom_tools_count: 2,
      recent_activities: [
        {
          id: 99,
          action_type: "post",
          goal: "Publish post",
          status: "ok",
          summary: "Published English breakdown on X",
          day: "2026-12-04",
          created_at: 1796397000,
        },
      ],
    },
    {
      bot_id: "night-owl",
      name: "夜猫子",
      duty: "夜间值守",
      status: "active",
      version: 1,
      routing_tier: "fast",
      ui_profile: { shape: "diamond", color: "violet", primary: false },
      active_tasks_count: 0,
      state: "sleeping",
      zone: "bedroom",
      is_working: false,
      activity_label: "下班睡觉中",
      speech_bubble: "已下班钻被窝补觉啦（09:00–22:00 上班）",
      current_task: null,
      pending_tasks: [],
      heartbeat: {
        id: "hb-2",
        mode: "autonomous",
        enabled: true,
        interval_minutes: 60,
        active_start_hour: 9,
        active_end_hour: 22,
        next_run_at: 1796432400,
        next_run_in_seconds: 34400,
        last_run_at: 1796396000,
        last_status: "sleep",
        last_summary: "Night rest",
        run_count: 3,
      },
      playbook: null,
      today_stats: {
        day: "2026-12-04",
        posts: 0,
        engagements: 0,
        browses: 0,
        reviews: 0,
        rests: 1,
        total: 1,
        minutes_since_last_post: null,
      },
      custom_tools_count: 0,
      recent_activities: [],
    },
  ],
  recent_feed: [
    {
      id: 99,
      bot_id: "dafeiyu",
      bot_name: "派大星",
      action_type: "post",
      goal: "Publish post",
      status: "ok",
      summary: "Published English breakdown on X",
      day: "2026-12-04",
      created_at: 1796397000,
    },
  ],
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe("OfficeWorkspace", () => {
  it("renders rooms, selects bots, toggles reduced-motion pause without aria-pressed, and handles direct approval and cancel", async () => {
    vi.spyOn(api, "getOfficeLive").mockResolvedValue(sampleSnapshot);
    const updatedAfterApprove: OfficeLiveSnapshot = {
      ...sampleSnapshot,
      bots: sampleSnapshot.bots.map((b) =>
        b.bot_id === "coder" ? { ...b, pending_tasks: b.pending_tasks.slice(1) } : b,
      ),
    };
    const updatedAfterCancel: OfficeLiveSnapshot = {
      ...updatedAfterApprove,
      bots: updatedAfterApprove.bots.map((b) =>
        b.bot_id === "coder" ? { ...b, pending_tasks: [] } : b,
      ),
    };
    const approveSpy = vi.spyOn(api, "officeApproveTask").mockResolvedValue(updatedAfterApprove);
    const cancelSpy = vi.spyOn(api, "officeCancelTask").mockResolvedValue(updatedAfterCancel);
    const wakeSpy = vi.spyOn(api, "officeWakeBot").mockResolvedValue(sampleSnapshot);
    const onSelectBot = vi.fn();
    const onOpenApprovals = vi.fn();

    const { container } = render(
      <OfficeWorkspace onSelectBot={onSelectBot} onOpenApprovals={onOpenApprovals} onError={vi.fn()} />,
    );

    expect(await screen.findByRole("region", { name: "工位区 · 埋头干活" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "茶水间 · 摸鱼歇会儿" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "汇报区与维修进化间" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "休息室 · 下班睡觉" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("当前 1 位干活中 · 1 位茶水间摸鱼 · 1 位睡觉中 · 1 位等老板拍板");

    // Defaults to selecting dafeiyu; detail panel reflects its Playbook & stats + wake button
    const detail = screen.getByRole("region", { name: "派大星 实时档案" });
    expect(within(detail).getByText(/Playbook v6/)).toBeInTheDocument();
    fireEvent.click(within(detail).getByRole("button", { name: "立即唤醒巡航" }));
    await waitFor(() => expect(wakeSpy).toHaveBeenCalledWith("dafeiyu"));

    // Pause animation button toggles cleanly and omits aria-pressed
    const root = container.querySelector(".office-root")!;
    expect(root).toHaveAttribute("data-motion-paused", "false");
    const pauseBtn = screen.getByRole("button", { name: "暂停动效" });
    expect(pauseBtn).not.toHaveAttribute("aria-pressed");
    fireEvent.click(pauseBtn);
    expect(root).toHaveAttribute("data-motion-paused", "true");
    expect(screen.getByRole("button", { name: "开启动效" })).toBeInTheDocument();

    // Clicking Coder shows inline pending tasks even when source_channel === "chat"
    fireEvent.click(screen.getByRole("button", { name: /Coder/ }));
    const coderDetail = screen.getByRole("region", { name: "Coder 实时档案" });
    expect(within(coderDetail).getByText("待老板拍板处理 (2)")).toBeInTheDocument();

    fireEvent.click(within(coderDetail).getByRole("button", { name: "批准开启定时" }));
    expect(approveSpy).toHaveBeenCalledWith("t-code-1", {
      pause_version: 2,
      action_sha256: "sha-code-1",
    });
    await screen.findByText("待老板拍板处理 (1)");

    fireEvent.click(within(coderDetail).getByRole("button", { name: "取消任务" }));
    expect(cancelSpy).toHaveBeenCalledWith("t-clarify-1");
    await waitFor(() => expect(within(coderDetail).queryByText(/待老板拍板处理/)).toBeNull());

    // Switching to attendance table renders semantic table
    fireEvent.click(screen.getByRole("button", { name: "考勤列表" }));
    expect(screen.getByRole("table", { name: "员工工位实时考勤表" })).toBeInTheDocument();
  });

  it("renders channel probes and delegations, triggers probe run, and submits a new probe", async () => {
    const withChannels: OfficeLiveSnapshot = {
      ...sampleSnapshot,
      probes: [
        {
          probe_id: "probe-rss-1",
          name: "AI 热点榜",
          channel: "rss",
          kind: "http_feed",
          target_bot_id: "dafeiyu",
          target_bot_name: "派大星",
          coordinator_bot_id: "dafeiyu",
          enabled: true,
          interval_seconds: 600,
          max_wakes_per_hour: 4,
          wakes_1h: 1,
          next_check_at: 1796398600,
          next_check_in_seconds: 600,
          last_checked_at: 1796398000,
          last_event_at: 1796397900,
          last_status: "idle",
          last_summary: "无新变化（0 token）",
          events_total: 2,
          consecutive_errors: 0,
          has_token: false,
          config: { url: "https://example.com/feed.xml" },
        },
      ],
      delegations: [
        {
          delegation_id: "dlg-1",
          parent_task_id: "t-parent",
          child_task_id: "t-child",
          callback_task_id: "t-cb",
          from_bot_id: "dafeiyu",
          from_bot_name: "派大星",
          to_bot_id: "analyst",
          to_bot_name: "Analyst",
          channel: "github",
          goal: "调研本周高热 Agent 开源项目",
          status: "completed",
          result_summary: "已整理 3 个高星项目摘要",
          created_at: 1796397500,
          updated_at: 1796397800,
        },
      ],
    };
    vi.spyOn(api, "getOfficeLive").mockResolvedValue(withChannels);
    const runProbeSpy = vi.spyOn(api, "runOfficeProbe").mockResolvedValue(withChannels);
    const toggleSpy = vi.spyOn(api, "toggleOfficeProbe").mockResolvedValue(withChannels);
    const upsertSpy = vi.spyOn(api, "upsertOfficeProbe").mockResolvedValue(withChannels);

    render(<OfficeWorkspace onSelectBot={vi.fn()} onOpenApprovals={vi.fn()} onError={vi.fn()} />);

    const channelPanel = await screen.findByRole("region", { name: "全渠道探针与派单协同" });
    expect(within(channelPanel).getByText("AI 热点榜")).toBeInTheDocument();
    expect(within(channelPanel).getByText(/派大星 → Analyst/)).toBeInTheDocument();
    expect(within(channelPanel).getByText("回执：已整理 3 个高星项目摘要")).toBeInTheDocument();

    fireEvent.click(within(channelPanel).getByRole("button", { name: "立即探测" }));
    await waitFor(() => expect(runProbeSpy).toHaveBeenCalledWith("probe-rss-1"));

    fireEvent.click(within(channelPanel).getByRole("button", { name: "暂停" }));
    await waitFor(() => expect(toggleSpy).toHaveBeenCalledWith("probe-rss-1", false));

    fireEvent.click(within(channelPanel).getByRole("button", { name: "接入新渠道探针" }));
    fireEvent.change(within(channelPanel).getByPlaceholderText("如 probe-github-ai"), {
      target: { value: "probe-webhook-demo" },
    });
    fireEvent.change(within(channelPanel).getByPlaceholderText("如 GitHub 赏金巡检"), {
      target: { value: "GitHub 赏金推送" },
    });
    fireEvent.change(within(channelPanel).getByPlaceholderText("如 github / x / rss"), {
      target: { value: "github" },
    });
    fireEvent.change(within(channelPanel).getByLabelText("探针类型"), {
      target: { value: "webhook" },
    });
    fireEvent.click(within(channelPanel).getByRole("button", { name: "保存并启用探针" }));
    await waitFor(() =>
      expect(upsertSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          probe_id: "probe-webhook-demo",
          channel: "github",
          kind: "webhook",
        }),
      ),
    );
  });
});
