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
