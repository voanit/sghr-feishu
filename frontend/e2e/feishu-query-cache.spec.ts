import { expect, test } from "@playwright/test";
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
      import { BrowserRouter, Routes, Route } from "react-router-dom";
      import { FeishuRecruitment, FeishuRecruitmentLayout } from "@/pages/FeishuRecruitment";
      import { FeishuApplications } from "@/pages/FeishuRecruitmentPipeline";
      createRoot(document.getElementById("root")).render(
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { staleTime: 30000 } } })}>
          <BrowserRouter><Routes><Route element={<FeishuRecruitmentLayout />}>
            <Route path="/" element={<FeishuRecruitment />} />
            <Route path="/applications" element={<FeishuApplications />} />
          </Route></Routes></BrowserRouter>
        </QueryClientProvider>
      );`, resolveDir: root, loader: "tsx" },
    tsconfig: `${root}/tsconfig.json`, bundle: true, write: false, format: "iife", jsx: "automatic",
    define: { "process.env.NODE_ENV": '"test"' },
  });
  script = bundled.outputFiles[0].text;
});

test("returning to inbox shows cached resumes immediately and refreshes them in the background", async ({ page }) => {
  let reads = 0;
  const freshRequests: (string | null)[] = [];
  let releaseRefresh = () => {};
  const refreshGate = new Promise<void>((resolve) => { releaseRefresh = resolve; });
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/feishu-recruitment/auth/me") {
      await route.fulfill({ json: { role: "招聘专员", name: "HR", can_manage_llm: false } });
    } else if (url.pathname === "/api/feishu-recruitment/resumes") {
      reads += 1;
      freshRequests.push(url.searchParams.get("fresh"));
      const current = reads;
      if (current === 2) await refreshGate;
      await route.fulfill({ json: {
        items: [{ source_id: "rec_source", mailbox_id: "rec_mail", mailbox_email: "hr@example.com", owners: [],
          received_at: null, filename: "resume.pdf", candidate_name: current === 1 ? "缓存候选人" : "更新候选人",
          position_title: "研发", position_category: "技术", original_position_title: "", parse_status: "已解析",
          source_status: "已导入", can_update_stage: false, can_manage_actions: false,
          attachments: [{ name: "resume.pdf", url: "https://team.feishu.cn/wiki/recruitment?table=tbl_resumes&record=rec_resume" }] }],
        total: 1, mailboxes: [{ id: "rec_mail", email: "hr@example.com", can_pull: false }],
        stage_options: [], can_update_stage: false,
      } });
    } else if (url.pathname === "/entry.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else if (url.pathname === "/api/feishu-recruitment/applications") {
      await route.fulfill({ json: { items: [], total: 0, stage_options: [] } });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/entry.js"></script>' });
    }
  });
  await page.goto("http://localhost/");
  await expect(page.getByText("缓存候选人", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "飞书查看resume.pdf", exact: true })).toHaveAttribute(
    "href", "https://team.feishu.cn/wiki/recruitment?table=tbl_resumes&record=rec_resume",
  );
  await page.getByRole("link", { name: "招聘进度", exact: true }).click();
  await expect(page.getByRole("heading", { name: "招聘进度", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "简历收件箱", exact: true }).click();
  await expect.poll(() => reads).toBe(2);
  await expect(page.getByText("缓存候选人", { exact: true })).toBeVisible();
  await expect(page.getByText("正在加载简历…", { exact: true })).toHaveCount(0);
  releaseRefresh();
  await expect(page.getByText("更新候选人", { exact: true })).toBeVisible();
  await expect(page.getByText("缓存候选人", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "刷新列表", exact: true }).click();
  await expect.poll(() => reads).toBe(3);
  expect(freshRequests).toEqual([null, null, "true"]);
});

for (const resource of ["resumes", "applications"] as const) {
  test(`${resource} follow-up opens while the cached list refresh is still pending`, async ({ page }) => {
    let reads = 0;
    let contextReads = 0;
    let releaseRefresh = () => {};
    const refreshGate = new Promise<void>((resolve) => { releaseRefresh = resolve; });
    const applications = { items: [{ id: "rec_app", candidate_name: "缓存候选人", position_title: "研发",
      position_category: "技术", owners: [], stage: "待联系", phase: "进行中", last_followup: "", next_followup_at: null,
      feishu_url: "https://example.feishu.cn", can_update_stage: false, can_manage_actions: true }], total: 1, stage_options: [] };
    const resumes = { items: [{ source_id: "rec_source", mailbox_id: "rec_mail", mailbox_email: "hr@example.com", owners: [],
      received_at: null, filename: "resume.pdf", candidate_name: "缓存候选人", position_title: "研发", position_category: "技术",
      original_position_title: "", parse_status: "已解析", source_status: "已导入", can_update_stage: false,
      can_manage_actions: true, application: { id: "rec_app", stage: "待联系", phase: "进行中" }, attachments: [] }],
      total: 1, mailboxes: [{ id: "rec_mail", email: "hr@example.com", can_pull: false }], stage_options: [], can_update_stage: false };
    await page.route("http://localhost/**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === "/api/feishu-recruitment/auth/me") {
        await route.fulfill({ json: { role: "招聘专员", can_manage_llm: false } });
      } else if (url.pathname === `/api/feishu-recruitment/${resource}`) {
        reads += 1;
        if (reads === 2) await refreshGate;
        await route.fulfill({ json: resource === "resumes" ? resumes : applications });
      } else if (url.pathname === "/api/feishu-recruitment/resumes") {
        await route.fulfill({ json: { ...resumes, items: [], total: 0 } });
      } else if (url.pathname === "/api/feishu-recruitment/applications") {
        await route.fulfill({ json: { ...applications, items: [], total: 0 } });
      } else if (url.pathname.endsWith("/hr-context")) {
        contextReads += 1;
        await route.fulfill({ json: { id: "rec_app", stage: "待联系", phase: "进行中", can_manage: true,
          candidate: { name: "缓存候选人", email: "", phone: "" }, interviews: [], stage_options: [], confirmation_options: [],
          interviewer_options: [], interview_method_options: [], pending_interview_schedule: null, notification_channels: [] } });
      } else if (url.pathname === "/entry.js") {
        await route.fulfill({ contentType: "application/javascript", body: script });
      } else {
        await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/entry.js"></script>' });
      }
    });
    await page.goto(resource === "resumes" ? "http://localhost/" : "http://localhost/applications");
    await expect(page.getByText("缓存候选人", { exact: true })).toBeVisible();
    await page.getByRole("link", { name: resource === "resumes" ? "招聘进度" : "简历收件箱", exact: true }).click();
    await expect(page.getByRole("heading", { name: resource === "resumes" ? "招聘进度" : "简历收件箱", exact: true })).toBeVisible();
    await page.getByRole("link", { name: resource === "resumes" ? "简历收件箱" : "招聘进度", exact: true }).click();
    await expect.poll(() => reads).toBe(2);
    try {
      const followUp = page.getByRole("button", { name: "跟进候选人", exact: true });
      await expect(followUp).toBeEnabled();
      await followUp.click();
      await expect.poll(() => contextReads).toBe(1);
      await expect(page.getByRole("heading", { name: "候选人跟进", exact: true })).toBeVisible();
    } finally {
      releaseRefresh();
    }
  });
}

test("cold inbox requests run while member identity is still loading", async ({ page }) => {
  let memberStarted = false;
  let resumeStarted = false;
  let releaseMember = () => {};
  const memberGate = new Promise<void>((resolve) => { releaseMember = resolve; });
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/feishu-recruitment/auth/me") {
      memberStarted = true;
      await memberGate;
      await route.fulfill({ json: { role: "招聘专员", name: "身份已验证", can_manage_llm: false } });
    } else if (url.pathname === "/api/feishu-recruitment/resumes") {
      resumeStarted = true;
      await route.fulfill({ json: { items: [], total: 0, mailboxes: [{ id: "rec_mail", email: "hr@example.com", can_pull: false }],
        stage_options: [], can_update_stage: false } });
    } else if (url.pathname === "/entry.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/entry.js"></script>' });
    }
  });
  await page.goto("http://localhost/");
  await expect.poll(() => memberStarted).toBe(true);
  await expect.poll(() => resumeStarted).toBe(true);
  await expect(page.getByText("暂无投递记录", { exact: true })).toBeVisible();
  await expect(page.getByText("身份已验证", { exact: true })).toHaveCount(0);
  releaseMember();
  await expect(page.getByText("身份已验证", { exact: true })).toBeVisible();
});

test("a revoked list scope hides cached resumes after the background request is rejected", async ({ page }) => {
  let reads = 0;
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/feishu-recruitment/auth/me") {
      await route.fulfill({ json: { role: "招聘专员", can_manage_llm: false } });
    } else if (url.pathname === "/api/feishu-recruitment/resumes") {
      reads += 1;
      await route.fulfill(reads === 1 ? { json: {
        items: [{ source_id: "rec_source", mailbox_id: "rec_mail", mailbox_email: "hr@example.com", owners: [],
          received_at: null, filename: "resume.pdf", candidate_name: "授权撤回候选人", position_title: "研发",
          position_category: "技术", original_position_title: "", parse_status: "已解析", source_status: "已导入",
          can_update_stage: false, can_manage_actions: false, attachments: [] }], total: 1,
        mailboxes: [{ id: "rec_mail", email: "hr@example.com", can_pull: false }], stage_options: [], can_update_stage: false,
      } } : { status: 403, json: { detail: "scope revoked" } });
    } else if (url.pathname === "/api/feishu-recruitment/applications") {
      await route.fulfill({ json: { items: [], total: 0, stage_options: [] } });
    } else if (url.pathname === "/entry.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/entry.js"></script>' });
    }
  });
  await page.goto("http://localhost/");
  await expect(page.getByText("授权撤回候选人", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: "招聘进度", exact: true }).click();
  await expect(page.getByRole("heading", { name: "招聘进度", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "简历收件箱", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("简历加载失败");
  await expect(page.getByText("授权撤回候选人", { exact: true })).toHaveCount(0);
});

test("a removed candidate context hides its cached details on reopening", async ({ page }) => {
  let reads = 0;
  const applicationFreshRequests: (string | null)[] = [];
  const contextFreshRequests: (string | null)[] = [];
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/feishu-recruitment/auth/me") {
      await route.fulfill({ json: { role: "招聘专员", can_manage_llm: false } });
    } else if (url.pathname === "/api/feishu-recruitment/applications") {
      applicationFreshRequests.push(url.searchParams.get("fresh"));
      await route.fulfill({ json: { items: [{ id: "rec_app", candidate_name: "候选人", position_title: "研发",
        position_category: "技术", owners: [], stage: "待联系", phase: "进行中", last_followup: "", next_followup_at: null,
        feishu_url: "https://example.feishu.cn", can_update_stage: false, can_manage_actions: true }], total: 1, stage_options: [] } });
    } else if (url.pathname.endsWith("/hr-context")) {
      reads += 1;
      contextFreshRequests.push(url.searchParams.get("fresh"));
      await route.fulfill(reads === 1 ? { json: { id: "rec_app", stage: "待联系", phase: "进行中", can_manage: true,
        candidate: { name: "私密缓存姓名", email: "candidate@example.com", phone: "" }, interviews: [],
        stage_options: [], confirmation_options: [], interviewer_options: [], interview_method_options: [],
        pending_interview_schedule: null, notification_channels: [] } } : { status: 404, json: { detail: "应聘已移除" } });
    } else if (url.pathname === "/entry.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/entry.js"></script>' });
    }
  });
  await page.goto("http://localhost/applications");
  await page.getByRole("button", { name: "刷新列表", exact: true }).click();
  await expect.poll(() => applicationFreshRequests.length).toBe(2);
  expect(applicationFreshRequests).toEqual([null, "true"]);
  await page.getByRole("button", { name: "跟进候选人", exact: true }).click();
  await expect(page.getByText("当前阶段 待联系 · 进行中", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "关闭", exact: true }).last().click();
  await page.getByRole("button", { name: "跟进候选人", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("应聘已移除");
  await expect(page.getByText("当前阶段 待联系 · 进行中", { exact: true })).toHaveCount(0);
  await expect(page.getByText("私密缓存姓名", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "重新读取", exact: true }).click();
  await expect.poll(() => reads).toBe(3);
  expect(contextFreshRequests).toEqual([null, null, "true"]);
});
