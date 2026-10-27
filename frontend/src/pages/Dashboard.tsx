import { useState } from "react";
import { FileText, X } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/select";
import { fetchJSON } from "@/lib/api";
import { cleanPersonName, formatRelative } from "@/lib/format";

type Resume = {
  id: string;
  file_name: string;
  created_at: string;
  candidate: {
    id: string;
    name: string;
    display_email: string | null;
    display_phone: string | null;
  };
  skills: string[];
};

type Job = { id: string; title: string; status: string };

type RecruitmentDashboard = {
  candidate_stage_counts: Record<string, number>;
  interview_rounds: { stage: string; status: string; count: number }[];
  offers: Record<string, number>;
  totals: { resumes: number; jobs: number; open_jobs: number };
  filters: {
    range: "7d" | "custom" | "all";
    date_from: string | null;
    date_to: string | null;
    job_id: string | null;
    default_source_email: string | null;
    applied_source_email: string | null;
    source_emails: string[];
  };
};

export function Dashboard() {
  const [dateRange, setDateRange] = useState<"7d" | "custom" | "all">("7d");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [jobId, setJobId] = useState("");
  // null 表示首次进入使用后端给出的当前登录人默认来源邮箱。
  const [sourceEmail, setSourceEmail] = useState<string | null>(null);

  const dashboardParams = new URLSearchParams({ range: dateRange });
  if (dateRange === "custom" && dateFrom) dashboardParams.set("date_from", dateFrom);
  if (dateRange === "custom" && dateTo) dashboardParams.set("date_to", dateTo);
  if (jobId) dashboardParams.set("job_id", jobId);
  if (sourceEmail !== null) dashboardParams.set("source_email", sourceEmail);

  const { data: recruitment } = useQuery({
    queryKey: [
      "recruitment",
      "dashboard",
      { dateRange, dateFrom, dateTo, jobId, sourceEmail },
    ],
    queryFn: () =>
      fetchJSON<RecruitmentDashboard>(
        `/api/recruitment/dashboard?${dashboardParams.toString()}`,
      ),
  });

  const appliedSourceEmail =
    sourceEmail ?? recruitment?.filters.applied_source_email ?? "__all__";

  // 最近 5 份简历与顶部统计使用同一组筛选条件。
  const { data: resumesPage } = useQuery({
    queryKey: [
      "resumes",
      "dashboard-recent",
      { dateRange, dateFrom, dateTo, jobId, appliedSourceEmail },
    ],
    enabled: !!recruitment,
    queryFn: () => {
      const params = new URLSearchParams({ limit: "5" });
      if (jobId) params.set("job_id", jobId);
      if (appliedSourceEmail !== "__all__") {
        params.set("source_email", appliedSourceEmail);
      }
      if (recruitment?.filters.date_from) {
        params.set("delivery_from", recruitment.filters.date_from);
      }
      if (recruitment?.filters.date_to) {
        params.set("delivery_to", recruitment.filters.date_to);
      }
      return fetchJSON<{ items: Resume[]; total: number }>(
        `/api/resumes/?${params.toString()}`,
      );
    },
  });
  const resumes = resumesPage?.items ?? [];

  const { data: jobsPage } = useQuery({
    queryKey: ["jobs", "dashboard-filter"],
    queryFn: () =>
      fetchJSON<{ items: Job[]; total: number }>("/api/jobs/?limit=200"),
  });

  const totalResumes = recruitment?.totals.resumes ?? 0;
  const openJobs = recruitment?.totals.open_jobs ?? 0;
  const allJobsCount = recruitment?.totals.jobs ?? 0;

  return (
    <main className="p-8 flex flex-col gap-6 max-w-[1200px] mx-auto w-full">
      <section className="flex flex-wrap items-end gap-3">
        <Select
          value={dateRange}
          onChange={(value) => setDateRange(value as "7d" | "custom" | "all")}
          className="w-[150px]"
          options={[
            { value: "7d", label: "最近 7 天" },
            { value: "custom", label: "指定日期" },
            { value: "all", label: "全部日期" },
          ]}
        />
        {dateRange === "custom" && (
          <>
            <label className="flex flex-col gap-1 text-[12px] text-[var(--color-text-secondary)]">
              开始日期
              <input
                type="date"
                value={dateFrom}
                onChange={(event) => setDateFrom(event.target.value)}
                className="h-9 rounded-md border border-[var(--color-border-subtle)] bg-white px-2 text-[13px]"
              />
            </label>
            <label className="flex flex-col gap-1 text-[12px] text-[var(--color-text-secondary)]">
              结束日期
              <input
                type="date"
                value={dateTo}
                onChange={(event) => setDateTo(event.target.value)}
                className="h-9 rounded-md border border-[var(--color-border-subtle)] bg-white px-2 text-[13px]"
              />
            </label>
          </>
        )}
        <Select
          value={jobId}
          onChange={setJobId}
          className="w-[220px]"
          options={[
            { value: "", label: "全部岗位" },
            ...(jobsPage?.items ?? []).map((job) => ({
              value: job.id,
              label: job.title,
            })),
          ]}
        />
        <Select
          value={appliedSourceEmail}
          onChange={setSourceEmail}
          className="w-[240px]"
          options={[
            { value: "__all__", label: "全部来源邮箱" },
            ...(recruitment?.filters.source_emails ?? []).map((email) => ({
              value: email,
              label:
                email === recruitment?.filters.default_source_email
                  ? `${email}（我的）`
                  : email,
            })),
          ]}
        />
        {(dateRange !== "7d" || dateFrom || dateTo || jobId || sourceEmail !== null) && (
          <button
            type="button"
            onClick={() => {
              setDateRange("7d");
              setDateFrom("");
              setDateTo("");
              setJobId("");
              setSourceEmail(null);
            }}
            className="inline-flex h-9 items-center gap-1 text-[12px] text-[var(--color-text-secondary)] hover:text-[var(--color-text-primary)]"
          >
            <X className="h-3.5 w-3.5" />
            重置
          </button>
        )}
      </section>

      <div className="grid grid-cols-4 gap-4">
        <Stat
          label="简历总数"
          value={String(totalResumes)}
          delta={
            totalResumes > 0
              ? dateRange === "7d"
                ? "最近 7 天投递"
                : dateRange === "all"
                  ? "全部投递"
                  : "指定日期投递"
              : "当前筛选暂无简历"
          }
          deltaClass="text-[var(--color-text-tertiary)]"
        />
        <Stat
          label="开放岗位"
          value={String(openJobs)}
          delta={`共 ${allJobsCount} 个岗位`}
          deltaClass="text-[var(--color-text-tertiary)]"
        />
        <Stat
          label="进行中面试"
          value={String(
            recruitment?.interview_rounds
              .filter((r) => r.status === "in_progress")
              .reduce((sum, r) => sum + r.count, 0) ?? 0,
          )}
          delta="各阶段进行中"
          deltaClass="text-[var(--color-text-tertiary)]"
        />
        <Stat
          label="已发 Offer"
          value={String(recruitment?.offers?.sent ?? 0)}
          delta={`待发 ${recruitment?.offers?.draft ?? 0}`}
          deltaClass="text-[var(--color-text-tertiary)]"
        />
      </div>

      <RecruitmentFunnel data={recruitment} />

      <div className="grid grid-cols-[1fr_380px] gap-4">
        <RecentResumes resumes={resumes ?? []} />
        <TodayTodos />
      </div>
    </main>
  );
}

