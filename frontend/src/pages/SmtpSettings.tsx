import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Eye, Loader2, Send, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { useConfirm } from "@/components/ui/confirm";
import { ApiError, fetchJSON } from "@/lib/api";
import { formatRelative } from "@/lib/format";
import { useAuth } from "@/lib/auth";

/**
 * 当前登录用户的个人发件 SMTP 配置。
 *
 * 与"邮箱拉取"(IMAP)模块完全独立 — 一个收件、一个发件,各管各的服务器配置。
 * 每位用户最多一条 SMTP 账号,所以这页是单表单(不是列表)。
 *
 * 用途:
 * - 远程面试邀请邮件
 * - 候选人交卷后给 HR 的完成通知
 * - 没配 SMTP 时,发起 remote 面试仍可工作 — 系统降级为"复制链接 HR 自送"
 */

type SmtpAccount = {
  id: string;
  host: string;
  port: number;
  use_tls: boolean;
  username: string;
  from_email: string;
  from_name: string;
  is_enabled: boolean;
  password_masked: string;
  last_tested_at: string | null;
  last_status: string | null;
  last_error: string | null;
};

type EmailTemplate = {
  kind:
    | "interview_invite"
    | "interview_schedule"
    | "interview_schedule_initial"
    | "interview_schedule_second"
    | "interview_schedule_final"
    | "interview_schedule_offline"
    | "offer"
    | "offer_social"
    | "offer_fresh_graduate"
    | "offer_intern";
  subject_template: string;
  text_template: string;
  html_template: string | null;
  allowed_variables: string[];
  is_custom: boolean;
};

const PREVIEW_VALUES: Record<string, string> = {
  candidate_name: "张三",
  job_title: "高级产品经理",
  invite_url: "https://hr.example.com/i/demo",
  expires_at: "2026-09-30 18:00",
  question_count: "8",
  interview_mode: "远程 AI 面试",
  interview_details: "预计用时 30 分钟",
  sender_name: "拾光 HR",
  contact_name: "王老师",
  contact_phone: "13800138000",
  interview_stage: "复试",
  start_time: "2026-09-20 14:00",
  end_time: "2026-09-20 15:00",
  interview_method: "线上",
  location: "线上会议室",
  meeting_url: "https://meeting.example.com/demo",
  meeting_no: "123 456 789",
  duration: "60分钟",
  interviewer_title: "教研总监、学科负责人",
  salary: "20K/月",
  start_date: "2026-10-01",
  start_date_cn: "2026年10月1日",
  issue_date: "2026年9月15日",
  work_location: "北京市朝阳区 / 远程",
  probation: "3 个月",
  response_url: "https://hr.example.com/o/demo",
  note: "欢迎加入团队。",
};

function renderPreview(template: string, kind: EmailTemplate["kind"]): string {
  const values = kind === "interview_schedule_offline" ? {
    ...PREVIEW_VALUES,
    interview_method: "线下",
    location: "北京海淀区海龙大厦H座1426",
    duration: "45分钟",
  } : PREVIEW_VALUES;
  return template.replace(
    /{{\s*([a-z_][a-z0-9_]*)\s*}}/g,
    (_match, variable: string) => values[variable] ?? `{{${variable}}}`,
  );
}

const PROVIDER_PRESETS: {
  label: string;
  host: string;
  port: number;
  use_tls: boolean;
}[] = [
  { label: "Gmail", host: "smtp.gmail.com", port: 587, use_tls: true },
  {
    label: "Outlook / Office 365",
    host: "smtp.office365.com",
    port: 587,
    use_tls: true,
  },
  { label: "QQ 邮箱", host: "smtp.qq.com", port: 587, use_tls: true },
  { label: "163 邮箱", host: "smtp.163.com", port: 465, use_tls: false },
  { label: "腾讯企业邮", host: "smtp.exmail.qq.com", port: 465, use_tls: false },
  { label: "阿里企业邮", host: "smtp.qiye.aliyun.com", port: 465, use_tls: false },
  { label: "自定义", host: "", port: 587, use_tls: true },
];

