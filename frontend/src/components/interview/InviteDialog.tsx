import { useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy, Check, RefreshCw, XCircle } from "lucide-react";
import { Modal } from "@/components/ui/modal";
import { Button } from "@/components/ui/button";
import { ApiError, fetchJSON } from "@/lib/api";

type InviteEmailPreview = {
  interview_id: string;
  recipient_email: string;
  subject: string;
  text: string;
  html: string | null;
  status: string;
  error: string | null;
  confirmation_required: boolean;
};

/**
 * 发起远程面试成功后的链接 / 邀请展示对话框。
 *
 * 重要:明文 token 只在生成响应里出现一次(DB 只存 sha256),所以这里把
 * 完整 URL 高亮 + 提供复制按钮 + 提示 HR "关闭后不再展示,请立即复制"。
 *
 * 进阶能力(重生 token / 撤销邀请)在调用方传入 onResend / onCancel 时启用,
 * 调用方负责重新弹这个对话框展示新 token,或者关掉弹窗。
 */
export function InviteDialog({
  open,
  invite,
  onClose,
  onResend,
  onCancel,
  interviewId,
}: {
  open: boolean;
  interviewId?: string;
  invite: {
    token: string;
    invite_url: string;
    expires_at: string;
    delivery: string;
    notify_email: string | null;
    invite_email_status: string;
    invite_email_error: string | null;
  } | null;
  onClose: () => void;
  onResend?: () => void;
  onCancel?: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const [emailActionError, setEmailActionError] = useState<string | null>(null);
  const qc = useQueryClient();
  const wantsEmail =
    !!invite && (invite.delivery === "email" || invite.delivery === "both");
  const { data: delivery } = useQuery({
    queryKey: ["interview-invite-delivery", interviewId],
    queryFn: () =>
      fetchJSON<{
        invite_email_status: string;
        invite_email_error: string | null;
      }>(`/api/interviews/${interviewId}/invite`),
    enabled: open && wantsEmail && !!interviewId,
    refetchInterval: (query) => {
      const status = query.state.data?.invite_email_status;
      return status === "queued" || status === "sending" ? 1500 : false;
    },
  });
  const emailStatus = delivery?.invite_email_status ?? invite?.invite_email_status ?? "not_requested";
  const { data: emailPreview, isLoading: emailPreviewLoading } = useQuery<InviteEmailPreview>({
    queryKey: ["interview-invite-email-preview", interviewId],
    queryFn: () =>
      fetchJSON<InviteEmailPreview>(`/api/interviews/${interviewId}/invite-email`),
    enabled:
      open &&
      wantsEmail &&
      !!interviewId &&
      !["queued", "sending"].includes(emailStatus),
  });
  const retryEmail = useMutation({
    mutationFn: () =>
      fetchJSON<InviteEmailPreview>(`/api/interviews/${interviewId}/invite-email/retry`, {
        method: "POST",
      }),
    onSuccess: (preview) => {
      setEmailActionError(null);
      qc.setQueryData(["interview-invite-email-preview", interviewId], preview);
      qc.invalidateQueries({ queryKey: ["interview-invite-delivery", interviewId] });
      qc.invalidateQueries({ queryKey: ["interviews"] });
    },
    onError: (error) =>
      setEmailActionError(error instanceof ApiError ? error.message : "邮件预览生成失败"),
  });
  const sendEmail = useMutation({
    mutationFn: () =>
      fetchJSON(`/api/interviews/${interviewId}/invite-email/send`, {
        method: "POST",
        body: JSON.stringify({ confirmation: "确认发送" }),
      }),
    onSuccess: () => {
      setEmailActionError(null);
      qc.invalidateQueries({ queryKey: ["interview-invite-delivery", interviewId] });
      qc.invalidateQueries({ queryKey: ["interview-invite-email-preview", interviewId] });
      qc.invalidateQueries({ queryKey: ["interviews"] });
    },
    onError: (error) =>
      setEmailActionError(error instanceof ApiError ? error.message : "邮件发送失败"),
  });

  if (!invite) return null;

  const fullUrl = new URL(invite.invite_url, window.location.origin).toString();
  const expiresLocal = new Date(invite.expires_at).toLocaleString("zh-CN");

  function copyUrl() {
    // navigator.clipboard 仅在 secure context (HTTPS / localhost) 可用,
    // 私有化部署常走 http://内网 IP,这里走 execCommand 兜底。
    const done = () => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    };
    if (window.isSecureContext && navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(fullUrl).then(done).catch(legacyCopy);
      return;
    }
    legacyCopy();

    function legacyCopy() {
      const ta = document.createElement("textarea");
      ta.value = fullUrl;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      try {
        if (document.execCommand("copy")) done();
      } catch {
        /* 静默失败 — 用户可以手动选中输入框文本复制 */
      } finally {
        document.body.removeChild(ta);
      }
    }
  }

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="邀请已生成"
      description="将以下链接发给候选人。链接关闭后不再展示,请立即复制保存。"
      width={620}
      footer={
        <>
          {onCancel && (
            <Button
              variant="secondary"
              onClick={onCancel}
              className="!text-[var(--color-danger)] !border-[var(--color-danger-soft)]"
            >
              <XCircle className="w-4 h-4" />
              撤销邀请
            </Button>
          )}
          {onResend && (
            <Button variant="secondary" onClick={onResend}>
              <RefreshCw className="w-4 h-4" />
              重新生成
            </Button>
          )}
          <Button onClick={onClose}>完成</Button>
        </>
      }
    >
      <div className="flex flex-col gap-4 py-2">
        <div className="flex flex-col gap-1.5">
          <span className="text-[13px] font-medium text-[#374151] font-body">
            候选人链接
          </span>
          <div className="flex items-center gap-2">
            <input
              readOnly
              value={fullUrl}
              onFocus={(e) => e.currentTarget.select()}
              className="flex-1 px-3 py-2 rounded-lg bg-[var(--color-bg-muted)] border border-[var(--color-border-subtle)] text-[13px] font-mono"
            />
            <Button
              variant="secondary"
              onClick={copyUrl}
              className="!px-3 !py-2"
              aria-label="复制链接"
            >
              {copied ? (
                <Check className="w-4 h-4 text-[var(--color-success)]" />
              ) : (
                <Copy className="w-4 h-4" />
              )}
              {copied ? "已复制" : "复制"}
            </Button>
          </div>
        </div>

        <div className="grid grid-cols-2 gap-3 text-[12px] font-body">
          <div className="flex flex-col gap-1">
            <span className="text-[var(--color-text-tertiary)]">截止时间</span>
            <span className="text-[var(--color-text-primary)]">
              {expiresLocal}
            </span>
          </div>
          <div className="flex flex-col gap-1">
            <span className="text-[var(--color-text-tertiary)]">送达方式</span>
            <span className="text-[var(--color-text-primary)]">
              {deliveryLabel(invite.delivery)}
              {invite.notify_email ? ` → ${invite.notify_email}` : ""}
            </span>
          </div>
        </div>

        {/* 面试级真实邮件投递状态，不再用 SMTP 配置状态代替发送结果。 */}
        {wantsEmail && (() => {
          const error = delivery?.invite_email_error ?? invite.invite_email_error;
          if (emailStatus === "sent") {
            return (
              <div className="text-[12px] bg-[var(--color-success-soft)] text-[var(--color-success)] p-3 rounded-lg font-body">
                邀请邮件已发送至 {invite.notify_email}。如需再次发送，请先查看下面的预览并明确确认。
              </div>
            );
          }
          if (emailStatus === "failed") {
            return (
              <div className="flex items-center justify-between gap-3 text-[12px] bg-[var(--color-danger-soft)] text-[var(--color-danger)] p-3 rounded-lg font-body">
                <span>邀请邮件发送失败：{error || "未知错误"}</span>
                <Button
                  variant="secondary"
                  onClick={() => retryEmail.mutate()}
                  disabled={!interviewId || retryEmail.isPending}
                  className="shrink-0"
                >
                  {retryEmail.isPending ? "重试中…" : "重试邮件"}
                </Button>
              </div>
            );
          }
          if (emailStatus === "draft") {
            return (
              <div className="text-[12px] bg-[var(--color-info-soft)] text-[var(--color-info)] p-3 rounded-lg font-body">
                邮件尚未发送，请先核对下面的邮件预览。
              </div>
            );
          }
          return (
            <div className="text-[12px] bg-[var(--color-info-soft)] text-[var(--color-info)] p-3 rounded-lg font-body">
              邀请邮件正在发送至 {invite.notify_email}，系统会自动更新结果。
            </div>
          );
        })()}
        {wantsEmail && ["draft", "failed", "sent"].includes(emailStatus) && (
          <div className="flex flex-col gap-3 rounded-lg border border-[var(--color-border-subtle)] bg-[var(--color-bg-canvas)] p-3">
            <div className="text-[12px] font-medium text-[var(--color-text-primary)] font-body">邮件预览</div>
            {emailPreviewLoading && (
              <div className="text-[12px] text-[var(--color-text-tertiary)] font-body">正在加载邮件内容…</div>
            )}
                {emailPreview && (
                  <>
                <div className="grid grid-cols-[64px_1fr] gap-x-3 gap-y-2 text-[12px] font-body">
                  <span className="text-[var(--color-text-tertiary)]">收件人</span>
                  <span className="text-[var(--color-text-primary)]">{emailPreview.recipient_email}</span>
                  <span className="text-[var(--color-text-tertiary)]">主题</span>
                  <span className="text-[var(--color-text-primary)]">{emailPreview.subject}</span>
                </div>
                    <pre className="max-h-64 overflow-auto whitespace-pre-wrap rounded-md bg-[var(--color-bg-muted)] px-3 py-2 text-[12px] leading-6 font-body">{emailPreview.text}</pre>
                {emailPreview.html && (
                  <details>
                    <summary className="cursor-pointer text-[12px] text-[var(--color-text-secondary)] font-body">查看 HTML 内容</summary>
                    <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded-md bg-[var(--color-bg-muted)] px-3 py-2 text-[11px] leading-5">{emailPreview.html}</pre>
                  </details>
                    )}
                    {emailActionError && (
                      <div className="rounded-md bg-[var(--color-danger-soft)] px-3 py-2 text-[12px] text-[var(--color-danger)] font-body">
                        {emailActionError}
                      </div>
                    )}
                    <Button
                  onClick={() => sendEmail.mutate()}
                  disabled={sendEmail.isPending}
                  className="self-end"
                >
                  {sendEmail.isPending
                    ? "提交中…"
                    : emailStatus === "sent"
                      ? "确认再次发送邮件"
                      : "确认发送邮件"}
                </Button>
              </>
            )}
          </div>
        )}
        {!wantsEmail && (
          <div className="text-[12px] bg-[var(--color-warning-soft,#FFF7E6)] text-[var(--color-warning,#B45309)] p-3 rounded-lg font-body border border-[#FCD34D33]">
            当前选择仅生成链接，请复制链接手动发送给候选人。如需自动邮件，可前往{" "}
            <Link to="/settings/smtp" onClick={onClose} className="underline font-medium">
              SMTP 发件
            </Link>{" "}
            配置后重新发起。
          </div>
        )}
      </div>
    </Modal>
  );
}

function deliveryLabel(d: string): string {
  if (d === "email") return "自动邮件";
  if (d === "both") return "邮件 + 链接";
  return "仅链接";
}
