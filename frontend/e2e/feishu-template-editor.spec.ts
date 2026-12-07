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
      import { FeishuOfferTemplates } from "@/pages/FeishuRecruitmentBusiness";
      createRoot(document.getElementById("root")).render(
        <QueryClientProvider client={new QueryClient()}><FeishuOfferTemplates /></QueryClientProvider>
      );`, resolveDir: root, loader: "tsx" },
    tsconfig: `${root}/tsconfig.json`, bundle: true, write: false, format: "iife", jsx: "automatic",
    define: { "process.env.NODE_ENV": '"test"' },
  });
  script = bundled.outputFiles[0].text;
});

async function openTemplates(page: Page) {
  const saves: Record<string, unknown>[] = [];
  let template = {
    record_id: "rec_template",
    fields: {
      模板名称: "社招 Offer", 用途编码: "offer_social", 版本: "2", 发布状态: "已发布", 可发送: true,
      实际发送主题: "录用通知 {{candidate_name}}", 正文纯文本: "{{candidate_name}}，欢迎加入。",
      正文HTML: "<p>{{candidate_name}}，欢迎加入。</p>", 允许变量: '["candidate_name"]', 必填变量: "[]",
    },
  };
  await page.route("http://localhost/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/feishu-recruitment/templates/rec_template" && route.request().method() === "PATCH") {
      const body = route.request().postDataJSON();
      saves.push(body);
      template = { ...template, fields: {
        ...template.fields, 模板名称: body.name ?? template.fields.模板名称,
        实际发送主题: body.subject ?? template.fields.实际发送主题,
        正文纯文本: body.body ?? template.fields.正文纯文本,
        正文HTML: body.body === undefined ? template.fields.正文HTML : "", 版本: "3",
      } };
      await route.fulfill({ json: template });
    } else if (url.pathname === "/api/feishu-recruitment/templates") {
      await route.fulfill({ json: { items: [template], can_edit: true,
        options: { 发布状态: ["迁入待核对", "草稿", "已发布", "停用"] } } });
    } else if (url.pathname === "/entry.js") {
      await route.fulfill({ contentType: "application/javascript", body: script });
    } else {
      await route.fulfill({ contentType: "text/html", body: '<div id="root"></div><script src="/entry.js"></script>' });
    }
  });
  await page.goto("http://localhost/settings/offer-templates");
  await page.getByRole("button", { name: "编辑", exact: true }).click();
  return saves;
}

test("published Feishu email template can be revised while version and purpose stay controlled", async ({ page }) => {
  const saves = await openTemplates(page);
  await expect(page.getByLabel("模板名称", { exact: true })).toHaveJSProperty("readOnly", false);
  await expect(page.getByLabel("实际发送主题", { exact: true })).toHaveJSProperty("readOnly", false);
  await expect(page.getByLabel("纯文本正文", { exact: true })).toHaveJSProperty("readOnly", false);
  await expect(page.getByLabel("用途编码", { exact: true })).toHaveJSProperty("readOnly", true);
  await expect(page.getByLabel("版本", { exact: true })).toHaveJSProperty("readOnly", true);

  await page.getByLabel("实际发送主题", { exact: true }).fill("新版录用通知 {{candidate_name}}");
  await page.getByLabel("纯文本正文", { exact: true }).fill("{{candidate_name}}，请查收新版录用通知。");
  await page.getByRole("button", { name: "保存到飞书", exact: true }).click();

  await expect(page.getByRole("status")).toContainText("邮件模板已保存");
  expect(saves).toEqual([{
    subject: "新版录用通知 {{candidate_name}}",
    body: "{{candidate_name}}，请查收新版录用通知。",
    expected_version: "2",
  }]);
  await expect(page.getByRole("cell", { name: "3", exact: true })).toBeVisible();
});