export function SmtpSettings() {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const { data, isLoading } = useQuery({
    queryKey: ["smtp-account"],
    queryFn: () => fetchJSON<SmtpAccount | null>("/api/smtp/account"),
  });

  const isEdit = data !== null && data !== undefined;

  const [host, setHost] = useState("smtp.gmail.com");
  const [port, setPort] = useState(587);
  const [useTls, setUseTls] = useState(true);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [fromEmail, setFromEmail] = useState("");
  const [fromName, setFromName] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<
    { ok: boolean; msg: string } | null
  >(null);

  // 拉取后回填表单
  useEffect(() => {
    if (data) {
      setHost(data.host);
      setPort(data.port);
      setUseTls(data.use_tls);
      setUsername(data.username);
      setFromEmail(data.from_email);
      setFromName(data.from_name);
      setEnabled(data.is_enabled);
      setPassword("");
    }
    // Intentionally hydrate only when the saved account identity changes;
    // same-id refetches must not wipe unsaved draft fields.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data?.id]);

  const save = useMutation({
    mutationFn: () =>
      fetchJSON<SmtpAccount>("/api/smtp/account", {
        method: "PUT",
        body: JSON.stringify({
          host: host.trim(),
          port,
          use_tls: useTls,
          username: username.trim(),
          password: password.trim() || null,
          from_email: fromEmail.trim(),
          from_name: fromName.trim(),
          is_enabled: enabled,
        }),
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["smtp-account"] });
      setFeedback({ ok: true, msg: "已保存" });
      setPassword("");
    },
    onError: (e) =>
      setError(e instanceof ApiError ? e.message : "保存失败"),
  });

  const test = useMutation({
    mutationFn: () =>
      fetchJSON<{ ok: boolean; message: string }>("/api/smtp/account/test", {
        method: "POST",
      }),
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: ["smtp-account"] });
      setFeedback({ ok: r.ok, msg: r.message });
    },
    onError: (e) =>
      setFeedback({
        ok: false,
        msg: e instanceof ApiError ? e.message : "测试失败",
      }),
  });

  const sendTest = useMutation({
    mutationFn: () =>
      fetchJSON<{ ok: boolean; message: string }>(
        "/api/smtp/account/send-test",
        { method: "POST", body: JSON.stringify({}) },
      ),
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: ["smtp-account"] });
      setFeedback({ ok: r.ok, msg: r.message });
    },
    onError: (e) =>
      setFeedback({
        ok: false,
        msg: e instanceof ApiError ? e.message : "发送测试邮件失败",
      }),
  });

  const del = useMutation({
    mutationFn: () =>
      fetchJSON("/api/smtp/account", { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["smtp-account"] });
      setFeedback({ ok: true, msg: "已删除" });
      setPassword("");
    },
  });

  function applyPreset(p: (typeof PROVIDER_PRESETS)[number]) {
    if (p.host) setHost(p.host);
    setPort(p.port);
    setUseTls(p.use_tls);
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (!host.trim() || !username.trim() || !fromEmail.trim()) {
      setError("SMTP 服务器、用户名、发件人邮箱不能为空");
      return;
    }
    if (!isEdit && !password.trim()) {
      setError("首次创建必须提供密码 / 授权码");
      return;
    }
    if (!fromEmail.includes("@")) {
      setError("发件人邮箱格式错误");
      return;
    }
    setError(null);
    setFeedback(null);
    save.mutate();
  }

  return (
    <main className="p-8 flex flex-col gap-6 max-w-[1200px] mx-auto w-full">
      <div className="flex items-start justify-between gap-4">
        <div className="flex flex-col gap-1.5">
          <h2 className="font-heading font-semibold text-2xl text-[var(--color-text-primary)]">
            SMTP 发件
          </h2>
          <p className="text-sm text-[var(--color-text-secondary)] font-body">
            配置你的 SMTP 后，由你创建的面试、排期和 Offer 会使用这套发件账号
          </p>
        </div>
      </div>

      {isLoading ? (
        <div className="bg-white border border-[var(--color-border-subtle)] rounded-2xl p-12 text-center text-sm text-[var(--color-text-tertiary)] font-body">
          加载中…
        </div>
      ) : (
        <form
          onSubmit={onSubmit}
          className="bg-white border border-[var(--color-border-subtle)] rounded-2xl p-6 flex flex-col gap-4"
        >
          {/* 状态条 */}
          {isEdit && (
            <div className="flex items-center gap-3 text-[12px] font-body">
              {data?.last_status === "ok" && (
                <span className="px-2 py-0.5 rounded-md bg-[var(--color-success-soft)] text-[var(--color-success)] font-medium">
                  ✓ 上次连通正常
                </span>
              )}
              {data?.last_status === "error" && (
                <span className="px-2 py-0.5 rounded-md bg-[var(--color-danger-soft)] text-[var(--color-danger)] font-medium">
                  ✗ 上次失败
                </span>
              )}
              {data?.last_tested_at && (
                <span className="text-[var(--color-text-tertiary)] font-mono">
                  最近测试 {formatRelative(data.last_tested_at)}
                </span>
              )}
              {data?.last_error && (
                <span className="text-[var(--color-danger)] truncate">
                  错误: {data.last_error}
                </span>
              )}
            </div>
          )}

          <div className="flex flex-col gap-1.5">
            <span className="text-[13px] font-medium text-[#374151] font-body">
              常用邮箱预设
            </span>
            <div className="flex flex-wrap gap-1.5">
              {PROVIDER_PRESETS.map((p) => (
                <button
                  key={p.label}
                  type="button"
                  onClick={() => applyPreset(p)}
                  className="px-2.5 py-1 rounded-md bg-[var(--color-bg-subtle)] text-[12px] font-body text-[var(--color-text-secondary)] hover:bg-[var(--color-border-subtle)] transition-colors"
                >
                  {p.label}
                </button>
              ))}
            </div>
          </div>

          <div className="grid grid-cols-[1fr_120px_140px] gap-3">
            <Input
              label="SMTP 服务器"
              value={host}
              onChange={(e) => setHost(e.target.value)}
              placeholder="smtp.gmail.com"
              required
            />
            <Input
              label="端口"
              type="number"
              value={port}
              onChange={(e) => setPort(Number(e.target.value))}
              required
            />
            <div className="flex flex-col gap-1.5">
              <span className="text-[13px] font-medium text-[#374151] font-body">
                加密方式
              </span>
              <button
                type="button"
                onClick={() => setUseTls(!useTls)}
                className={`h-10 rounded-lg border text-sm font-medium font-body transition-colors ${
                  useTls
                    ? "bg-[var(--color-bg-subtle)] border-[var(--color-text-primary)] text-[var(--color-text-primary)]"
                    : "bg-white border-[var(--color-border-subtle)] text-[var(--color-text-secondary)]"
                }`}
              >
                {useTls ? "STARTTLS" : "SSL/TLS"}
              </button>
            </div>
          </div>

          <Input
            label="登录用户名"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            placeholder="noreply@your-company.com"
            required
          />
          <Input
            label={
              isEdit ? "密码 / 授权码 (留空则不变)" : "密码 / 授权码"
            }
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder={isEdit ? data?.password_masked ?? "" : "••••••••"}
            autoComplete="new-password"
          />
          <p className="text-[12px] text-[var(--color-text-tertiary)] font-body -mt-2">
            ⚠️ Gmail / QQ / 163 通常需要使用「授权码」而非登录密码。
          </p>

          <div className="grid grid-cols-2 gap-3">
            <Input
              label="发件人邮箱"
              type="email"
              value={fromEmail}
              onChange={(e) => setFromEmail(e.target.value)}
              placeholder="hr@your-company.com"
              required
            />
            <Input
              label="发件人显示名"
              value={fromName}
              onChange={(e) => setFromName(e.target.value)}
              placeholder="XX 公司 招聘小组"
            />
          </div>

          <label className="flex items-center gap-2 cursor-pointer mt-1">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
              className="w-3.5 h-3.5 rounded border-[var(--color-border-subtle)]"
            />
            <span className="text-[13px] text-[var(--color-text-secondary)] font-body">
              启用 — 关闭后系统不会自动发邮件
            </span>
          </label>

          {error && (
            <div className="text-[13px] text-[var(--color-danger)] bg-[var(--color-danger-soft)] px-3 py-2 rounded-md font-body">
              {error}
            </div>
          )}
          {feedback && (
            <div
              className={`text-[13px] font-body px-3 py-2 rounded-md ${
                feedback.ok
                  ? "bg-[var(--color-success-soft)] text-[var(--color-success)]"
                  : "bg-[var(--color-danger-soft)] text-[var(--color-danger)]"
              }`}
            >
              {feedback.ok ? "✓ " : "✗ "}
              {feedback.msg}
            </div>
          )}

          <div className="flex items-center justify-between border-t border-[var(--color-border-subtle)] pt-4 mt-2">
            {isEdit ? (
              <button
                type="button"
                onClick={async () => {
                  if (
                    await confirm({
                      title: "删除 SMTP 配置?",
                      description: "删除后,远程面试无法自动发邀请邮件,系统会降级为「复制链接 HR 自送」。",
                      tone: "danger",
                      confirmLabel: "删除",
                    })
                  )
                    del.mutate();
                }}
                className="text-[12px] text-[var(--color-text-tertiary)] hover:text-[var(--color-danger)] flex items-center gap-1.5 font-body transition-colors"
              >
                <Trash2 className="w-3.5 h-3.5" />
                删除配置
              </button>
            ) : (
              <span />
            )}
            <div className="flex items-center gap-2">
              {isEdit && (
                <>
                  <Button
                    type="button"
                    variant="secondary"
                    onClick={() => {
                      setFeedback(null);
                      test.mutate();
                    }}
                    disabled={test.isPending}
                  >
                    {test.isPending ? (
                      <Loader2 className="w-4 h-4 animate-spin" />
                    ) : null}
                    测试连通
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    onClick={() => {
                      setFeedback(null);
                      sendTest.mutate();
                    }}
                    disabled={sendTest.isPending}
                  >
                    {sendTest.isPending ? (
                      <Loader2 className="w-4 h-4 animate-spin" />
                    ) : (
                      <Send className="w-4 h-4" />
                    )}
                    发测试邮件
                  </Button>
                </>
              )}
              <Button type="submit" disabled={save.isPending}>
                <CheckCircle2 className="w-4 h-4" />
                {save.isPending ? "保存中…" : "保存"}
              </Button>
            </div>
          </div>
        </form>
      )}

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-2">
        <EmailTemplateEditor kind="interview_invite" title="远程 AI 面试邀请模板" />
        <EmailTemplateEditor kind="interview_schedule_initial" title="线上初试邀请模板" />
        <EmailTemplateEditor kind="interview_schedule_second" title="线上复试邀请模板" />
        <EmailTemplateEditor kind="interview_schedule_final" title="线上终试邀请模板" />
        <EmailTemplateEditor kind="interview_schedule_offline" title="线下面试邀请模板" />
        <EmailTemplateEditor kind="offer_fresh_graduate" title="应届生 Offer 邮件模板" />
        <EmailTemplateEditor kind="offer_social" title="社招 Offer 邮件模板" />
        <EmailTemplateEditor kind="offer_intern" title="实习生 Offer 邮件模板" />
      </div>
    </main>
  );
}