function Stat({
  label,
  value,
  delta,
  deltaClass,
}: {
  label: string;
  value: string;
  delta: string;
  deltaClass: string;
}) {
  return (
    <div className="bg-white border border-[var(--color-border-subtle)] rounded-2xl p-5 flex flex-col gap-1.5">
      <span className="text-[13px] text-[var(--color-text-secondary)] font-body">
        {label}
      </span>
      <span className="font-heading font-semibold text-3xl text-[var(--color-text-primary)]">
        {value}
      </span>
      <span className={`font-mono text-[12px] ${deltaClass}`}>{delta}</span>
    </div>
  );
}

function RecruitmentFunnel({ data }: { data?: RecruitmentDashboard }) {
  const stages = data?.candidate_stage_counts ?? {};
  const funnelItems = [
    { key: "pending_contact", label: "待沟通" },
    { key: "contacted", label: "已沟通" },
    { key: "scheduled", label: "已约面" },
    { key: "interviewing", label: "面试中" },
    { key: "passed", label: "已通过" },
    { key: "rejected", label: "已淘汰" },
    { key: "offer_pending", label: "待入职" },
    { key: "onboarded", label: "已入职" },
  ].map((item) => ({
    ...item,
    count: stages[item.key] ?? 0,
    to: `/talents?stage=${item.key}`,
  }));

  return (
    <div className="bg-white border border-[var(--color-border-subtle)] rounded-2xl p-6 flex flex-col gap-4">
      <div className="flex items-center justify-between px-1">
        <h3 className="font-heading font-semibold text-base">招聘流程环节</h3>
        <span className="text-[12px] text-[var(--color-text-tertiary)] font-body">
          与待跟进简历面试状态实时同步
        </span>
      </div>
      <div className="grid grid-cols-8 gap-2">
        {funnelItems.map((item) => (
          <Link
            key={item.key}
            to={item.to}
            title={`查看${item.label}人才`}
            className="flex flex-col items-center gap-2 rounded-xl px-2 py-3 hover:bg-[var(--color-bg-subtle)] transition-colors"
          >
            <span className="font-heading font-semibold text-xl text-[var(--color-text-primary)]">
              {item.count}
            </span>
            <span className="text-[12px] text-[var(--color-text-secondary)] font-body whitespace-nowrap">
              {item.label}
            </span>
          </Link>
        ))}
      </div>
    </div>
  );
}

