import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CreateBotDialog } from "../components/CreateBotDialog";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("creates a bot with only name and duty while keeping advanced options collapsed", async () => {
  const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      calls.push({ url: String(input), body });
      return Response.json(
        {
          bot_id: "bot-a1b2c3d4",
          name: body.name,
          duty: body.duty,
          system_prompt: "auto prompt",
        },
        { status: 201 },
      );
    }),
  );

  const onClose = vi.fn();
  const onCreated = vi.fn(async () => {});
  const onError = vi.fn();

  render(<CreateBotDialog open onClose={onClose} onCreated={onCreated} onError={onError} />);

  expect(screen.queryByLabelText("Bot ID")).toBeNull();
  expect(screen.queryByLabelText("System Prompt")).toBeNull();
  expect(screen.getByRole("button", { name: "立即创建" })).toBeDisabled();

  fireEvent.change(screen.getByLabelText("名称 *"), { target: { value: "AI 情报员" } });
  fireEvent.change(screen.getByLabelText("让它做什么 *"), {
    target: { value: "每天收集 GitHub 热点并总结给我" },
  });

  const submitBtn = screen.getByRole("button", { name: "立即创建" });
  expect(submitBtn).toBeEnabled();
  fireEvent.click(submitBtn);

  await waitFor(() => expect(onCreated).toHaveBeenCalledWith("bot-a1b2c3d4"));
  expect(onClose).toHaveBeenCalled();
  expect(onError).not.toHaveBeenCalled();
  expect(calls).toHaveLength(1);
  expect(calls[0].url).toBe("/api/v1/bots");
  expect(calls[0].body.bot_id).toBeUndefined();
  expect(calls[0].body.system_prompt).toBeUndefined();
  expect(calls[0].body.name).toBe("AI 情报员");
  expect(calls[0].body.duty).toBe("每天收集 GitHub 热点并总结给我");
});

it("fills name and duty in one click from a role template and allows custom advanced fields", async () => {
  const calls: Array<Record<string, unknown>> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      calls.push(body);
      return Response.json(
        {
          bot_id: (body.bot_id as string) || "bot-tpl",
          name: body.name,
          duty: body.duty,
          system_prompt: (body.system_prompt as string) || "auto",
        },
        { status: 201 },
      );
    }),
  );

  const onCreated = vi.fn(async () => {});
  render(<CreateBotDialog open onClose={() => {}} onCreated={onCreated} onError={() => {}} />);

  fireEvent.click(screen.getByRole("button", { name: "邮箱秘书" }));
  expect(screen.getByLabelText("名称 *")).toHaveValue("邮箱秘书");
  expect(String((screen.getByLabelText("让它做什么 *") as HTMLTextAreaElement).value)).toContain("新邮件");

  fireEvent.click(screen.getByRole("button", { name: /高级设置/ }));
  fireEvent.change(screen.getByLabelText("Bot ID"), { target: { value: "mail-secretary" } });
  fireEvent.change(screen.getByLabelText("System Prompt"), { target: { value: "只汇报重要邮件" } });

  fireEvent.click(screen.getByRole("button", { name: "立即创建" }));

  await waitFor(() => expect(onCreated).toHaveBeenCalledWith("mail-secretary"));
  expect(calls[0].bot_id).toBe("mail-secretary");
  expect(calls[0].system_prompt).toBe("只汇报重要邮件");
  expect(calls[0].color).toBe("sky");
  expect(calls[0].shape).toBe("circle");
});
