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
      import { FeishuMailboxSettings } from "@/pages/FeishuRecruitmentSettings";
      createRoot(document.getElementById("root")).render(
        <QueryClientProvider client={new QueryClient()}>
          <BrowserRouter><FeishuMailboxSettings /></BrowserRouter>
        </QueryClientProvider>
      );`, resolveDir: root, loader: "tsx" },
    tsconfig: `${root}/tsconfig.json`, bundle: true, write: false, format: "iife", jsx: "automatic",
    define: { "process.env.NODE_ENV": '"test"' },
  });
  script = bundled.outputFiles[0].text;
});

async function openSettings(page: Page, configured = false, loadError = false) {
  const requests: string[] = [];
  const saves: Record<string, unknown>[] = [];
  let configuration = {
    id: "rec_mail", email: "mine@example.com", smtp_host: configured ? "smtp.example.com" : "",
    smtp_port: 465, encryption: "ssl", username: configured ? "mine@example.com" : "",
    from_email: "mine@example.com", from_name: "", credentials_configured: configured,
  };
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/feishu-recruitment/mailboxes/rec_mail/smtp/test") {
      requests.push("test-smtp");
      await route.fulfill({ json: { ok: true, message: "SMTP 连接成功" } });
    } else if (url.pathname === "/api/feishu-recruitment/mailboxes/rec_mail/smtp") {
      if (route.request().method() === "PUT") {
        requests.push("save-smtp");
        const body = route.request().postDataJSON();
        saves.push(body);
        configuration = {
          ...configuration, smtp_host: body.smtp_host, smtp_port: body.smtp_port, encryption: body.encryption,
          username: body.username, from_email: body.from_email, from_name: body.from_name, credentials_configured: true,
        };
        await route.fulfill({ json: configuration });
      } else {
        requests.push("get-smtp");
        await route.fulfill(loadError
          ? { status: 503, json: { detail: "SMTP 配置暂未就绪" } }
          : { json: configuration });
      }
    } else if (url.pathname === "/api/feishu-recruitment/mailboxes") {
      await route.fulfill({ json: { items: [{
        id: "rec_mail", email: "mine@example.com", imap_host: "imap.example.com", imap_port: 993,
        folder: "INBOX", sender_allowlist: "cv@example.com", sync_start_date: "2026-12-01",
        owners: [{ id: "ou_me", name: "本人" }], is_enabled: true, automatic: true, interval_seconds: 300,
        credentials_configured: true, worker_ready: false, can_edit: true, configuration_writable: true,
        can_pull: false, connection_status: "已配置", feishu_url: "https://example.feishu.cn", last_run: null,
      }], members: [{ id: "ou_me", name: "本人" }] } });
    } else if (url.pathname === "/entry.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/entry.js"></script>' });
    }
  });
  await page.goto("http://localhost/settings/email");
  await expect(page.getByRole("button", { name: "发件配置", exact: true })).toBeVisible();
  return { requests, saves };
}

test("SMTP editor loads on demand, saves credentials without echo and tests the saved configuration", async ({ page }) => {
  const { requests, saves } = await openSettings(page);
  expect(requests).toEqual([]);
  await page.getByRole("button", { name: "发件配置", exact: true }).click();
  await expect(page.getByLabel("发件邮箱", { exact: true })).toHaveValue("mine@example.com");
  await expect(page.getByLabel("发件邮箱", { exact: true })).toHaveJSProperty("readOnly", true);
  await expect(page.getByRole("button", { name: "测试已保存配置", exact: true })).toBeDisabled();
  await page.getByLabel("SMTP 主机", { exact: true }).fill("smtp.example.com");
  await page.getByLabel("SMTP 登录账号", { exact: true }).fill("mine@example.com");
  await page.getByLabel("发件名称", { exact: true }).fill("拾光招聘");
  await page.getByLabel("SMTP 客户端授权码 / 专用密码", { exact: true }).fill("test-smtp-credential");
  await page.getByRole("button", { name: "保存发件配置", exact: true }).click();
  await expect(page.getByRole("status")).toContainText("发件配置已保存到飞书");
  await expect(page.getByLabel("SMTP 客户端授权码 / 专用密码", { exact: true })).toHaveValue("");
  expect(saves).toEqual([{
    smtp_host: "smtp.example.com", smtp_port: 465, encryption: "ssl", username: "mine@example.com",
    from_email: "mine@example.com", from_name: "拾光招聘", password: "test-smtp-credential",
  }]);
  await page.getByRole("button", { name: "测试已保存配置", exact: true }).click();
  await expect(page.getByText("SMTP 连接成功", { exact: true })).toBeVisible();
  expect(requests).toEqual(["get-smtp", "save-smtp", "test-smtp"]);
});

test("SMTP editor preserves an existing secret when saving a blank password", async ({ page }) => {
  const { saves } = await openSettings(page, true);
  await page.getByRole("button", { name: "发件配置", exact: true }).click();
  await page.getByLabel("发件名称", { exact: true }).fill("拾光招聘");
  await page.getByRole("button", { name: "保存发件配置", exact: true }).click();
  await expect(page.getByText("发件配置已保存到飞书，可测试已保存的连接。", { exact: true })).toBeVisible();
  expect(saves).toHaveLength(1);
  expect(saves[0]).toMatchObject({ password: "", from_name: "拾光招聘", encryption: "ssl", smtp_port: 465 });
});

test("SMTP configuration load failure offers retry without an editable form", async ({ page }) => {
  await openSettings(page, false, true);
  await page.getByRole("button", { name: "发件配置", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("SMTP 配置暂未就绪");
  await expect(page.getByRole("button", { name: "重新读取", exact: true })).toBeVisible();
  await expect(page.getByLabel("SMTP 主机", { exact: true })).toHaveCount(0);
});
