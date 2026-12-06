import { useEffect, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ApiError, fetchJSON } from "@/lib/api";

const API = "/api/feishu-recruitment";
const SELECT_STYLE = "h-10 rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 text-sm";
const ERROR_STYLE = "rounded-lg bg-[var(--color-danger-soft)] px-4 py-3 text-sm text-red-800";
const SECONDARY = "text-[var(--color-text-secondary)]";
const KIND_LABELS = { interview: "面试邀请", offer: "Offer 录用通知", onboarding: "入职通知" };
const VARIABLE_LABELS: Record<string, string> = {
  candidate_name: "候选人姓名", job_title: "应聘岗位", sender_name: "发件人名称", company_name: "公司名称",
  contact_name: "联系人", contact_phone: "联系电话", interviewer_title: "面试官岗位", meeting_no: "会议号",
  interview_stage: "面试轮次", start_time: "面试开始时间", end_time: "面试结束时间", duration: "面试时长",
  interview_method: "面试方式", location: "面试地点", meeting_url: "会议链接", invite_url: "面试邀请链接",
  interview_mode: "面试形式", interview_details: "面试说明", question_count: "题目数量",
  salary: "薪资", start_date: "入职日期", start_date_cn: "入职日期", work_location: "办公地址",
  issue_date: "通知日期", probation: "试用期", response_url: "Offer 回复链接", expires_at: "回复截止时间", note: "补充说明",
};
type Kind = keyof typeof KIND_LABELS;
type Options = {
  available: boolean;
  reason?: string;
  candidate: { name: string; email: string };
  mailboxes: { id: string; email: string; credentials_configured: boolean }[];
  templates: { id: string; name: string; purpose: string; kind: Kind; version: string; required_variables: string[] }[];
  offer_attachments?: { name: string }[];
};
type EmailPreview = {
  confirmation_id: string;
  expires_in: number;
  kind: Kind;
  channel: "email";
  recipient: { email: string; name: string };
  sender: { email: string; name: string };
  subject: string;
  body: string;
  html: string;
  attachments: { name: string }[];
};
type SendResult = { status: "sent" | "unknown" | "failed"; message_id?: string };

