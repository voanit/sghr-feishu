import { expect, test, type Page } from "@playwright/test";
import { build } from "esbuild";
import { fileURLToPath } from "node:url";

let script = "";
test.use({ channel: "chrome" });
const contextData = {
  id: "rec_app", stage: "待联系", phase: "进行中", can_manage: true,
  candidate: { name: "测试候选人", email: "", phone: "" }, interviews: [],
  stage_options: ["待联系", "已联系", "待面试"], confirmation_options: ["未确认", "确认参加", "不参加"],
  interviewer_options: [{ id: "ou_interviewer", name: "面试官" }], interview_method_options: ["线上"],
  pending_interview_schedule: null, notification_channels: [],
};

test.beforeAll(async () => {
  const root = fileURLToPath(new URL("../", import.meta.url));
  const bundled = await build({
    stdin: { contents: `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
      import { FeishuHRActions } from "@/pages/FeishuHRActions";
      createRoot(document.getElementById("root")).render(
        <QueryClientProvider client={new QueryClient()}>
          <FeishuHRActions target={{ applicationId: "rec_app", candidateName: "测试候选人", expectedStage: "待联系" }}
            onClose={() => {}} onResult={() => {}} />
        </QueryClientProvider>
      );`, resolveDir: root, loader: "tsx" },
    tsconfig: `${root}/tsconfig.json`, bundle: true, write: false, format: "iife", jsx: "automatic",
    define: { "process.env.NODE_ENV": '"test"' },
  });
  script = bundled.outputFiles[0].text;
});

async function openSchedule(page: Page, status: number, requestState?: string) {
  const requests: Record<string, unknown>[] = [];
  let stage = "待联系";
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/hr-context")) {
      await route.fulfill({ json: { ...contextData, stage } });
    } else if (url.pathname.endsWith("/interviews")) {
      requests.push(route.request().postDataJSON());
      stage = "已联系";
      await route.fulfill({ status, json: { detail: "应聘阶段已变化，请刷新后安排",
        ...(requestState ? { schedule_request_state: requestState } : {}) } });
    } else if (url.pathname === "/actions.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/actions.js"></script>' });
    }
  });
  await page.goto("http://localhost/");
  await page.getByRole("button", { name: "安排面试", exact: true }).click();
  await page.getByLabel("开始时间（北京时间）").fill("2026-12-08T10:00");
  await page.getByLabel("结束时间（北京时间）").fill("2026-12-08T11:00");
  await page.getByLabel("地点或会议链接", { exact: true }).fill("会议室");
  await page.getByRole("checkbox", { name: "面试官" }).check();
  await page.getByRole("button", { name: "保存面试安排", exact: true }).click();
  return requests;
}

for (const status of [409, 422]) {
  test(`unstarted scheduling ${status} refreshes the stage and unlocks the form`, async ({ page }) => {
    const requests = await openSchedule(page, status, "not_started");
    await expect(page.getByLabel("开始时间（北京时间）")).toBeEnabled();
    await expect(page.getByText("当前阶段 已联系 · 进行中")).toBeVisible();
    await page.getByRole("button", { name: "保存面试安排", exact: true }).click();
    await expect.poll(() => requests.length).toBe(2);
    expect(requests[1].expected_stage).toBe("已联系");
    expect(requests[1].request_id).not.toBe(requests[0].request_id);
  });

  test(`scheduling ${status} without an unstarted receipt retains the original request`, async ({ page }) => {
    const requests = await openSchedule(page, status);
    const retry = page.getByRole("button", { name: "重试本次安排", exact: true });
    await expect(retry).toBeEnabled();
    await expect(page.getByLabel("开始时间（北京时间）")).toBeDisabled();
    await retry.click();
    await expect.poll(() => requests.length).toBe(2);
    expect(requests[1]).toEqual(requests[0]);
  });
}

test("training camp saves participation to the mapped candidate and keeps follow-up open", async ({ page }) => {
  const requests: Record<string, unknown>[] = [];
  let camp = { available: true, candidate_id: "rec_roster", attendance: "待确认", starts_at: null as number | null,
    decline_reason: "", options: ["待确认", "参加", "不参加"], record_url: "https://team.feishu.cn/base/recruitment?record=rec_roster" };
  await page.route("http://localhost/**", async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.endsWith("/hr-context")) {
      await route.fulfill({ json: { ...contextData, training_camp: camp } });
    } else if (pathname.endsWith("/training-camp")) {
      const body = route.request().postDataJSON();
      requests.push(body);
      camp = { ...camp, attendance: body.attendance, starts_at: body.starts_at, decline_reason: body.decline_reason };
      await route.fulfill({ json: camp });
    } else if (pathname === "/actions.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/actions.js"></script>' });
    }
  });
  await page.goto("http://localhost/");
  const attendance = page.getByRole("combobox", { name: "是否参加集训营", exact: true });
  await expect(attendance).toHaveValue("待确认");
  await expect(page.getByRole("button", { name: "保存集训营设置", exact: true })).toBeDisabled();
  await attendance.selectOption("参加");
  await page.getByLabel("参加时间（选填）", { exact: true }).fill("2026-12-22");
  await page.getByRole("button", { name: "保存集训营设置", exact: true }).click();
  await expect(page.getByText("集训营设置已保存到飞书候选人管理，名单视图已同步更新。", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "候选人跟进", exact: true })).toBeVisible();
  expect(requests[0]).toEqual({ candidate_id: "rec_roster", attendance: "参加", expected_attendance: "待确认",
    starts_at: new Date("2026-12-22T00:00:00+08:00").getTime(), expected_starts_at: null,
    decline_reason: "", expected_decline_reason: "" });
  await expect(page.getByRole("link", { name: "飞书候选人记录", exact: true })).toHaveAttribute("href", camp.record_url);

  await attendance.selectOption("不参加");
  await page.getByLabel("不参加原因（选填）", { exact: true }).fill("时间冲突");
  await page.getByRole("button", { name: "保存集训营设置", exact: true }).click();
  await expect.poll(() => requests.length).toBe(2);
  expect(requests[1]).toMatchObject({ candidate_id: "rec_roster", attendance: "不参加", expected_attendance: "参加",
    starts_at: null, decline_reason: "时间冲突" });
  await expect(page.getByRole("button", { name: "保存集训营设置", exact: true })).toBeDisabled();
});

test("training camp conflict retains the form and reports the concurrent change", async ({ page }) => {
  await page.route("http://localhost/**", async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.endsWith("/hr-context")) {
      await route.fulfill({ json: { ...contextData, training_camp: { available: true, candidate_id: "rec_roster",
        attendance: "待确认", starts_at: null, decline_reason: "", options: ["待确认", "参加", "不参加"],
        record_url: "https://team.feishu.cn/base/recruitment?record=rec_roster" } } });
    } else if (pathname.endsWith("/training-camp")) {
      await route.fulfill({ status: 409, json: { detail: "集训营设置已被修改，请刷新后核对" } });
    } else if (pathname === "/actions.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/actions.js"></script>' });
    }
  });
  await page.goto("http://localhost/");
  await page.getByRole("combobox", { name: "是否参加集训营", exact: true }).selectOption("参加");
  await page.getByRole("button", { name: "保存集训营设置", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("集训营设置已被修改，请刷新后核对");
  await expect(page.getByRole("combobox", { name: "是否参加集训营", exact: true })).toHaveValue("参加");
  await expect(page.getByRole("heading", { name: "候选人跟进", exact: true })).toBeVisible();
});
