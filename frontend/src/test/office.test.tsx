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

    expect(await screen.findByRole("region", { name: "全员工位区" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "数字员工实时办公室平面图" })).toBeInTheDocument();
    expect(container.querySelector(".office-scene-svg")).not.toBeNull();
    expect(container.querySelectorAll(".office-actor")).toHaveLength(4);
    expect(screen.getByRole("region", { name: "蟹老板总控台与算力机房" })).toBeInTheDocument();
    expect(screen.getByText("⚡ 干活中")).toBeInTheDocument();
    expect(screen.getByText("☕ 摸鱼中")).toBeInTheDocument();
    expect(screen.getByText("🌙 打盹中")).toBeInTheDocument();
    expect(screen.getByText("✋ 等拍板")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("当前 1 位工位干活 · 1 位工位摸鱼 · 1 位工位打盹 · 1 位等老板拍板");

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
          updated_at: 1796398000,
        },
      ],
    };
    vi.spyOn(api, "getOfficeLive").mockResolvedValue(withChannels);
    const runProbeSpy = vi.spyOn(api, "runOfficeProbe").mockResolvedValue(withChannels);
    const toggleSpy = vi.spyOn(api, "toggleOfficeProbe").mockResolvedValue(withChannels);
    const upsertSpy = vi.spyOn(api, "upsertOfficeProbe").mockResolvedValue(withChannels);

    const { container } = render(
      <OfficeWorkspace onSelectBot={vi.fn()} onOpenApprovals={vi.fn()} onError={vi.fn()} />,
    );

    const channelPanel = await screen.findByRole("region", { name: "全渠道探针与派单协同" });
    expect(container.querySelector(".office-delegation-beam")).not.toBeNull();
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

  it("supports per-employee direct dispatch, delegation, persona edit, and primary/archive actions", async () => {
    vi.spyOn(api, "getOfficeLive").mockResolvedValue(sampleSnapshot);
    const submitSpy = vi.spyOn(api, "submitReadonly").mockResolvedValue({} as never);
    const dlgSpy = vi.spyOn(api, "dispatchOfficeDelegation").mockResolvedValue(sampleSnapshot);
    const profileSpy = vi.spyOn(api, "updateBotProfile").mockResolvedValue({
      bot_id: "dafeiyu",
      ui_profile: { shape: "orbit", color: "rose", primary: true },
    });
    const archiveSpy = vi.spyOn(api, "archiveBot").mockResolvedValue({} as never);
    const getBotSpy = vi.spyOn(api, "getBot").mockResolvedValue({
      bot_id: "dafeiyu",
      direct_task_mode: "readonly",
      name: "派大星",
      duty: "陪蟹老板干活与自主运营",
      system_prompt: "旧版人设指令",
      tools: [],
      effective_tools: ["web_search", "browser_read"],
      permissions: [],
      lifecycle: "persistent",
      status: "active",
      version: 3,
      model_tier: "workhorse",
      routing_tier: "workhorse",
      usage: { bot_id: "dafeiyu", task_id: null, last_used: 0, cooling: "active", pinned: false },
      ui_profile: { shape: "orbit", color: "rose", primary: false },
      active_tasks_count: 0,
      quarantined_import: null,
      versions: [],
      performance: [],
      optimization_trials: [],
      skills: [],
    });
    const proposeSpy = vi.spyOn(api, "proposeBotVersion").mockResolvedValue({
      bot_id: "dafeiyu",
      direct_task_mode: "readonly",
      name: "派大星",
      duty: "全渠道变现总管",
      system_prompt: "新版人设指令",
      tools: [],
      effective_tools: ["web_search"],
      permissions: [],
      lifecycle: "persistent",
      status: "active",
      version: 4,
      model_tier: "reasoning",
      routing_tier: "reasoning",
      usage: { bot_id: "dafeiyu", task_id: null, last_used: 0, cooling: "active", pinned: false },
      ui_profile: { shape: "orbit", color: "rose", primary: false },
      active_tasks_count: 0,
      quarantined_import: null,
      versions: [],
      performance: [],
      optimization_trials: [],
      skills: [],
    });

    render(<OfficeWorkspace onSelectBot={vi.fn()} onOpenApprovals={vi.fn()} onError={vi.fn()} />);

    const detail = await screen.findByRole("region", { name: "派大星 实时档案" });

    // Direct quick-assign from Tab 1 (直接交代活)
    fireEvent.change(within(detail).getByPlaceholderText(/帮我查一下 GitHub/), {
      target: { value: "帮我查一下 AI Agent 今日趋势并写摘要" },
    });
    fireEvent.click(within(detail).getByRole("button", { name: "直接派活" }));
    await waitFor(() =>
      expect(submitSpy).toHaveBeenCalledWith(
        { request: "帮我查一下 AI Agent 今日趋势并写摘要", bot_id: "dafeiyu" },
        true,
      ),
    );

    // Tab 2: 协作与作息 (cross-bot delegation dispatch)
    fireEvent.click(within(detail).getByRole("tab", { name: "协作与作息" }));
    fireEvent.change(within(detail).getByPlaceholderText(/描述明确验收目标/), {
      target: { value: "核查高热开源仓库并整理卖点" },
    });
    fireEvent.click(within(detail).getByRole("button", { name: "发送协作任务单" }));
    await waitFor(() =>
      expect(dlgSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          from_bot_id: "dafeiyu",
          to_bot_id: "analyst",
          goal: "核查高热开源仓库并整理卖点",
        }),
      ),
    );

    // Tab 3: 人设与能力 (load + save new bot version)
    fireEvent.click(within(detail).getByRole("tab", { name: "人设与能力" }));
    await waitFor(() => expect(getBotSpy).toHaveBeenCalledWith("dafeiyu"));
    fireEvent.change(within(detail).getByLabelText("岗位职责"), {
      target: { value: "全渠道变现总管" },
    });
    fireEvent.change(within(detail).getByLabelText("员工人设与工作指令 (System Prompt)"), {
      target: { value: "新版人设指令" },
    });
    fireEvent.click(within(detail).getByRole("button", { name: "保存新版本并生效" }));
    await waitFor(() =>
      expect(proposeSpy).toHaveBeenCalledWith(
        "dafeiyu",
        expect.objectContaining({
          expected_version: 3,
          duty: "全渠道变现总管",
          system_prompt: "新版人设指令",
          promote_immediately: true,
        }),
      ),
    );

    // Set Primary & Archive actions
    fireEvent.click(within(detail).getByRole("button", { name: "设为主助手" }));
    await waitFor(() => expect(profileSpy).toHaveBeenCalledWith("dafeiyu", { primary: true }));

    fireEvent.click(within(detail).getByRole("button", { name: "归档放假" }));
    await waitFor(() => expect(archiveSpy).toHaveBeenCalledWith("dafeiyu"));
  });

  it("displays sick badges and allows health check sweep and manual incident resolution", async () => {
    const sickSnapshot: OfficeLiveSnapshot = {
      ...sampleSnapshot,
      summary: {
        ...sampleSnapshot.summary,
        sick: 1,
        error: 1,
        slacking: 0,
      },
      bots: sampleSnapshot.bots.map((b) =>
        b.bot_id === "dafeiyu"
          ? {
              ...b,
              state: "error",
              zone: "workshop",
              activity_label: "生病待救·需老板介入",
              speech_bubble: "qq.com 邮箱授权失败，请核对授权码",
              health: {
                status: "sick",
                headline: "生病需老板介入",
                incidents: [
                  {
                    incident_key: "mail:sub-1",
                    source_kind: "mail_subscription",
                    source_id: "sub-1",
                    severity: "sick",
                    status: "needs_boss",
                    error_code: "imap_auth_failed",
                    summary: "qq.com 邮箱授权失败，请核对授权码",
                    recovery_hint: "请在授权页重新核对 IMAP 授权码。",
                    consecutive_failures: 2,
                    heal_attempts: 2,
                    max_heal_attempts: 2,
                    notified_count: 1,
                    last_notified_at: 1796397900,
                    last_seen_at: 1796398000,
                    repair: {
                      kind: "github_auth",
                      platform: "github",
                      platform_label: "GitHub",
                      login_url: "https://github.com/login",
                      session_name: "github-com",
                      supports_window: true,
                      supports_cookies: true,
                      supports_token: true,
                      supports_imap: false,
                      cookie_hint: "推荐直接填写 GitHub Personal Access Token。",
                      command_hint: null,
                    },
                  },
                ],
              },
            }
          : b,
      ),
    };
    const healthySnapshot: OfficeLiveSnapshot = {
      ...sampleSnapshot,
      bots: sampleSnapshot.bots.map((b) =>
        b.bot_id === "dafeiyu" ? { ...b, health: { status: "healthy", headline: "健康在线", incidents: [] } } : b,
      ),
    };

    vi.spyOn(api, "getOfficeLive").mockResolvedValue(sickSnapshot);
    const checkSpy = vi
      .spyOn(api, "checkOfficeHealth")
      .mockResolvedValue({ report: { checked_bots: 4 }, office: sickSnapshot });
    const repairSpy = vi
      .spyOn(api, "repairOfficeHealth")
      .mockResolvedValue({
        result: { started: true, mode: "token", message: "GitHub Token 校验通过并已保存！" },
        office: healthySnapshot,
      });
    const resolveSpy = vi.spyOn(api, "resolveOfficeHealthIncident").mockResolvedValue(healthySnapshot);

    render(<OfficeWorkspace onSelectBot={vi.fn()} onOpenApprovals={vi.fn()} onError={vi.fn()} />);

    expect(await screen.findByText("🤒 生病求救")).toBeInTheDocument();
    const alertBox = screen.getByRole("region", { name: "员工健康告警" });
    expect(within(alertBox).getByText("已 QQ 呼叫老板")).toBeInTheDocument();
    expect(within(alertBox).getByText(/qq.com 邮箱授权失败/)).toBeInTheDocument();

    // Auto-expanded repair guide displays official login URL, browser window button & token form
    const repairPanel = within(alertBox).getByLabelText("故障修复操作");
    expect(within(repairPanel).getByRole("link", { name: /打开官网登录页/ })).toHaveAttribute(
      "href",
      "https://github.com/login",
    );
    expect(within(repairPanel).getByRole("button", { name: "弹出本机浏览器登录" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "全员体检" }));
    await waitFor(() => expect(checkSpy).toHaveBeenCalledWith());

    fireEvent.change(within(repairPanel).getByLabelText("GitHub Personal Access Token"), {
      target: { value: "ghp_demo123" },
    });
    fireEvent.click(within(repairPanel).getByRole("button", { name: "验证并保存 Token" }));
    await waitFor(() =>
      expect(repairSpy).toHaveBeenCalledWith({
        bot_id: "dafeiyu",
        incident_key: "mail:sub-1",
        mode: "token",
        token: "ghp_demo123",
      }),
    );
    await waitFor(() => expect(screen.queryByRole("region", { name: "员工健康告警" })).not.toBeInTheDocument());
    expect(resolveSpy).not.toHaveBeenCalled();
  });

  it("allows deleting custom bots with inline confirmation while hiding delete on builtin bots", async () => {
    const withMeta: OfficeLiveSnapshot = {
      ...sampleSnapshot,
      bots: sampleSnapshot.bots.map((b) => ({
        ...b,
        is_builtin: b.bot_id === "coder" || b.bot_id === "analyst",
        can_delete: b.bot_id !== "coder" && b.bot_id !== "analyst",
      })),
    };
    const afterDelete: OfficeLiveSnapshot = {
      ...withMeta,
      bots: withMeta.bots.filter((b) => b.bot_id !== "dafeiyu"),
    };

    vi.spyOn(api, "getOfficeLive")
      .mockResolvedValueOnce(withMeta)
      .mockResolvedValue(afterDelete);
    vi.spyOn(api, "getBot").mockResolvedValue({
      bot_id: "dafeiyu",
      direct_task_mode: "readonly",
      name: "派大星",
      duty: "自主运营",
      system_prompt: "prompt",
      tools: [],
      effective_tools: [],
      permissions: [],
      lifecycle: "persistent",
      status: "active",
      version: 1,
      model_tier: "fast",
      routing_tier: "fast",
      is_builtin: false,
      can_delete: true,
      usage: { bot_id: "dafeiyu", task_id: null, last_used: 0, cooling: "active", pinned: false },
      ui_profile: { shape: "circle", color: "rose", primary: false },
      active_tasks_count: 0,
      quarantined_import: null,
      versions: [],
      performance: [],
      optimization_trials: [],
      skills: [],
    });
    const deleteSpy = vi.spyOn(api, "deleteBot").mockResolvedValue({
      deleted: true,
      bot_id: "dafeiyu",
      name: "派大星",
      cleaned: { heartbeats: 1, probes: 0, incidents: 0, ui_profile: 1 },
    });
    const onRefreshBots = vi.fn();

    render(
      <OfficeWorkspace
        onSelectBot={vi.fn()}
        onOpenApprovals={vi.fn()}
        onRefreshBots={onRefreshBots}
        onError={vi.fn()}
      />,
    );

    const detail = await screen.findByRole("region", { name: "派大星 实时档案" });
    fireEvent.click(within(detail).getByRole("button", { name: "删除" }));
    expect(within(detail).getByText(/确认彻底删除「/)).toBeInTheDocument();

    fireEvent.click(within(detail).getByRole("button", { name: "确认彻底删除" }));
    await waitFor(() => expect(deleteSpy).toHaveBeenCalledWith("dafeiyu"));
    await waitFor(() => expect(onRefreshBots).toHaveBeenCalled());

    // Switch to builtin analyst; delete button must not appear
    fireEvent.click(screen.getByRole("button", { name: /考勤列表/ }));
    fireEvent.click(screen.getByRole("button", { name: /Analyst/ }));
    const analystDetail = await screen.findByRole("region", { name: "Analyst 实时档案" });
    expect(within(analystDetail).queryByRole("button", { name: "删除" })).not.toBeInTheDocument();
  });

  it("loads, applies preset to, saves, and rolls back Playbook in the Persona tab", async () => {
    vi.spyOn(api, "getOfficeLive").mockResolvedValue(sampleSnapshot);
    vi.spyOn(api, "getBot").mockResolvedValue({
      bot_id: "dafeiyu",
      direct_task_mode: "readonly",
      name: "派大星",
      duty: "自主运营",
      system_prompt: "prompt",
      tools: [],
      effective_tools: [],
      permissions: [],
      lifecycle: "persistent",
      status: "active",
      version: 3,
      model_tier: "fast",
      routing_tier: "fast",
      is_builtin: false,
      can_delete: true,
      usage: { bot_id: "dafeiyu", task_id: null, last_used: 0, cooling: "active", pinned: false },
      ui_profile: { shape: "circle", color: "rose", primary: false },
      active_tasks_count: 0,
      quarantined_import: null,
      versions: [],
      performance: [],
      optimization_trials: [],
      skills: [],
    });
    const pbV6 = {
      bot_id: "dafeiyu",
      version: 6,
      source: "owner",
      reason: "Initial",
      created_at: 1796397000,
      content: "Original X playbook rules",
    };
    const pbV5 = {
      bot_id: "dafeiyu",
      version: 5,
      source: "owner",
      reason: "Prev",
      created_at: 1796396000,
      content: "Older playbook",
    };
    const pbV7 = {
      bot_id: "dafeiyu",
      version: 7,
      source: "owner",
      reason: "切换中文犀利语气",
      created_at: 1796470000,
      content: "Updated content",
    };
    const getPbSpy = vi.spyOn(api, "getOfficePlaybook").mockResolvedValue({
      bot_id: "dafeiyu",
      current: pbV6,
      versions: [pbV6, pbV5],
    });
    const updatePbSpy = vi.spyOn(api, "updateOfficePlaybook").mockResolvedValue({
      bot_id: "dafeiyu",
      current: pbV7,
      versions: [pbV7, pbV6, pbV5],
      office: sampleSnapshot,
    });
    const rollbackPbSpy = vi.spyOn(api, "rollbackOfficePlaybook").mockResolvedValue({
      bot_id: "dafeiyu",
      current: { ...pbV6, version: 8, source: "rollback" },
      versions: [{ ...pbV6, version: 8, source: "rollback" }, pbV7, pbV6],
      office: sampleSnapshot,
    });

    render(<OfficeWorkspace onSelectBot={vi.fn()} onOpenApprovals={vi.fn()} onError={vi.fn()} />);

    const detail = await screen.findByRole("region", { name: "派大星 实时档案" });
    fireEvent.click(within(detail).getByRole("tab", { name: "人设与能力" }));
    await waitFor(() => expect(getPbSpy).toHaveBeenCalledWith("dafeiyu"));

    const editor = within(detail).getByRole("form", { name: "运营手册编辑器" });
    const textarea = within(editor).getByLabelText("运营手册与发帖语气 (Playbook)") as HTMLTextAreaElement;
    await waitFor(() => expect(textarea.value).toBe("Original X playbook rules"));

    fireEvent.click(within(editor).getByRole("button", { name: "+ 中文犀利吐槽" }));
    expect(textarea.value).toContain("中文老程序员口吻");

    fireEvent.change(within(editor).getByLabelText("本次修改说明（可选）"), {
      target: { value: "切换中文犀利语气" },
    });
    fireEvent.click(within(editor).getByRole("button", { name: "保存运营手册并生效" }));
    await waitFor(() =>
      expect(updatePbSpy).toHaveBeenCalledWith("dafeiyu", {
        content: expect.stringContaining("中文老程序员口吻"),
        reason: "切换中文犀利语气",
      }),
    );

    fireEvent.click(within(editor).getByRole("button", { name: "回滚上一版" }));
    await waitFor(() => expect(rollbackPbSpy).toHaveBeenCalledWith("dafeiyu"));
  });

  it("lets boss switch bot schedule to 24/7 always-on in one click from Coop tab", async () => {
    vi.spyOn(api, "getOfficeLive").mockResolvedValue(sampleSnapshot);
    const updatedSnapshot: OfficeLiveSnapshot = {
      ...sampleSnapshot,
      bots: sampleSnapshot.bots.map((b) =>
        b.bot_id === "dafeiyu" && b.heartbeat
          ? {
              ...b,
              state: "slacking",
              heartbeat: { ...b.heartbeat, active_start_hour: 0, active_end_hour: 24, interval_minutes: 60 },
            }
          : b,
      ),
    };
    const schedSpy = vi.spyOn(api, "updateOfficeSchedule").mockResolvedValue(updatedSnapshot);

    render(<OfficeWorkspace onSelectBot={vi.fn()} onOpenApprovals={vi.fn()} onError={vi.fn()} />);
    const detail = await screen.findByRole("region", { name: "派大星 实时档案" });
    fireEvent.click(within(detail).getByRole("tab", { name: "协作与作息" }));

    fireEvent.click(within(detail).getByRole("button", { name: "一键设为 7×24 全天不休息" }));
    await waitFor(() =>
      expect(schedSpy).toHaveBeenCalledWith("dafeiyu", {
        active_start_hour: 0,
        active_end_hour: 24,
        interval_minutes: expect.any(Number),
      }),
    );
    expect(await within(detail).findByText("7×24 全天无休")).toBeInTheDocument();
  });

  it("renders live step progress and recent steps timeline for a working bot", async () => {
    const progressSnapshot: OfficeLiveSnapshot = {
      ...sampleSnapshot,
      bots: sampleSnapshot.bots.map((b) =>
        b.bot_id === "dafeiyu"
          ? {
              ...b,
              state: "working",
              zone: "workstation",
              is_working: true,
              activity_label: "第 5 步 · 浏览网页",
              speech_bubble: "已推进 5 步（已耗时 2分15秒）：正在读取课程页面",
              current_task: {
                task_id: "t-live-1",
                kind: "connection",
                status: "running",
                pool: "light",
                started_by_chat: true,
                wake_source: "chat",
                summary: "继续无人机课程",
                live_progress: {
                  steps_completed: 5,
                  last_action: "browser_read",
                  last_thought: "正在读取课程页面",
                  last_observation: "https://learningzone.example/course/1",
                  elapsed_seconds: 135,
                  seconds_without_progress: 12,
                },
                recent_steps: [
                  {
                    steps_completed: 5,
                    last_action: "browser_read",
                    last_thought: "正在读取课程页面",
                    last_observation: "https://learningzone.example/course/1",
                    elapsed_seconds: 135,
                    seconds_without_progress: 12,
                  },
                  {
                    steps_completed: 4,
                    last_action: "web_search",
                    last_thought: "搜索入口 URL",
                    last_observation: "找到 3 条结果",
                    elapsed_seconds: 90,
                    seconds_without_progress: 0,
                  },
                ],
              },
            }
          : b,
      ),
    };
    vi.spyOn(api, "getOfficeLive").mockResolvedValue(progressSnapshot);
    render(<OfficeWorkspace onSelectBot={vi.fn()} onOpenApprovals={vi.fn()} onError={vi.fn()} />);

    const detail = await screen.findByRole("region", { name: "派大星 实时档案" });
    const progressBox = await within(detail).findByTestId("office-live-progress");
    expect(within(progressBox).getByText("第 5 步 · 浏览网页")).toBeInTheDocument();
    expect(within(progressBox).getByText(/已耗时 2分15秒/)).toBeInTheDocument();
    expect(within(progressBox).getByText(/最新观测：https:\/\/learningzone\.example\/course\/1/)).toBeInTheDocument();
    expect(within(progressBox).getByText("#4 · 联网搜索")).toBeInTheDocument();
  });
});