export function FeishuCandidateEmail({ applicationId, expectedStage, interviewId, disabled, onPendingChange, onPreviewChange, onSent }: {
  applicationId: string;
  expectedStage: string | undefined;
  interviewId?: string;
  disabled: boolean;
  onPendingChange: (pending: boolean) => void;
  onPreviewChange: (open: boolean) => void;
  onSent: (notice: { text: string; error?: boolean }) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [kind, setKind] = useState<Kind>("interview");
  const [mailboxId, setMailboxId] = useState("");
  const [templateId, setTemplateId] = useState("");
  const [variables, setVariables] = useState<Record<string, string>>({});
  const [draft, setDraft] = useState<{ mail: EmailPreview; expiresAt: number } | null>(null);
  const [uncertain, setUncertain] = useState(false);
  const options = useQuery({
    queryKey: ["feishu-recruitment", "candidate-email-options", applicationId],
    queryFn: ({ signal }) => fetchJSON<Options>(`${API}/applications/${encodeURIComponent(applicationId)}/candidate-email-options`, { signal }),
    // 收件人面板独立展开时才读取发件配置和模板，保持候选人直达首屏轻量。
    enabled: expanded,
    retry: false,
    gcTime: 0,
  });
  const data = options.data;
  const mailboxes = data?.mailboxes.filter((mailbox) => mailbox.credentials_configured) ?? [];
  const selectedMailbox = mailboxes.find((mailbox) => mailbox.id === mailboxId) ?? mailboxes[0];
  const templates = data?.templates.filter((template) => template.kind === kind) ?? [];
  const template = templates.find((item) => item.id === templateId) ?? templates[0];
  const offerAttachments = data?.offer_attachments ?? [];
  const complete = data?.available && selectedMailbox && template && expectedStage !== undefined
    && data.candidate.email && (kind !== "interview" || interviewId)
    && (kind !== "offer" || offerAttachments.length > 0)
    && template.required_variables.every((name) => variables[name]?.trim());
  const preview = useMutation({
    mutationFn: () => {
      if (!complete || !template || !selectedMailbox) throw new Error("请补齐邮件配置和模板所需信息。");
      return fetchJSON<EmailPreview>(`${API}/applications/${encodeURIComponent(applicationId)}/candidate-emails/preview`, {
        method: "POST",
        body: JSON.stringify({ kind, expected_stage: expectedStage, mailbox_id: selectedMailbox.id, template_id: template.id,
          ...(kind === "interview" ? { interview_id: interviewId } : {}),
          variables: Object.fromEntries(template.required_variables.map((name) => [name, variables[name].trim()])),
        }),
      });
    },
    onSuccess: (mail) => {
      setDraft({ mail, expiresAt: Date.now() + mail.expires_in * 1000 });
      setUncertain(false);
    },
  });
  const send = useMutation({
    mutationFn: () => {
      if (!draft) throw new Error("请先预览候选人邮件。");
      // 结果未知时继续携带原确认编号核对回执，禁止重新预览后换号发送。
      if (!uncertain && Date.now() >= draft.expiresAt) throw new ApiError(409, "邮件预览已过期，请返回重新预览。");
      return fetchJSON<SendResult>(`${API}/applications/${encodeURIComponent(applicationId)}/candidate-emails/send`, {
        method: "POST", body: JSON.stringify({ confirmation_id: draft.mail.confirmation_id }),
      });
    },
    onSuccess: (result) => {
      setUncertain(result.status === "unknown");
      if (result.status === "sent") onSent({ text: `候选人邮件已发送给 ${draft?.mail.recipient.email}。` });
    },
    onError: (error) => {
      // 已收到明确业务拒绝可返回修改；断网和服务器异常保留原确认编号供回执核对。
      if (!(error instanceof ApiError) || error.status >= 500) setUncertain(true);
    },
  });
  const upload = useMutation({
    mutationFn: (file: File) => {
      if (!file.name.toLowerCase().endsWith(".pdf")) throw new Error("请上传已确认录用条款的 PDF 文件。");
      // 原件直接发送给当前应聘记录，文件名使用编码后的请求头，避免混入其他候选人的共享附件。
      return fetchJSON<{ attachments: { name: string }[] }>(`${API}/applications/${encodeURIComponent(applicationId)}/offer-attachment`, {
        method: "POST", headers: { "Content-Type": "application/pdf", "X-File-Name": encodeURIComponent(file.name) }, body: file,
      });
    },
    onSuccess: async () => {
      preview.reset();
      await options.refetch();
    },
  });
  const pending = preview.isPending || send.isPending || upload.isPending;
  useEffect(() => {
    onPendingChange(pending);
  }, [onPendingChange, pending]);
  useEffect(() => {
    onPreviewChange(draft !== null);
  }, [draft, onPreviewChange]);
  useEffect(() => () => {
    onPendingChange(false);
    onPreviewChange(false);
  }, [onPendingChange, onPreviewChange]);

  function resetSelection() {
    setTemplateId("");
    setVariables({});
    preview.reset();
  }

  return (
    <section className="space-y-3" aria-label="候选人邮件">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">候选人邮件</h4>
        {!draft && <Button type="button" variant="secondary" className="px-3 py-1.5 text-xs" disabled={disabled || pending}
          onClick={() => setExpanded(!expanded)}>{expanded ? "收起候选人邮件" : "给候选人发邮件"}</Button>}
      </div>
      {expanded && (draft ? (
        <div className="space-y-4 rounded-xl border border-[var(--color-border-subtle)] p-4 text-sm">
          <h5 className="font-semibold">确认候选人邮件</h5>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2">
            <dt className={SECONDARY}>发件人</dt><dd className="wrap-anywhere">{draft.mail.sender.name} {draft.mail.sender.email}</dd>
            <dt className={SECONDARY}>收件人</dt><dd className="wrap-anywhere">{draft.mail.recipient.name} {draft.mail.recipient.email}</dd>
            <dt className={SECONDARY}>主题</dt><dd className="wrap-anywhere">{draft.mail.subject}</dd>
          </dl>
          <p className="whitespace-pre-wrap wrap-anywhere rounded-lg bg-[var(--color-bg-muted)] p-4 leading-6">{draft.mail.body}</p>
          {draft.mail.html && <details>
            <summary className="cursor-pointer text-sm">查看邮件排版</summary>
            <iframe title="候选人邮件排版预览" sandbox="" referrerPolicy="no-referrer"
              className="mt-3 h-64 w-full rounded-lg border border-[var(--color-border-subtle)] bg-white"
              srcDoc={`<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:">${draft.mail.html}`} />
          </details>}
          {draft.mail.attachments.length > 0 && <div>
            <p className={`mb-1 ${SECONDARY}`}>附件</p>
            <ul className="list-inside list-disc">{draft.mail.attachments.map((file, index) => <li key={index}>{file.name}</li>)}</ul>
          </div>}
          {uncertain && <p role="alert" className={ERROR_STYLE}>发送结果待核实，请核对原邮件回执。当前确认编号已保留。</p>}
          {send.data?.status === "failed" && <p role="alert" className={ERROR_STYLE}>候选人邮件发送失败，请核对发件配置后重试或返回修改。</p>}
          {send.isError && !uncertain && <p role="alert" className={ERROR_STYLE}>{send.error.message}</p>}
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" variant="secondary" disabled={pending || uncertain} onClick={() => { setDraft(null); send.reset(); }}>
              返回修改候选人邮件
            </Button>
            <Button type="button" disabled={pending} onClick={() => send.mutate()}>
              {send.isPending ? "正在核对并发送…" : uncertain ? "核对发送结果" : "确认发送给候选人"}
            </Button>
          </div>
        </div>
      ) : options.isError ? (
        <div className="space-y-3">
          <p role="alert" className={ERROR_STYLE}>{options.error instanceof ApiError ? options.error.message : "候选人邮件配置读取失败。"}</p>
          <Button type="button" variant="secondary" disabled={options.isFetching} onClick={() => void options.refetch()}>重新读取邮件配置</Button>
        </div>
      ) : !data ? <p role="status" className={`text-sm ${SECONDARY}`}>正在读取发件邮箱和飞书邮件模板…</p> : (
        <div className="space-y-3">
          <p className={`text-sm ${SECONDARY}`}>收件人 {data.candidate.name} {data.candidate.email || "尚未填写邮箱"}</p>
          <fieldset disabled={disabled || pending} className="grid gap-3 sm:grid-cols-2">
            <label className="flex flex-col gap-1.5 text-sm">候选人邮件类型
              <select className={SELECT_STYLE} value={kind} onChange={(event) => { setKind(event.target.value as Kind); resetSelection(); }}>
                {Object.entries(KIND_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </label>
            <label className="flex flex-col gap-1.5 text-sm">发件邮箱
              <select className={SELECT_STYLE} value={selectedMailbox?.id ?? ""} onChange={(event) => setMailboxId(event.target.value)}>
                {mailboxes.length === 0 && <option value="">暂无已配置发件邮箱</option>}
                {mailboxes.map((mailbox) => <option key={mailbox.id} value={mailbox.id}>{mailbox.email}</option>)}
              </select>
            </label>
            <label className="flex flex-col gap-1.5 text-sm sm:col-span-2">飞书邮件模板
              <select className={SELECT_STYLE} value={template?.id ?? ""} onChange={(event) => { setTemplateId(event.target.value); setVariables({}); preview.reset(); }}>
                {templates.length === 0 && <option value="">暂无可用模板</option>}
                {templates.map((item) => <option key={item.id} value={item.id}>{item.name} · 版本 {item.version}</option>)}
              </select>
            </label>
            {/* 标签按服务端模板变量显示中文，提交仍保留原变量名，实习薪资单位由明确用途编码确定。 */}
            {template?.required_variables.map((name) => <Input key={name}
              label={name === "salary" && template.purpose === "offer_intern" ? "实习日薪（元/天）" : VARIABLE_LABELS[name] ?? name}
              name={`candidate-email-${name}`} value={variables[name] ?? ""}
              maxLength={10000} onChange={(event) => setVariables({ ...variables, [name]: event.target.value })} />)}
          </fieldset>
          {kind === "offer" && <div className="space-y-2 rounded-xl border border-[var(--color-border-subtle)] p-4 text-sm">
            <p className="font-medium">候选人专属 Offer PDF</p>
            {offerAttachments.length > 0 ? <ul className="list-inside list-disc">
              {offerAttachments.map((file, index) => <li key={index} className="wrap-anywhere">{file.name}</li>)}
            </ul> : <p className={SECONDARY}>请先上传已确认的录用条款 PDF，再预览 Offer 邮件。</p>}
            <label className="flex flex-col gap-2">
              {offerAttachments.length > 0 ? "替换候选人 Offer PDF" : "上传候选人 Offer PDF"}
              <input type="file" accept=".pdf,application/pdf" disabled={disabled || pending} onChange={(event) => {
                const file = event.target.files?.[0];
                if (file) upload.mutate(file);
                event.target.value = "";
              }} className="max-w-full text-sm" />
            </label>
            {upload.isPending && <p role="status" className={SECONDARY}>正在保存 Offer 原件…</p>}
            {upload.isError && <p role="alert" className={ERROR_STYLE}>{upload.error.message}</p>}
          </div>}
          {kind === "interview" && <p className={`text-sm ${SECONDARY}`}>{interviewId
            ? "邮件将使用上方所选面试安排的时间、地点和方式。" : "请先在上方安排并选择面试。"}</p>}
          {!data.available && <p role="alert" className={ERROR_STYLE}>{data.reason || "候选人邮件暂不可用。"}</p>}
          <Button type="button" variant="secondary" disabled={disabled || pending || !complete} onClick={() => { send.reset(); preview.mutate(); }}>
            {preview.isPending ? "正在生成邮件预览…" : "预览候选人邮件"}
          </Button>
          {preview.isError && <p role="alert" className={ERROR_STYLE}>{preview.error instanceof ApiError ? preview.error.message : "邮件预览失败，请重试。"}</p>}
        </div>
      ))}
    </section>
  );
}
