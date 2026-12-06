import { expect, test, type Page } from "@playwright/test";
import { build } from "esbuild";
import { fileURLToPath } from "node:url";

let script = "";
test.use({ channel: "chrome" });
const confirmationId = "a".repeat(40);
const templates = [
  { id: "rec_interview_template", name: "线上初试邀请", purpose: "interview_schedule_initial", kind: "interview", version: "1", required_variables: ["contact_name", "contact_phone", "interviewer_title", "meeting_no"] },
  { id: "rec_offer_template", name: "正式录用邮件", purpose: "offer_social", kind: "offer", version: "2", required_variables: ["salary"] },
  { id: "rec_intern_template", name: "实习录用邮件", purpose: "offer_intern", kind: "offer", version: "1", required_variables: ["salary", "start_date_cn", "work_location"] },
  { id: "rec_onboarding_template", name: "报到通知", purpose: "报到用途值", kind: "onboarding", version: "1", required_variables: [] },
];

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
          <FeishuHRActions target={{ applicationId: "rec_app", candidateName: "候选人", expectedStage: "待面试" }}
            onClose={() => {}} onResult={(notice) => { document.getElementById("result").textContent = notice.text; }} />
        </QueryClientProvider>
      );`, resolveDir: root, loader: "tsx" },
    tsconfig: `${root}/tsconfig.json`, bundle: true, write: false, format: "iife", jsx: "automatic",
    define: { "process.env.NODE_ENV": '"test"' },
  });
  script = bundled.outputFiles[0].text;
});

async function openMail(page: Page, sendResults: ("sent" | "unknown" | "failed" | "network" | "rejected")[] = ["sent"], available = true) {
  const requests: { options: number; preview: Record<string, unknown>[]; send: Record<string, unknown>[];
    uploads: { contentType: string; name: string; data: Buffer | null }[] } = { options: 0, preview: [], send: [], uploads: [] };
  let offerAttachments: { name: string }[] | undefined;
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/hr-context")) {
      await route.fulfill({ json: {
        id: "rec_app", stage: "待面试", phase: "进行中", can_manage: true,
        candidate: { name: "候选人", email: "candidate@example.com", phone: "" },
        interviews: [{ id: "rec_interview", start_at: 1796608800000, end_at: 1796612400000,
          method: "线上", location: "会议室", status: "已安排", result: "待反馈", confirmation: "未确认", interviewers: [] }],
        stage_options: ["待面试"], confirmation_options: ["未确认", "确认参加", "不参加"], interviewer_options: [],
        interview_method_options: ["线上"], pending_interview_schedule: null,
        notification_channels: [{ channel: "feishu_group", available: true }],
      } });
    } else if (url.pathname.endsWith("/candidate-email-options")) {
      requests.options += 1;
      await route.fulfill({ json: { available, reason: available ? "" : "请先配置 SMTP 发件授权",
        mailboxes: [{ id: "rec_sender", email: "hr@example.com", credentials_configured: available }],
        templates, candidate: { name: "候选人", email: "candidate@example.com" },
        ...(offerAttachments ? { offer_attachments: offerAttachments } : {}) } });
    } else if (url.pathname.endsWith("/offer-attachment")) {
      const headers = route.request().headers();
      requests.uploads.push({ contentType: headers["content-type"], name: headers["x-file-name"], data: route.request().postDataBuffer() });
      offerAttachments = [{ name: decodeURIComponent(headers["x-file-name"]) }];
      await route.fulfill({ json: { attachments: offerAttachments } });
    } else if (url.pathname.endsWith("/candidate-emails/preview")) {
      const body = route.request().postDataJSON();
      requests.preview.push(body);
      await route.fulfill({ json: { confirmation_id: confirmationId, expires_in: 600, kind: body.kind, channel: "email",
        recipient: { email: "candidate@example.com", name: "候选人" }, sender: { email: "hr@example.com", name: "招聘团队" },
        subject: "拾光伴学面试邀请", body: "请于约定时间参加面试。", html: "<p>候选人您好，请参加面试。</p>", attachments: [{ name: "面试须知.pdf" }] } });
    } else if (url.pathname.endsWith("/candidate-emails/send")) {
      requests.send.push(route.request().postDataJSON());
      const result = sendResults[Math.min(requests.send.length - 1, sendResults.length - 1)];
      if (result === "network") await route.abort("connectionfailed");
      else if (result === "rejected") await route.fulfill({ status: 409, json: { detail: "邮件内容已变化，请重新预览" } });
      else await route.fulfill({ json: { status: result, ...(result === "sent" ? { message_id: "smtp_sent" } : {}) } });
    } else if (url.pathname === "/entry.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><div id="result"></div><script src="/entry.js"></script>' });
    }
  });
  await page.goto("http://localhost/");
  await expect(page.getByRole("heading", { name: "候选人跟进", exact: true })).toBeVisible();
  await expect(page.getByText("当前阶段 待面试 · 进行中")).toBeVisible();
  expect(requests.options).toBe(0);
  await page.getByRole("button", { name: "给候选人发邮件", exact: true }).click();
  return requests;
}

async function previewInterview(page: Page) {
  await page.getByLabel("联系人", { exact: true }).fill("招聘同事");
  await page.getByLabel("联系电话", { exact: true }).fill("13800000000");
  await page.getByLabel("面试官岗位", { exact: true }).fill("研发负责人");
  await page.getByLabel("会议号", { exact: true }).fill("123456");
  await page.getByRole("button", { name: "预览候选人邮件", exact: true }).click();
  await expect(page.getByText("拾光伴学面试邀请", { exact: true })).toBeVisible();
}

test("candidate invitation uses the selected Feishu template and shows real recipients before send", async ({ page }) => {
  const requests = await openMail(page);
  await expect(page.getByRole("heading", { name: "发送内部群通知", exact: true })).toBeVisible();
  await expect(page.getByLabel("飞书邮件模板")).toHaveValue("rec_interview_template");
  await expect(page.getByLabel("飞书邮件模板").getByRole("option")).toHaveCount(1);
  await previewInterview(page);
  expect(requests.preview[0]).toEqual({ kind: "interview", expected_stage: "待面试", mailbox_id: "rec_sender",
    template_id: "rec_interview_template", interview_id: "rec_interview", variables: {
      contact_name: "招聘同事", contact_phone: "13800000000", interviewer_title: "研发负责人", meeting_no: "123456" } });
  await expect(page.getByText("hr@example.com", { exact: false })).toBeVisible();
  await expect(page.getByText("candidate@example.com", { exact: false })).toBeVisible();
  await expect(page.getByText("面试须知.pdf", { exact: true })).toBeVisible();
  expect(requests.send).toHaveLength(0);
  await page.getByRole("button", { name: "确认发送给候选人", exact: true }).click();
  await expect(page.locator("#result")).toContainText("候选人邮件已发送");
  expect(requests.send).toEqual([{ confirmation_id: confirmationId }]);
});

test("Offer selects the server-defined template kind and submits only its required variables", async ({ page }) => {
  const requests = await openMail(page);
  await page.getByLabel("候选人邮件类型").selectOption("offer");
  await expect(page.getByLabel("飞书邮件模板")).toHaveValue("rec_offer_template");
  await expect(page.getByLabel("联系人", { exact: true })).toHaveCount(0);
  await page.getByLabel("薪资", { exact: true }).fill("按双方确认的录用条款");
  await expect(page.getByRole("button", { name: "预览候选人邮件", exact: true })).toBeDisabled();
  await page.getByLabel("上传候选人 Offer PDF", { exact: true }).setInputFiles({ name: "候选人录用条款.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\nOffer terms") });
  await expect(page.getByText("候选人录用条款.pdf", { exact: true })).toBeVisible();
  expect(requests.uploads).toEqual([{ contentType: "application/pdf", name: encodeURIComponent("候选人录用条款.pdf"), data: Buffer.from("%PDF-1.7\nOffer terms") }]);
  await page.getByRole("button", { name: "预览候选人邮件", exact: true }).click();
  await expect.poll(() => requests.preview.length).toBe(1);
  expect(requests.preview[0]).toEqual({ kind: "offer", expected_stage: "待面试", mailbox_id: "rec_sender",
    template_id: "rec_offer_template", variables: { salary: "按双方确认的录用条款" } });
});

test("intern Offer variables have business labels while preserving their request keys", async ({ page }) => {
  await openMail(page);
  await page.getByLabel("候选人邮件类型").selectOption("offer");
  await page.getByLabel("飞书邮件模板").selectOption("rec_intern_template");
  await expect(page.getByLabel("实习日薪（元/天）", { exact: true })).toBeVisible();
  await expect(page.getByLabel("入职日期", { exact: true })).toBeVisible();
  await expect(page.getByLabel("办公地址", { exact: true })).toBeVisible();
  await expect(page.locator('[name="candidate-email-salary"]')).toHaveAttribute("id", "candidate-email-salary");
});

test("Offer attachment can be replaced while interview mail remains independent", async ({ page }) => {
  const requests = await openMail(page);
  await page.getByLabel("候选人邮件类型").selectOption("offer");
  await page.getByLabel("上传候选人 Offer PDF", { exact: true }).setInputFiles({ name: "初稿.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\nfirst") });
  await expect(page.getByText("初稿.pdf", { exact: true })).toBeVisible();
  await page.getByLabel("替换候选人 Offer PDF", { exact: true }).setInputFiles({ name: "确认版.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\nfinal") });
  await expect(page.getByText("确认版.pdf", { exact: true })).toBeVisible();
  await expect(page.getByText("初稿.pdf", { exact: true })).toHaveCount(0);
  expect(requests.uploads).toHaveLength(2);
  await page.getByLabel("候选人邮件类型").selectOption("interview");
  await previewInterview(page);
  expect(requests.preview[0].kind).toBe("interview");
});

for (const first of ["unknown", "network"] as const) {
  test(`candidate email ${first} keeps the same confirmation when checking delivery`, async ({ page }) => {
    const requests = await openMail(page, [first, "sent"]);
    await previewInterview(page);
    await page.getByRole("button", { name: "确认发送给候选人", exact: true }).click();
    await expect(page.getByRole("button", { name: "核对发送结果", exact: true })).toBeEnabled();
    await expect(page.getByRole("button", { name: "返回修改候选人邮件", exact: true })).toBeDisabled();
    await page.getByRole("button", { name: "核对发送结果", exact: true }).click();
    await expect(page.locator("#result")).toContainText("候选人邮件已发送");
    expect(requests.preview).toHaveLength(1);
    expect(requests.send).toEqual([{ confirmation_id: confirmationId }, { confirmation_id: confirmationId }]);
  });
}

test("missing sender authorization shows the server reason and prevents preview", async ({ page }) => {
  const requests = await openMail(page, ["sent"], false);
  await expect(page.getByText("请先配置 SMTP 发件授权", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "预览候选人邮件", exact: true })).toBeDisabled();
  expect(requests.preview).toHaveLength(0);
});

for (const result of ["failed", "rejected"] as const) {
  test(`confirmed candidate email ${result} allows returning to the form`, async ({ page }) => {
    const requests = await openMail(page, [result]);
    await previewInterview(page);
    await page.getByRole("button", { name: "确认发送给候选人", exact: true }).click();
    await expect.poll(() => requests.send.length).toBe(1);
    await expect(page.getByRole("button", { name: "返回修改候选人邮件", exact: true })).toBeEnabled();
    await page.getByRole("button", { name: "返回修改候选人邮件", exact: true }).click();
    await expect(page.getByLabel("联系人", { exact: true })).toHaveValue("招聘同事");
    expect(requests.preview).toHaveLength(1);
  });
}