function EmailTemplateEditor({
  kind,
  title,
}: {
  kind: EmailTemplate["kind"];
  title: string;
}) {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const { user } = useAuth();
  const canManage = user?.role === "admin";
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["email-template", kind],
    queryFn: () => fetchJSON<EmailTemplate>(`/api/smtp/templates/${kind}`),
  });
  const [subject, setSubject] = useState("");
  const [text, setText] = useState("");
  const [html, setHtml] = useState("");
  const [feedback, setFeedback] = useState<string | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);

  useEffect(() => {
    if (!data) return;
    setSubject(data.subject_template);
    setText(data.text_template);
    setHtml(data.html_template ?? "");
  }, [data]);

  const save = useMutation({
    mutationFn: () =>
      fetchJSON<EmailTemplate>(`/api/smtp/templates/${kind}`, {
        method: "PUT",
        body: JSON.stringify({
          subject_template: subject,
          text_template: text,
          html_template: html || null,
        }),
      }),
    onSuccess: (result) => {
      qc.setQueryData(["email-template", kind], result);
      setFeedback("模板已保存");
    },
    onError: (error) =>
      setFeedback(error instanceof ApiError ? error.message : "模板保存失败"),
  });
  const reset = useMutation({
    mutationFn: () =>
      fetchJSON(`/api/smtp/templates/${kind}`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["email-template", kind] });
      setFeedback("已恢复默认模板");
    },
  });

  return (
    <section className="bg-white border border-[var(--color-border-subtle)] rounded-2xl p-6 flex flex-col gap-4">
      <div>
        <h3 className="font-heading font-semibold text-base text-[var(--color-text-primary)]">
          {title}
        </h3>
        <p className="mt-1 text-[12px] text-[var(--color-text-tertiary)] font-body">
          支持受控变量；邮件发送时替换，不执行脚本或表达式。
        </p>
      </div>
      {error ? (
        <div role="alert" className="text-sm text-red-600">
          {error instanceof Error ? error.message : "模板加载失败"}
          <button type="button" onClick={() => void refetch()} className="ml-2 underline">重试</button>
        </div>
      ) : isLoading || !data ? (
        <div className="text-sm text-[var(--color-text-tertiary)]">加载中…</div>
      ) : (
        <>
          <div className="flex flex-wrap gap-1.5">
            {data.allowed_variables.map((variable) => (
              <code
                key={variable}
                className="rounded bg-[var(--color-bg-muted)] px-2 py-1 text-[12px] text-[var(--color-text-secondary)]"
              >
                {`{{${variable}}}`}
              </code>
            ))}
          </div>
          <Input
            label="邮件主题"
            readOnly={!canManage}
            value={subject}
            onChange={(event) => setSubject(event.target.value)}
          />
          <label className="flex flex-col gap-1.5">
            <span className="text-[13px] font-medium text-[#374151] font-body">纯文本正文</span>
            <textarea
              value={text}
              readOnly={!canManage}
              onChange={(event) => setText(event.target.value)}
              rows={10}
              className="rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 py-2 text-[12px] font-mono focus:outline-none focus:border-[var(--color-text-primary)]"
            />
          </label>
          <label className="flex flex-col gap-1.5">
            <span className="text-[13px] font-medium text-[#374151] font-body">HTML 正文（可选）</span>
            <textarea
              value={html}
              readOnly={!canManage}
              onChange={(event) => setHtml(event.target.value)}
              rows={10}
              className="rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 py-2 text-[12px] font-mono focus:outline-none focus:border-[var(--color-text-primary)]"
            />
          </label>
          {feedback && (
            <div className="text-[12px] text-[var(--color-text-secondary)]">{feedback}</div>
          )}
          <div className="flex justify-end gap-2">
            {canManage && data.is_custom && (
              <Button
                type="button"
                variant="secondary"
                onClick={async () => {
                  if (
                    await confirm({
                      title: "恢复默认模板?",
                      description: "当前自定义模板将被移除，后续邮件使用系统默认内容。",
                      tone: "danger",
                      confirmLabel: "恢复默认",
                    })
                  ) {
                    reset.mutate();
                  }
                }}
                disabled={reset.isPending}
              >
                恢复默认
              </Button>
            )}
            <Button
              type="button"
              variant="secondary"
              onClick={() => setPreviewOpen(true)}
              disabled={!subject.trim() && !text.trim() && !html.trim()}
            >
              <Eye className="w-4 h-4" />
              预览
            </Button>
            {canManage && <Button
              type="button"
              onClick={() => save.mutate()}
              disabled={!subject.trim() || !text.trim() || save.isPending}
            >
              {save.isPending ? "保存中…" : "保存模板"}
            </Button>}
          </div>
          <Modal
            open={previewOpen}
            onClose={() => setPreviewOpen(false)}
            title={`${title} · 预览`}
            description="以下内容使用示例数据渲染，保存前也可以预览当前编辑内容。"
          >
            <div className="flex flex-col gap-4">
              <div className="flex flex-col gap-1.5">
                <span className="text-[12px] font-medium text-[var(--color-text-secondary)]">邮件主题</span>
                <div className="rounded-lg border border-[var(--color-border-subtle)] bg-[var(--color-bg-muted)] px-3 py-2 text-[13px] text-[var(--color-text-primary)]">
                  {renderPreview(subject, kind) || "（空）"}
                </div>
              </div>
              {html.trim() && (
                <div className="flex flex-col gap-1.5">
                  <span className="text-[12px] font-medium text-[var(--color-text-secondary)]">HTML 正文</span>
                  <iframe
                    sandbox=""
                    srcDoc={renderPreview(html, kind)}
                    title={`${title} HTML 预览`}
                    className="w-full h-[360px] rounded-lg border border-[var(--color-border-subtle)] bg-white"
                  />
                </div>
              )}
              <div className="flex flex-col gap-1.5">
                <span className="text-[12px] font-medium text-[var(--color-text-secondary)]">纯文本正文</span>
                <pre className="max-h-[360px] overflow-y-auto whitespace-pre-wrap rounded-lg border border-[var(--color-border-subtle)] bg-[var(--color-bg-muted)] px-3 py-2 text-[12px] leading-relaxed text-[var(--color-text-secondary)]">
                  {renderPreview(text, kind) || "（空）"}
                </pre>
              </div>
            </div>
          </Modal>
        </>
      )}
    </section>
  );
}
