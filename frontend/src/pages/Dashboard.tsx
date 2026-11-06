import { useState } from "react";
import { ArrowUpRight, Briefcase, Loader2, RefreshCw } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Empty } from "@/components/ui/empty";
import { fetchJSON } from "@/lib/api";

type RecruitmentSummary = {
  month: string;
  totals: {
    required_headcount: number;
    monthly_target: number;
    resumes: number;
    interview_candidates: number;
    interview_rounds: number;
    onboarded: number;
    completion_percentage: number | null;
  };
  jobs: {
    id: string;
    title: string;
    required_headcount: number | null;
    monthly_target: number | null;
    resumes: number;
    interview_candidates: number;
    interview_rounds: number;
    onboarded: number;
    completion_percentage: number | null;
  }[];
  unclassified_resumes: number;
  unassigned_onboarded: number;
};

function beijingMonth(): string {
  // 月目标与入职统计以北京时间自然月为准，不使用浏览器所在时区。
  const parts = new Intl.DateTimeFormat("en", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
  }).formatToParts(new Date());
  return `${parts.find((part) => part.type === "year")!.value}-${parts.find((part) => part.type === "month")!.value}`;
}

function formatCount(value: number): string {
  return value.toLocaleString("zh-CN");
}

function formatCompletion(value: number | null): string {
  return value === null ? "未设置" : `${value.toLocaleString("zh-CN", { maximumFractionDigits: 1 })}%`;
}