function RecentResumes({ resumes }: { resumes: Resume[] }) {
  return (
    <div className="bg-white border border-[var(--color-border-subtle)] rounded-2xl p-6 flex flex-col gap-2">
      <div className="flex items-center justify-between px-1">
        <h3 className="font-heading font-semibold text-base">最近简历</h3>
        <Link
          to="/resumes"
          className="text-[13px] text-[var(--color-text-secondary)] font-body hover:text-[var(--color-text-primary)] transition-colors"
        >
          查看全部 →
        </Link>
      </div>
      {resumes.length === 0 ? (
        <div className="flex flex-col items-center justify-center gap-2 py-10 text-center">
          <FileText className="w-5 h-5 text-[var(--color-text-tertiary)]" />
          <span className="text-[13px] text-[var(--color-text-secondary)] font-body">
            还没有简历
          </span>
          <Link to="/resumes">
            <Button variant="secondary">去上传</Button>
          </Link>
        </div>
      ) : (
        resumes.map((r, i) => {
          const sub: string[] = [];
          if (r.candidate.display_email) sub.push(r.candidate.display_email);
          if (r.candidate.display_phone) sub.push(r.candidate.display_phone);
          return (
            <div
              key={r.id}
              className={`flex items-center gap-3 px-3 py-3 rounded-lg ${
                i < resumes.length - 1
                  ? "border-b border-[var(--color-border-row)]"
                  : ""
              }`}
            >
              <div className="flex flex-col flex-1 min-w-0 gap-0.5">
                <span className="font-medium text-sm font-body truncate">
                  {cleanPersonName(r.candidate.name)}
                </span>
                <span className="text-xs text-[var(--color-text-secondary)] font-body truncate">
                  {sub.length > 0 ? sub.join(" · ") : r.file_name}
                </span>
              </div>
              <span className="text-xs text-[var(--color-text-tertiary)] font-mono shrink-0">
                {formatRelative(r.created_at)}
              </span>
            </div>
          );
        })
      )}
    </div>
  );
}

const TODOS = [
  { title: "复审待筛选简历", sub: "M1 阶段开放" },
  { title: "启动 AI 文本面试", sub: "M1 阶段开放" },
  { title: "导出本周招聘报告", sub: "M1 阶段开放" },
  { title: "配置 LLM Provider", sub: "系统设置 · 必需" },
];

function TodayTodos() {
  return (
    <div className="bg-white border border-[var(--color-border-subtle)] rounded-2xl p-6 flex flex-col gap-2">
      <div className="flex items-center justify-between px-1">
        <h3 className="font-heading font-semibold text-base">今日待办</h3>
        <span className="font-mono text-xs text-[var(--color-text-tertiary)]">
          {TODOS.length}
        </span>
      </div>
      {TODOS.map((t) => (
        <div key={t.title} className="flex items-center gap-3 px-2.5 py-2.5">
          <input
            type="checkbox"
            disabled
            className="w-4 h-4 rounded border-[var(--color-border-subtle)]"
          />
          <div className="flex flex-col flex-1 min-w-0 gap-0.5">
            <span className="text-[13px] font-body text-[var(--color-text-tertiary)]">
              {t.title}
            </span>
            <span className="text-[12px] text-[var(--color-text-tertiary)] font-body">
              {t.sub}
            </span>
          </div>
        </div>
      ))}
    </div>
  );
}
