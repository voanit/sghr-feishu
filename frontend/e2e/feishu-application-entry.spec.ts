import { expect, test, type Page } from "@playwright/test";
import { build } from "esbuild";
import { fileURLToPath } from "node:url";

let script = "";
test.use({ channel: "chrome" });

test.beforeAll(async () => {
  const root = fileURLToPath(new URL("../", import.meta.url));
  const bundled = await build({
    stdin: { contents: `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
      import { BrowserRouter } from "react-router-dom";
      import { FeishuApplications } from "@/pages/FeishuRecruitmentPipeline";
      createRoot(document.getElementById("root")).render(
        <QueryClientProvider client={new QueryClient()}>
          <BrowserRouter><FeishuApplications /></BrowserRouter>
        </QueryClientProvider>
      );`, resolveDir: root, loader: "tsx" },
    tsconfig: `${root}/tsconfig.json`, bundle: true, write: false, format: "iife", jsx: "automatic",
    define: { "process.env.NODE_ENV": '"test"' },
  });
  script = bundled.outputFiles[0].text;
});

async function openApplications(page: Page, query = "") {
  const requests: string[] = [];
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/hr-context")) {
      requests.push("hr-context");
      await route.fulfill({ json: {
        id: "rec_app", stage: "待联系", phase: "进行中", can_manage: true,
        candidate: { name: "测试候选人", email: "", phone: "" }, interviews: [],
        stage_options: ["待联系"], confirmation_options: ["未确认", "确认参加", "不参加"],
        interviewer_options: [], interview_method_options: ["线上"],
        pending_interview_schedule: null, notification_channels: [],
      } });
    } else if (url.pathname === "/api/feishu-recruitment/applications") {
      requests.push("applications");
      await route.fulfill({ json: { items: [], total: 0, stage_options: ["待联系"] } });
    } else if (url.pathname === "/entry.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/entry.js"></script>' });
    }
  });
  await page.goto(`http://localhost/applications${query}`);
  return requests;
}

test("card entry loads the candidate independently and defers the list until close", async ({ page }) => {
  const requests = await openApplications(page, "?application_id=rec_app");
  await expect(page.getByRole("heading", { name: "候选人跟进", exact: true })).toBeVisible();
  await expect(page.getByText("当前阶段 待联系 · 进行中")).toBeVisible();
  expect(requests).toEqual(["hr-context"]);
  await expect(page.getByRole("button", { name: "刷新列表", exact: true })).toBeDisabled();

  await page.getByRole("button", { name: "关闭", exact: true }).last().click();
  await expect(page).toHaveURL("http://localhost/applications");
  await expect(page.getByText("暂无应聘记录", { exact: true })).toBeVisible();
  expect(requests).toEqual(["hr-context", "applications"]);
  await expect(page.getByRole("button", { name: "刷新列表", exact: true })).toBeEnabled();
});

test("ordinary application entry loads the list normally", async ({ page }) => {
  const requests = await openApplications(page);
  await expect(page.getByText("暂无应聘记录", { exact: true })).toBeVisible();
  expect(requests).toEqual(["applications"]);
  await expect(page.getByRole("heading", { name: "候选人跟进", exact: true })).toHaveCount(0);
});