export function Dashboard() {
  const [month, setMonth] = useState(beijingMonth);
  const currentMonth = beijingMonth();
  const summary = useQuery({
    queryKey: ["recruitment", "summary", month],
    queryFn: () => fetchJSON<RecruitmentSummary>(`/api/recruitment/summary?month=${month}`),
  });
  const data = summary.data;
  const monthLabel = `${month.slice(0, 4)} 年 ${Number(month.slice(5))} 月`;

  return (
    <main className="p-4 sm:p-8 flex flex-col gap-6 max-w-[1440px] mx-auto w-full min-w-0 font-body">
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex flex-col gap-2">
          <h2 className="font-heading font-semibold text-2xl text-[var(--color-text-primary)]">
            招聘概览
          </h2>
          <p className="text-sm text-[var(--color-text-secondary)]">
            查看招聘需求、月度目标与各岗位进展。
          </p>
        </div>
        <Link
          to="/demands"
          className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--color-border-subtle)] bg-white px-4 py-2.5 text-sm font-medium text-[var(--color-text-primary)] hover:bg-[var(--color-bg-subtle)] transition-colors"
        >
          管理招聘需求与目标
          <ArrowUpRight className="h-4 w-4" />
        </Link>
      </header>

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-3">
          <label className="inline-flex items-center gap-2 text-sm text-[var(--color-text-secondary)]">
            统计月份
            <input
              type="month"
              value={month}
              min="0002-01"
              max="9998-12"
              onChange={(event) => setMonth(event.target.value || currentMonth)}
              className="h-9 rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 text-sm text-[var(--color-text-primary)] focus:outline-none focus:border-[var(--color-text-primary)]"
            />
          </label>
          {month !== currentMonth && (
            <button
              type="button"
              onClick={() => setMonth(currentMonth)}
              className="text-sm text-[var(--color-text-secondary)] hover:text-[var(--color-text-primary)]"
            >
              回到本月
            </button>
          )}
          <span className="text-xs text-[var(--color-text-tertiary)]">
            月目标与入职按月统计，简历与面试为累计数据。
          </span>
        </div>
        <button
          type="button"
          onClick={() => summary.refetch()}
          disabled={summary.isFetching}
          aria-label="刷新招聘概览"
          title="刷新招聘概览"
          className="inline-flex h-9 w-9 items-center justify-center rounded-lg text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-subtle)] disabled:opacity-50"
        >
          <RefreshCw className={`h-4 w-4 ${summary.isFetching ? "animate-spin" : ""}`} />
        </button>
      </div>

      {summary.isPending ? (
        <div role="status" className="flex items-center justify-center gap-2 rounded-2xl border border-[var(--color-border-subtle)] bg-white py-20 text-sm text-[var(--color-text-tertiary)]">
          <Loader2 className="h-4 w-4 animate-spin" />
          正在加载招聘数据…
        </div>
      ) : summary.isError ? (
        <div role="alert" className="flex flex-col items-center gap-3 rounded-2xl border border-[var(--color-border-subtle)] bg-white px-6 py-16 text-center">
          <p className="font-medium text-[var(--color-text-primary)]">招聘数据加载失败</p>
          <p className="max-w-lg break-words text-sm text-[var(--color-text-secondary)]">
            {summary.error instanceof Error ? summary.error.message : "请稍后重试"}
          </p>
          <Button variant="secondary" disabled={summary.isFetching} onClick={() => summary.refetch()}>
            <RefreshCw className={`h-4 w-4 ${summary.isFetching ? "animate-spin" : ""}`} />
            {summary.isFetching ? "重试中…" : "重新加载"}
          </Button>
        </div>
      ) : data ? (
        <>
          <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-5 gap-4">
            <Stat label="需求总人数" value={formatCount(data.totals.required_headcount)} hint={`共 ${formatCount(data.jobs.length)} 个岗位`} />
            <Stat
              label="本月招聘目标"
              value={data.totals.monthly_target > 0 ? formatCount(data.totals.monthly_target) : "未设置"}
              hint={monthLabel}
            />
            <Stat label="累计简历" value={formatCount(data.totals.resumes)} hint="全部已入库简历" />
            <Stat label="累计面试人数" value={formatCount(data.totals.interview_candidates)} hint={`候选人去重 · 共 ${formatCount(data.totals.interview_rounds)} 场`} />
            <Stat
              label="目标完成率"
              value={formatCompletion(data.totals.completion_percentage)}
              hint={`已归属岗位 ${formatCount(data.totals.onboarded - data.unassigned_onboarded)} 人 · 共入职 ${formatCount(data.totals.onboarded)} 人`}
              className="sm:col-span-2 xl:col-span-1"
            />
          </div>

          <section className="overflow-hidden rounded-2xl border border-[var(--color-border-subtle)] bg-white">
            <div className="flex flex-wrap items-start justify-between gap-3 px-5 py-5 sm:px-6">
              <div className="flex flex-col gap-1.5">
                <h3 className="font-heading font-semibold text-base text-[var(--color-text-primary)]">各岗位招聘进展</h3>
                <p className="text-xs text-[var(--color-text-secondary)]">
                  完成率 = 已归属岗位的本月入职人数 ÷ 本月招聘目标；未设置目标时不计算。
                </p>
              </div>
              <span className="text-xs text-[var(--color-text-tertiary)]">{monthLabel} · 北京时间</span>
            </div>
            {data.jobs.length === 0 ? (
              <Empty
                icon={Briefcase}
                title="暂无招聘岗位"
                description="在需求管理中添加岗位并设置招聘目标后，可在这里查看招聘进展。"
                action={<Link to="/demands" className="text-sm font-medium text-[var(--color-text-primary)] hover:underline">前往需求管理 →</Link>}
              />
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[1080px] text-sm text-left">
                  <caption className="sr-only">{monthLabel}各岗位招聘进展，简历和面试为累计数据</caption>
                  <thead className="border-y border-[var(--color-border-subtle)] bg-[var(--color-bg-muted)] text-xs text-[var(--color-text-secondary)]">
                    <tr className="[&>th]:px-5 [&>th]:py-3 [&>th]:font-medium [&>th]:whitespace-nowrap">
                      <th scope="col" className="min-w-[200px]">岗位</th>
                      <th scope="col" className="text-right">需求人数</th>
                      <th scope="col" className="text-right">月目标</th>
                      <th scope="col" className="text-right">累计简历</th>
                      <th scope="col" className="text-right">面试人数</th>
                      <th scope="col" className="text-right">面试场次</th>
                      <th scope="col" className="text-right">本月入职</th>
                      <th scope="col" className="text-right">完成率</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--color-border-row)]">
                    {data.jobs.map((job) => (
                      <tr key={job.id} className="hover:bg-[var(--color-bg-muted)] transition-colors [&>td]:px-5 [&>td]:py-4">
                        <td>
                          <Link to={`/jobs/${job.id}`} className="font-medium text-[var(--color-text-primary)] hover:underline break-words">
                            {job.title}
                          </Link>
                        </td>
                        <td className="text-right tabular-nums text-[var(--color-text-secondary)]">{job.required_headcount === null ? "未填写" : formatCount(job.required_headcount)}</td>
                        <td className="text-right tabular-nums text-[var(--color-text-secondary)]">{job.monthly_target === null ? "未设置" : formatCount(job.monthly_target)}</td>
                        <td className="text-right tabular-nums">{formatCount(job.resumes)}</td>
                        <td className="text-right tabular-nums">{formatCount(job.interview_candidates)}</td>
                        <td className="text-right tabular-nums text-[var(--color-text-secondary)]">{formatCount(job.interview_rounds)}</td>
                        <td className="text-right tabular-nums">{formatCount(job.onboarded)}</td>
                        <td className={`text-right tabular-nums whitespace-nowrap ${job.completion_percentage === null ? "text-[var(--color-text-tertiary)]" : "font-medium text-[var(--color-text-primary)]"}`}>
                          {formatCompletion(job.completion_percentage)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <div className="flex flex-col gap-2 border-t border-[var(--color-border-subtle)] px-5 py-4 text-xs text-[var(--color-text-tertiary)] sm:px-6">
              <p>面试人数按候选人去重，取消及未出席不计；同一人参与多个岗位时，各岗位分别统计，概览只计一次。</p>
              {(data.unclassified_resumes > 0 || data.unassigned_onboarded > 0) && (
                <div className="flex flex-wrap gap-x-5 gap-y-1">
                  {data.unclassified_resumes > 0 && <span>未关联岗位简历 {formatCount(data.unclassified_resumes)} 份</span>}
                  {data.unassigned_onboarded > 0 && <span>本月未归属岗位入职 {formatCount(data.unassigned_onboarded)} 人</span>}
                  <span>以上数据计入概览总数；未归属岗位的入职不计入目标完成率，请先补全实际入职岗位。</span>
                </div>
              )}
            </div>
          </section>
        </>
      ) : null}
    </main>
  );
}

function Stat({ label, value, hint, className = "" }: { label: string; value: string; hint: string; className?: string }) {
  return (
    <div className={`flex flex-col gap-3 rounded-2xl border border-[var(--color-border-subtle)] bg-white p-5 ${className}`}>
      <span className="text-[13px] text-[var(--color-text-secondary)]">{label}</span>
      <span className="font-heading font-semibold text-3xl tabular-nums tracking-tight text-[var(--color-text-primary)]">{value}</span>
      <span className="text-xs text-[var(--color-text-tertiary)]">{hint}</span>
    </div>
  );
}
