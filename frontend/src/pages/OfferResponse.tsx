import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router-dom";
import { Briefcase, CalendarDays, CheckCircle2, MapPin, XCircle } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ApiError, fetchJSON } from "@/lib/api";

type PublicOffer = {
  candidate_name: string;
  company_name: string;
  job_title: string;
  salary: string | null;
  start_date: string | null;
  work_location: string | null;
  probation: string | null;
  note: string | null;
  status: string;
  expires_at: string | null;
  responded_at: string | null;
};

export function OfferResponse() {
  const { token = "" } = useParams<{ token: string }>();
  const queryClient = useQueryClient();
  const [feedback, setFeedback] = useState("");
  const { data, isLoading, error } = useQuery({
    queryKey: ["public-offer", token],
    queryFn: () => fetchJSON<PublicOffer>(`/api/o/${token}`),
    retry: false,
  });
  const decide = useMutation({
    mutationFn: (decision: "accepted" | "rejected") =>
      fetchJSON<PublicOffer>(`/api/o/${token}/decision`, {
        method: "POST",
        body: JSON.stringify({ decision, note: feedback || null }),
      }),
    onSuccess: (offer) => {
      // 确认接口已返回最新状态，直接更新页面，避免依赖第二次请求才展示提交结果。
      queryClient.setQueryData(["public-offer", token], offer);
      setFeedback("");
    },
  });

  return (
    <main className="min-h-screen bg-[var(--color-bg-canvas)] px-4 py-12">
      <div className="mx-auto flex w-full max-w-[720px] flex-col gap-6 rounded-2xl border border-[var(--color-border-subtle)] bg-white p-8 shadow-sm">
        {isLoading && <div className="text-sm text-[var(--color-text-tertiary)]">加载中…</div>}
        {error && (
          <div className="rounded-xl bg-[var(--color-danger-soft)] p-4 text-sm text-[var(--color-danger)]">
            {error instanceof ApiError ? error.message : "Offer 链接无法打开"}
          </div>
        )}
        {data && (
          <>
            <header className="flex flex-col gap-2 border-b border-[var(--color-border-subtle)] pb-6">
              <span className="text-sm text-[var(--color-text-secondary)]">{data.company_name}</span>
              <h1 className="font-heading text-3xl font-semibold text-[var(--color-text-primary)]">录用通知</h1>
              <p className="text-sm text-[var(--color-text-secondary)]">{data.candidate_name}，我们诚挚邀请你加入。</p>
            </header>
            <section className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <Info icon={Briefcase} label="岗位" value={data.job_title} />
              <Info icon={CheckCircle2} label="薪酬" value={data.salary || "面议"} />
              <Info icon={CalendarDays} label="入职日期" value={data.start_date ? new Date(data.start_date).toLocaleDateString("zh-CN") : "待协商"} />
              <Info icon={MapPin} label="工作地点" value={data.work_location || "待协商"} />
              <Info icon={CalendarDays} label="试用期" value={data.probation || "按公司制度执行"} />
              <Info icon={CalendarDays} label="有效期" value={data.expires_at ? new Date(data.expires_at).toLocaleString("zh-CN") : "—"} />
            </section>
            {data.note && <div className="whitespace-pre-wrap rounded-xl bg-[var(--color-bg-muted)] p-4 text-sm text-[var(--color-text-secondary)]">{data.note}</div>}
            {data.status === "sent" ? (
              <>
                <textarea value={feedback} onChange={(e) => setFeedback(e.target.value)} rows={3} placeholder="可选：填写反馈或拒绝原因" className="rounded-lg border border-[var(--color-border-subtle)] px-3 py-2 text-sm" />
                {decide.error && <div className="text-sm text-[var(--color-danger)]">{decide.error instanceof ApiError ? decide.error.message : "提交失败"}</div>}
                <div className="flex justify-end gap-3">
                  <Button variant="secondary" onClick={() => decide.mutate("rejected")} disabled={decide.isPending}><XCircle className="h-4 w-4" />{decide.isPending && decide.variables === "rejected" ? "提交中…" : "拒绝"}</Button>
                  <Button onClick={() => decide.mutate("accepted")} disabled={decide.isPending}><CheckCircle2 className="h-4 w-4" />{decide.isPending && decide.variables === "accepted" ? "提交中…" : "接受 Offer"}</Button>
                </div>
              </>
            ) : (
              <div className="rounded-xl bg-[var(--color-success-soft)] p-4 text-sm text-[var(--color-success)]">
                {data.status === "accepted" ? "你已接受该 Offer。" : data.status === "rejected" ? "你已拒绝该 Offer。" : "该 Offer 当前不可响应。"}
              </div>
            )}
          </>
        )}
      </div>
    </main>
  );
}

function Info({ icon: Icon, label, value }: { icon: typeof Briefcase; label: string; value: string }) {
  return (
    <div className="flex items-start gap-3 rounded-xl border border-[var(--color-border-subtle)] p-4">
      <Icon className="mt-0.5 h-4 w-4 text-[var(--color-text-tertiary)]" />
      <div><div className="text-xs text-[var(--color-text-tertiary)]">{label}</div><div className="mt-1 text-sm text-[var(--color-text-primary)]">{value}</div></div>
    </div>
  );
}
