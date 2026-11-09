import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Ban,
  Briefcase,
  CheckCircle2,
  ChevronLeft,
  ClipboardList,
  Download,
  ArrowUpRight,
  FileText,
  GitBranch,
  ListChecks,
  MessageCircle,
  Plus,
  Pencil,
  Send,
  Tag,
  Users,
  Video,
  X,
  Loader2,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Empty } from "@/components/ui/empty";
import { Modal } from "@/components/ui/modal";
import { Select } from "@/components/ui/select";
import { JobSelect } from "@/components/JobSelect";
import { useConfirm } from "@/components/ui/confirm";
import {
  ApiError,
  fetchJSON,
  downloadResumeFile,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cleanPersonName, formatBytes, formatRelative } from "@/lib/format";
import { PERM } from "@/lib/roles";
import { STAGE_OPTIONS, stageBadgeClass, stageDotClass } from "@/lib/stage";

type TalentDetail = {
  id: string;
  name: string;
  display_email: string | null;
  display_phone: string | null;
  org_unit_id: string | null;
  // 最近一份简历的原始岗位文字及真实应聘岗位。
  job_title: string | null;
  applied_job_id: string | null;
  applied_job_title: string | null;
  city: string | null;
  salary: string | null;
  work_years: string | null;
  tags: string[];
  status: string;
  /** 招聘阶段（人工维护），取值见 lib/stage.ts */
  stage: string;
  is_blacklisted: boolean;
  blacklist_reason: string | null;
  blacklisted_at: string | null;
  blacklisted_by: string | null;
  last_active_at: string | null;
  created_at: string;
  resumes: ResumeRow[];
  interviews: InterviewRow[];
  matches: MatchRow[];
  recent_notes: NoteRow[];
};

type ResumeRow = {
  id: string;
  file_name: string;
  job_title: string | null;
  applied_job_id: string | null;
  applied_job_title: string | null;
  source: string;
  parse_status: string;
  created_at: string;
  received_at: string | null;
  source_email: string | null;
  delivery_at: string;
  skills: string[];
};

type InterviewRow = {
  id: string;
  job_id: string;
  job_title: string | null;
  mode: string;
  modality: string;
  status: string;
  recommendation: string | null;
  started_at: string | null;
  finished_at: string | null;
};

type MatchRow = {
  id: string;
  resume_id: string;
  job_id: string;
  job_title: string | null;
  merged_into_job_id: string | null;
  merged_into_job_title: string | null;
  status: string;
  score: number | null;
  created_at: string;
};

type NoteRow = {
  id: string;
  author_id: string;
  author_email: string;
  content: string;
  created_at: string;
};

type WeComGroup = {
  id: string;
  name: string;
  provider: string;
  webhook_set: boolean;
  is_enabled: boolean;
};

type WeComOwner = {
  id: string;
  name: string;
  is_wecom_bound: boolean;
};

type WeComJobReadiness = {
  job_id: string;
  job_title: string;
  owners: WeComOwner[];
};

type ResumeShareResult = {
  record_id: string;
  status: "processing" | "failed" | "success";
  duplicate: boolean;
  message: string;
  steps: { name: "card" | "upload" | "file"; status: string; error: string | null }[];
};

type TimelineEvent = {
  at: string;
  kind: string;
  title: string;
  detail: Record<string, unknown> | null;
  ref: Record<string, string> | null;
};

type Round = {
  id: string;
  candidate_id: string;
  job_id: string;
  interview_id: string | null;
  stage: string;
  round_no: number;
  status: string;
  scheduled_at: string | null;
  scheduled_end_at: string | null;
  interview_method: "online" | "offline";
  location: string | null;
  meeting_url: string | null;
  meeting_no: string | null;
  calendar_attendee_emails: string[];
  notify_email: string | null;
  group_id: string | null;
  calendar_status: string;
  calendar_error: string | null;
  group_notify_status: string;
  group_notify_error: string | null;
  candidate_email_status: string;
  candidate_email_kind: string | null;
  candidate_email_error: string | null;
  notification_attempts: number;
  score: number | null;
  summary: Record<string, unknown> | null;
  created_at: string;
  warning?: string | null;
};

type JobInterviewer = {
  id: string;
  name: string;
  title: string | null;
  email: string | null;
};

type CandidateEmailDraft = {
  recipient_email: string;
  subject: string;
  text: string;
  html: string | null;
  kind: string | null;
  status: string;
  error: string | null;
};

type Offer = {
  id: string;
  candidate_id: string;
  job_id: string;
  round_id: string | null;
  status: string;
  offer_type: "fresh_graduate" | "social" | "intern";
  salary: string | null;
  pay_date: string | null;
  work_location: string | null;
  probation: string | null;
  recipient_email: string | null;
  note: string | null;
  subject_snapshot: string | null;
  text_snapshot: string | null;
  html_snapshot: string | null;
  has_pdf: boolean;
  has_attachment: boolean;
  attachment_file_name: string | null;
  attachment_content_type: string | null;
  attachment_size: number | null;
  delivery_status: string;
  delivery_error: string | null;
  delivery_attempts: number;
  response_expires_at: string | null;
  sent_at: string | null;
  responded_at: string | null;
  created_at: string;
  updated_at: string;
};

const OFFER_ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024;
const OFFER_TYPE_OPTIONS = [
  { value: "fresh_graduate", label: "应届生" },
  { value: "social", label: "社招" },
  { value: "intern", label: "实习生" },
] as const;
const OFFER_LOCATIONS = [
  "北京市海淀区海龙大厦H座1426",
  "北京海淀区万泉商务花园602",
] as const;

function offerTypeLabel(value: Offer["offer_type"]): string {
  return OFFER_TYPE_OPTIONS.find((option) => option.value === value)?.label ?? "社招";
}

const ROUND_STAGE_LABEL: Record<string, string> = {
  initial: "初试",
  second: "复试",
  final: "终试",
};

function roundNotifyLabel(status: string): string {
  if (status === "draft") return "待确认";
  if (status === "success") return "成功";
  if (status === "failed") return "失败";
  if (status === "queued" || status === "sending") return "处理中";
  if (status === "cancelled") return "已取消";
  return "未启用";
}

function calendarStatusLabel(status: string): string {
  if (status === "not_requested") return "待 WorkBuddy 创建";
  if (status === "success") return "已创建";
  if (status === "uncertain") return "需核对";
  if (status === "sending") return "创建中";
  if (status === "failed") return "创建失败";
  if (status === "cancelled") return "已取消";
  return status;
}

// datetime-local 不接受时区，UTC 排期回填前须转换为浏览器本地时间。
function formatDateTimeLocal(date: Date): string {
  if (Number.isNaN(date.getTime())) return "";
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function addInterviewDuration(value: string): string {
  const date = new Date(value);
  // 新排期默认45分钟，邮件时长仍以HR最终选择的开始、结束时间计算。
  date.setMinutes(date.getMinutes() + 45);
  return formatDateTimeLocal(date);
}

const ROUND_STATUS_LABEL: Record<string, string> = {
  pending: "待安排",
  scheduled: "已排期",
  in_progress: "进行中",
  passed: "通过",
  failed: "未通过",
  no_show: "未到场",
  cancelled: "已取消",
};

const OFFER_STATUS_LABEL: Record<string, string> = {
  draft: "拟发",
  sent: "已发送",
  accepted: "已接受",
  rejected: "已拒绝",
  expired: "已过期",
};

const STATUS_LABEL: Record<string, string> = {
  in_progress: "进行中",
  done: "已完成",
  abandoned: "已放弃",
};

const RESUME_SHARE_STEP_LABEL: Record<string, string> = {
  card: "候选人摘要",
  upload: "上传原简历",
  file: "发送原简历",
};

function newIdempotencyKey() {
  return typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : `resume-share-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

const KIND_LABEL: Record<string, { label: string; tone: string }> = {
  candidate_created: { label: "候选人入库", tone: "neutral" },
  resume_upload: { label: "简历上传", tone: "neutral" },
  interview_start: { label: "面试发起", tone: "info" },
  interview_done: { label: "面试完成", tone: "success" },
  note: { label: "备注", tone: "neutral" },
  blacklisted: { label: "加入黑名单", tone: "danger" },
  // 旧分组事件只为历史时间线保留，不再作为候选人当前归属入口。
  group_join: { label: "历史分组", tone: "neutral" },
};

export function TalentDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const { user, hasPermission } = useAuth();
  const canWrite =
    user?.role === "admin" || user?.role === "hr";
  const canSetStage = hasPermission(PERM.WRITE_RESUMES);

  const qc = useQueryClient();
  const [stageError, setStageError] = useState<string | null>(null);
  const [onboardOpen, setOnboardOpen] = useState(false);
  const [onboardJobId, setOnboardJobId] = useState("");
  const [onboardDate, setOnboardDate] = useState(new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(new Date()));

  const { data, isLoading, error } = useQuery<TalentDetail>({
    queryKey: ["talent", id],
    queryFn: () => fetchJSON<TalentDetail>(`/api/talents/${id}`),
  });
  const { data: timeline } = useQuery<TimelineEvent[]>({
    queryKey: ["talent-timeline", id],
    queryFn: () => fetchJSON<TimelineEvent[]>(`/api/talents/${id}/timeline`),
  });
  const { data: rounds } = useQuery<Round[]>({
    queryKey: ["talent-rounds", id],
    queryFn: () =>
      fetchJSON<Round[]>(`/api/candidates/${id}/rounds`).catch(() => []),
    enabled: !!id,
    refetchInterval: (query) =>
      (query.state.data as Round[] | undefined)?.some(
        (round) =>
          ["queued", "sending"].includes(round.candidate_email_status) ||
          ["queued", "sending"].includes(round.group_notify_status),
      )
        ? 1500
        : false,
  });
  const { data: offers } = useQuery<Offer[]>({
    queryKey: ["talent-offers", id],
    queryFn: () =>
      fetchJSON<Offer[]>(`/api/offers`).then((all) =>
        all.filter((offer) => offer.candidate_id === id),
      ),
    enabled: !!id,
    refetchInterval: (query) =>
      (query.state.data as Offer[] | undefined)?.some((offer) =>
        ["queued", "sending"].includes(offer.delivery_status),
      )
        ? 1500
        : false,
  });

  const setTalentStage = useMutation({
    mutationFn: (stage: string) =>
      fetchJSON<{ stage: string }>(`/api/talents/${id}/stage`, {
        method: "PUT",
        body: JSON.stringify({ stage, ...(stage === "onboarded" ? { onboard_job_id: onboardJobId, onboard_date: onboardDate } : {}) }),
      }),
    onMutate: async (stage) => {
      setStageError(null);
      await qc.cancelQueries({ queryKey: ["talent", id] });
      const previous = qc.getQueryData<TalentDetail>(["talent", id]);
      // 详情头部立即反馈选择结果；接口失败时恢复原状态。
      qc.setQueryData<TalentDetail>(["talent", id], (old) =>
        old ? { ...old, stage } : old,
      );
      return { previous };
    },
    onError: (error: unknown, _stage, context) => {
      if (context?.previous) {
        qc.setQueryData(["talent", id], context.previous);
      }
      setStageError(error instanceof ApiError ? error.message : "状态更新失败");
    },
    onSuccess: () => setOnboardOpen(false),
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["talent", id] });
      qc.invalidateQueries({ queryKey: ["talents"] });
      qc.invalidateQueries({ queryKey: ["recruitment"] });
    },
  });

  const [dlId, setDlId] = useState<string | null>(null);
  const [dlErr, setDlErr] = useState<Record<string, string>>({});

  async function handleDownload(r: ResumeRow) {
    setDlErr((p) => {
      const n = { ...p };
      delete n[r.id];
      return n;
    });
    setDlId(r.id);
    try {
      await downloadResumeFile(r.id, r.file_name);
    } catch (e) {
      const msg = e instanceof ApiError ? e.message : "下载失败";
      setDlErr((p) => ({ ...p, [r.id]: msg }));
    } finally {
      setDlId(null);
    }
  }

  async function handlePreview(r: ResumeRow) {
    setDlErr((p) => {
      const n = { ...p };
      delete n[r.id];
      return n;
    });
    setDlId(r.id);
    // 在点击事件内先开标签，避免异步获取文件后被浏览器拦截弹出窗口。
    const tab = window.open("about:blank", "_blank");
    try {
      if (!tab) throw new ApiError(400, "新标签页被浏览器拦截，请允许弹出窗口后重试");
      tab.opener = null;
      tab.document.title = "正在加载简历…";
      tab.document.body.textContent = "正在加载简历，请稍候…";
      // 使用受限 HttpOnly 会话直接打开 PDF 响应，阅读器下载时可保留原文件名。
      const { url } = await fetchJSON<{ url: string }>(
        `/api/resumes/${r.id}/preview-session`, { method: "POST" },
      );
      if (!tab.closed) tab.location.replace(url);
    } catch (e) {
      tab?.close();
      const msg = e instanceof ApiError ? e.message : "预览失败";
      setDlErr((p) => ({ ...p, [r.id]: msg }));
    } finally {
      setDlId(null);
    }
  }

  if (isLoading) {
    return (
      <main className="p-8 text-sm text-[var(--color-text-tertiary)] font-body">
        加载中…
      </main>
    );
  }
  if (error || !data) {
    return (
      <main className="p-8">
        <Empty
          icon={Users}
          title="候选人不存在或无权访问"
          description={
            error instanceof ApiError ? error.message : "请返回待跟进简历列表"
          }
        />
        <Link
          to="/talents"
          className="text-sm text-[var(--color-text-primary)] hover:underline mt-3 inline-block"
        >
          ← 返回待跟进简历
        </Link>
      </main>
    );
  }

  const c = data;
  // 详情接口已按投递时间倒序返回简历，主信息区展示最近一次投递来源。
  const latestResume = c.resumes[0];
  const latestSourceEmail = latestResume
    ? latestResume.source_email ??
      (latestResume.source === "upload" ? "手动上传" : "历史数据未记录")
    : "暂无简历";
  const candidateJobs = Array.from(
    new Map(
      [
        ...(c.applied_job_id
          ? [{ id: c.applied_job_id, title: c.applied_job_title ?? c.job_title }]
          : []),
        // 同一候选人的历史简历可能对应不同岗位，后续面试与 Offer 均应可选。
        ...c.resumes.flatMap((resume) =>
          resume.applied_job_id
            ? [{
                id: resume.applied_job_id,
                title: resume.applied_job_title ?? resume.job_title,
              }]
            : [],
        ),
        ...c.matches.map((m) => ({ id: m.merged_into_job_id ?? m.job_id, title: m.merged_into_job_id ? m.merged_into_job_title : m.job_title })),
      ].map((job) => [job.id, job]),
    ).values(),
  );

  return (
    <main className="p-8 flex flex-col gap-6 max-w-[1200px] mx-auto w-full">
      <Modal open={onboardOpen} title="确认入职" description="按实际入职岗位和日期计入当月招聘目标" onClose={() => setOnboardOpen(false)}>
        <div className="flex flex-col gap-4 pb-4">
          <JobSelect value={onboardJobId} selectedTitle={null} onChange={setOnboardJobId} disabled={setTalentStage.isPending} />
          <label className="flex flex-col gap-1 text-sm">入职日期<input type="date" value={onboardDate} onChange={(event) => setOnboardDate(event.target.value)} className="border rounded-lg p-2" /></label>
          {stageError && <p role="alert" className="text-sm text-red-600">{stageError}</p>}
          <Button disabled={!onboardJobId || !onboardDate || setTalentStage.isPending} onClick={() => setTalentStage.mutate("onboarded")}>确认入职</Button>
        </div>
      </Modal>
      <Link
        to="/talents"
        className="self-start text-[12px] text-[var(--color-text-secondary)] hover:text-[var(--color-text-primary)] flex items-center gap-1"
      >
        <ChevronLeft className="w-3.5 h-3.5" />
        返回待跟进简历
      </Link>

      <div className="flex flex-col xl:flex-row items-start justify-between gap-6">
        <div className="flex items-start gap-4 min-w-0">
          <div className="w-12 h-12 rounded-full bg-[var(--color-bg-subtle)] flex items-center justify-center text-base font-heading font-semibold shrink-0">
            {cleanPersonName(c.name).slice(0, 2)}
          </div>
          <div className="flex flex-col gap-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h2 className="font-heading font-semibold text-2xl text-[var(--color-text-primary)]">
                {cleanPersonName(c.name)}
              </h2>
              {c.is_blacklisted ? (
                <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[12px] font-medium bg-[var(--color-danger-soft)] text-[var(--color-danger)] font-body">
                  <Ban className="w-3 h-3" />
                  黑名单
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[12px] font-medium bg-[var(--color-success-soft)] text-[var(--color-success)] font-body">
                  <CheckCircle2 className="w-3 h-3" />
                  活跃
                </span>
              )}
              <span
                className="hidden sm:block w-px h-5 bg-[var(--color-border-subtle)] mx-1"
                aria-hidden="true"
              />
              <span className="text-[12px] text-[var(--color-text-secondary)] font-body">
                招聘状态
              </span>
              {canSetStage ? (
                <Select
                  value={c.stage}
                  onChange={(stage) => {
                    if (stage === "onboarded") {
                      setOnboardJobId(c.applied_job_id ?? "");
                      setStageError(null);
                      setOnboardOpen(true);
                    } else setTalentStage.mutate(stage);
                  }}
                  options={STAGE_OPTIONS}
                  disabled={setTalentStage.isPending}
                  className="w-[132px] [&>button]:h-8 [&>button]:rounded-md [&>button]:px-2.5 [&>button]:text-[12px]"
                  trailing={
                    <span
                      className={`w-2.5 h-2.5 rounded-full shrink-0 ${stageDotClass(c.stage)}`}
                      aria-hidden="true"
                    />
                  }
                />
              ) : (
                <span
                  className={`inline-flex px-2 py-1 rounded text-[12px] font-medium ${stageBadgeClass(c.stage)}`}
                >
                  {STAGE_OPTIONS.find((option) => option.value === c.stage)?.label ?? c.stage}
                </span>
              )}
            </div>
            <span className="text-[13px] text-[var(--color-text-secondary)] font-body">
              {c.display_email ?? "—"}
              {c.display_phone ? ` · ${c.display_phone}` : ""}
            </span>
            <span
              className="text-[12px] text-[var(--color-text-secondary)] font-body break-all"
              title={latestResume?.source_email ?? ""}
            >
              来源邮箱：{latestSourceEmail}
            </span>
            {stageError && (
              <span className="text-[12px] text-[var(--color-danger)] font-body">
                {stageError}
              </span>
            )}
            {/* 当前应聘岗位来自真实 Job；城市、薪资、年限保留简历文件名画像。 */}
            {(c.applied_job_title || c.job_title || c.city || c.salary || c.work_years) && (
              <div className="flex items-center gap-1.5 flex-wrap">
                {c.applied_job_id ? (
                  <Link
                    to={`/jobs/${c.applied_job_id}`}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-[var(--color-accent-soft,var(--color-bg-subtle))] text-[12px] font-medium text-[var(--color-text-primary)] font-body hover:underline"
                  >
                    <Briefcase className="w-3 h-3" />
                    {c.applied_job_title ?? c.job_title ?? "未命名岗位"}
                  </Link>
                ) : c.job_title ? (
                  <span className="px-2 py-0.5 rounded-md bg-[var(--color-bg-subtle)] text-[12px] font-medium text-[var(--color-text-primary)] font-body">
                    {c.job_title}
                  </span>
                ) : null}
                {[c.city, c.salary, c.work_years].filter(Boolean).map((v) => (
                  <span
                    key={v as string}
                    className="px-2 py-0.5 rounded-md bg-[var(--color-bg-subtle)] text-[12px] text-[var(--color-text-secondary)] font-body"
                  >
                    {v}
                  </span>
                ))}
              </div>
            )}
            <span className="text-[12px] text-[var(--color-text-tertiary)] font-body">
              入库 {formatRelative(c.created_at)}
              {c.last_active_at && ` · 最近活跃 ${formatRelative(c.last_active_at)}`}
            </span>
          </div>
        </div>
        <div className="w-full xl:w-[420px] shrink-0 xl:flex xl:justify-end xl:pt-1">
          <TagsCard
            tags={c.tags}
            candidateId={c.id}
            canWrite={canWrite}
            qc={qc}
          />
        </div>
      </div>

      <div className="grid gap-6 xl:grid-cols-[minmax(0,1fr)_420px]">
        <div className="flex flex-col gap-6 min-w-0">
          {canSetStage && <ResumeShareCard candidate={c} />}

          <RoundsCard
            candidateId={c.id}
            rounds={rounds ?? []}
            jobs={candidateJobs}
            candidateEmail={c.display_email}
            currentUserEmail={user?.email ?? ""}
            canWrite={canWrite}
            qc={qc}
          />

          <OffersCard
            candidateId={c.id}
            offers={offers ?? []}
            jobs={candidateJobs}
            candidateEmail={c.display_email}
            canWrite={canWrite}
            qc={qc}
          />

          <Section icon={Video} title="面试历史">
            {c.interviews.length === 0 ? (
              <Empty
                icon={Video}
                title="还没有面试记录"
                description="候选人参与面试后会出现在这里"
              />
            ) : (
              <ul className="flex flex-col">
                {c.interviews.map((iv, i) => (
                  <li
                    key={iv.id}
                    className={`flex items-start gap-3 py-2.5 ${
                      i === c.interviews.length - 1
                        ? ""
                        : "border-b border-[var(--color-border-row)]"
                    }`}
                  >
                    <div className="flex-1 flex flex-col gap-0.5 min-w-0">
                      <span className="font-medium text-sm text-[var(--color-text-primary)]">
                        {iv.job_title ?? "未知岗位"}
                      </span>
                      <span className="text-[12px] text-[var(--color-text-tertiary)]">
                        {iv.modality === "voice" ? "语音" : "文本"} ·{" "}
                        {STATUS_LABEL[iv.status] ?? iv.status}
                        {iv.recommendation && ` · ${iv.recommendation}`}
                        {iv.finished_at &&
                          ` · ${formatRelative(iv.finished_at)}`}
                      </span>
                    </div>
                    <Link
                      to={`/interviews/${iv.id}/report`}
                      className="text-[12px] text-[var(--color-text-primary)] hover:underline shrink-0"
                    >
                      查看报告
                    </Link>
                  </li>
                ))}
              </ul>
            )}
          </Section>

          <Section icon={ListChecks} title="岗位匹配">
            {c.matches.length === 0 ? (
              <Empty
                icon={ListChecks}
                title="还没有岗位匹配"
                description="简历解析完成后会自动评估匹配度"
              />
            ) : (
              <ul className="flex flex-col">
                {c.matches.map((m, i) => (
                  <li
                    key={m.id}
                    className={`flex items-center gap-3 py-2.5 ${
                      i === c.matches.length - 1
                        ? ""
                        : "border-b border-[var(--color-border-row)]"
                    }`}
                  >
                    <div className="flex-1 flex flex-col gap-0.5 min-w-0">
                      <span className="font-medium text-sm text-[var(--color-text-primary)]">
                        {m.job_title ?? "未知岗位"}
                      </span>
                      <span className="text-[12px] text-[var(--color-text-tertiary)]">
                        {m.status === "done" ? "已评估" : m.status} · {formatRelative(m.created_at)}
                      </span>
                    </div>
                    <span className="font-mono text-base text-[var(--color-text-primary)]">
                      {m.score ?? "—"}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Section>

          <NotesCard
            candidateId={c.id}
            notes={c.recent_notes}
            canWrite={canWrite}
            qc={qc}
          />
        </div>

        <Section icon={GitBranch} title="时间线">
          <div className="flex items-center justify-between gap-3">
            <span className="text-[12px] font-medium text-[var(--color-text-secondary)] font-body">
              简历版本
            </span>
            <Link
              to={c.resumes[0] ? `/resumes?resumeId=${encodeURIComponent(c.resumes[0].id)}` : "/resumes"}
              className="inline-flex items-center gap-1 text-[12px] text-[var(--color-text-secondary)] hover:text-[var(--color-text-primary)] hover:underline"
            >
              查看人才库
              <ArrowUpRight className="w-3.5 h-3.5" />
            </Link>
          </div>
          <ResumeVersionsContent
            resumes={c.resumes}
            candidateId={c.id}
            canSetStage={canSetStage}
            dlId={dlId}
            dlErr={dlErr}
            onPreview={handlePreview}
            onDownload={handleDownload}
          />
          <div className="border-t border-[var(--color-border-row)]" />
          {!timeline || timeline.length === 0 ? (
            <div className="text-[12px] text-[var(--color-text-tertiary)] font-body py-4">
              暂无事件
            </div>
          ) : (
            <ol className="flex flex-col gap-3">
              {timeline.map((ev, i) => {
                const k = KIND_LABEL[ev.kind] ?? { label: ev.kind, tone: "neutral" };
                return (
                  <li key={i} className="flex gap-3">
                    <div className="flex flex-col items-center pt-1.5">
                      <span
                        className={`w-2 h-2 rounded-full ${
                          k.tone === "success"
                            ? "bg-[var(--color-success)]"
                            : k.tone === "danger"
                              ? "bg-[var(--color-danger)]"
                              : k.tone === "info"
                                ? "bg-[var(--color-accent)]"
                                : "bg-[var(--color-text-tertiary)]"
                        }`}
                      />
                      {i < timeline.length - 1 && (
                        <span className="flex-1 w-px bg-[var(--color-border-subtle)] my-1" />
                      )}
                    </div>
                    <div className="flex-1 flex flex-col gap-0.5 pb-2">
                      <span className="text-[12px] text-[var(--color-text-tertiary)] font-body">
                        {formatRelative(ev.at)} · {k.label}
                      </span>
                      <span className="text-sm text-[var(--color-text-primary)] font-body">
                        {ev.title}
                      </span>
                      {ev.detail &&
                        typeof ev.detail.content === "string" && (
                          <span className="text-[12px] text-[var(--color-text-secondary)] font-body">
                            {ev.detail.content as string}
                          </span>
                        )}
                    </div>
                  </li>
                );
              })}
            </ol>
          )}
        </Section>
      </div>

      <BlacklistCard cand={c} canWrite={canWrite} qc={qc} />
    </main>
  );
}

function ResumeVersionsContent({
  resumes,
  candidateId,
  canSetStage,
  dlId,
  dlErr,
  onPreview,
  onDownload,
}: {
  resumes: ResumeRow[];
  candidateId: string;
  canSetStage: boolean;
  dlId: string | null;
  dlErr: Record<string, string>;
  onPreview: (resume: ResumeRow) => Promise<void>;
  onDownload: (resume: ResumeRow) => Promise<void>;
}) {
  const qc = useQueryClient();
  const [associationError, setAssociationError] = useState<string | null>(null);
  const updateAssociation = useMutation({
    mutationFn: ({ resumeId, jobId }: { resumeId: string; jobId: string | null }) =>
      fetchJSON<ResumeRow>(`/api/resumes/${resumeId}`, {
        method: "PATCH",
        body: JSON.stringify({ applied_job_id: jobId }),
      }),
    onMutate: () => setAssociationError(null),
    onError: (error: unknown) =>
      setAssociationError(
        error instanceof ApiError ? error.message : "岗位关联更新失败",
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["talent", candidateId] });
      void qc.invalidateQueries({ queryKey: ["talents"] });
      void qc.invalidateQueries({ queryKey: ["resumes"] });
      void qc.invalidateQueries({ queryKey: ["recruitment"] });
    },
  });

  if (resumes.length === 0) {
    return (
      <Empty
        icon={FileText}
        title="还没有简历"
        description="候选人首次上传简历后会沉淀到这里"
      />
    );
  }

  return (
    <ul className="flex flex-col">
      {resumes.map((r, i) => (
        <li
          key={r.id}
          className={`flex items-start gap-3 py-2.5 ${
            i === resumes.length - 1
              ? ""
              : "border-b border-[var(--color-border-row)]"
          }`}
        >
          <div className="flex-1 flex flex-col gap-0.5 min-w-0">
            <button
              type="button"
              onClick={(event) => {
                event.preventDefault();
                event.stopPropagation();
                void onPreview(r);
              }}
              disabled={dlId === r.id}
              className="font-medium text-sm text-[var(--color-text-primary)] hover:underline text-left truncate disabled:opacity-50"
              title="在新标签页预览简历（不会下载）"
            >
              预览：{r.file_name}
            </button>
            <span className="text-[12px] text-[var(--color-text-tertiary)]">
              投递 {formatRelative(r.delivery_at)} · 来源 {r.source_email ?? (r.source === "upload" ? "手动上传" : "历史数据未记录")} · {r.parse_status}
            </span>
            <span className="text-[12px] text-[var(--color-text-secondary)] inline-flex items-center gap-1">
              应聘岗位：
              {r.applied_job_id ? (
                <Link
                  to={`/jobs/${r.applied_job_id}`}
                  className="font-medium text-[var(--color-text-primary)] hover:underline"
                >
                  {r.applied_job_title ?? r.job_title ?? "已关联岗位"}
                </Link>
              ) : (
                <span>未关联岗位</span>
              )}
            </span>
            {r.job_title && (
              <span className="text-[12px] text-[var(--color-text-tertiary)]">
                简历识别岗位：{r.job_title}
              </span>
            )}
            {canSetStage && (
              <div className="mt-1 max-w-md">
                <JobSelect
                  value={r.applied_job_id ?? ""}
                  selectedTitle={r.applied_job_title}
                  onChange={(jobId) =>
                    updateAssociation.mutate({
                      resumeId: r.id,
                      jobId: jobId || null,
                    })
                  }
                  disabled={updateAssociation.isPending}
                />
              </div>
            )}
            {associationError && (
              <span className="text-[12px] text-red-500">{associationError}</span>
            )}
            {dlErr[r.id] && (
              <span className="text-[12px] text-red-500">{dlErr[r.id]}</span>
            )}
            {r.skills.length > 0 && (
              <div className="flex flex-wrap gap-1 mt-1">
                {r.skills.slice(0, 8).map((s) => (
                  <span
                    key={s}
                    className="px-1.5 py-0.5 rounded text-[10px] bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]"
                  >
                    {s}
                  </span>
                ))}
              </div>
            )}
          </div>
          <button
            type="button"
            onClick={(event) => {
              event.preventDefault();
              event.stopPropagation();
              void onDownload(r);
            }}
            disabled={dlId === r.id}
            title="下载简历原文件"
            className="shrink-0 mt-0.5 p-1.5 rounded-md text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-subtle)] disabled:opacity-50 disabled:pointer-events-none"
          >
            {dlId === r.id ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <Download className="h-4 w-4" />
            )}
          </button>
          <Link
            to={`/resumes?resumeId=${encodeURIComponent(r.id)}`}
            title="在人才库查看并修改简历信息"
            aria-label={`在人才库修改${r.file_name}`}
            className="shrink-0 mt-0.5 inline-flex items-center gap-1 px-2 py-1 rounded-md text-[12px] text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-subtle)]"
          >
            <Pencil className="h-4 w-4" />
            编辑
          </Link>
        </li>
      ))}
    </ul>
  );
}

function Section({
  title,
  icon: Icon,
  action,
  children,
}: {
  title: string;
  icon: any;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <section className="bg-white border border-[var(--color-border-subtle)] rounded-2xl p-6 flex flex-col gap-3">
      <div className="flex items-center justify-between gap-3 text-[var(--color-text-primary)]">
        <div className="flex items-center gap-2">
          <Icon className="w-4 h-4" />
          <h3 className="font-heading font-semibold text-base">{title}</h3>
        </div>
        {action}
      </div>
      {children}
    </section>
  );
}

function TagsCard({
  tags,
  candidateId,
  canWrite,
  qc,
}: {
  tags: string[];
  candidateId: string;
  canWrite: boolean;
  qc: any;
}) {
  const [editing, setEditing] = useState<string[] | null>(null);
  const [input, setInput] = useState("");
  const save = useMutation({
    mutationFn: (next: string[]) =>
      fetchJSON<{ tags: string[] }>(`/api/talents/${candidateId}/tags`, {
        method: "PUT",
        body: JSON.stringify({ tags: next }),
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["talent", candidateId] });
      qc.invalidateQueries({ queryKey: ["talents"] });
      setInput("");
      setEditing(null);
    },
  });

  return (
    <div className="w-full xl:max-w-[420px] flex flex-col gap-2 xl:items-end">
      {editing ? (
        <div className="w-full flex flex-col gap-2 rounded-lg border border-[var(--color-border-subtle)] bg-white p-3">
          <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[var(--color-text-secondary)] font-body">
            <Tag className="w-3.5 h-3.5" />
            编辑标签
          </span>
          <div className="flex flex-wrap gap-1.5">
            {editing.map((t) => (
              <span
                key={t}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-[var(--color-bg-subtle)] text-[12px] text-[var(--color-text-primary)] font-body"
              >
                {t}
                <button
                  type="button"
                  onClick={() => setEditing(editing.filter((x) => x !== t))}
                  className="text-[var(--color-text-tertiary)] hover:text-[var(--color-danger)]"
                  aria-label={`移除 ${t}`}
                >
                  <X className="w-3 h-3" />
                </button>
              </span>
            ))}
            {editing.length === 0 && (
              <span className="text-[12px] text-[var(--color-text-tertiary)]">
                还没有标签
              </span>
            )}
          </div>
          <div className="flex gap-2">
            <input
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="输入标签后回车,例如:Java 高潜"
              onKeyDown={(e) => {
                if (e.key === "Enter" && input.trim()) {
                  e.preventDefault();
                  const next = Array.from(new Set([...editing, input.trim()]));
                  setEditing(next);
                  setInput("");
                }
              }}
              className="flex-1 px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm font-body focus:outline-none focus:border-[var(--color-text-primary)]"
            />
            <Button
              variant="secondary"
              onClick={() => setEditing(null)}
              className="px-3 py-2"
            >
              取消
            </Button>
            <Button
              onClick={() => {
                // 直接点击保存时，也提交输入框中尚未按回车确认的标签。
                const pending = input.trim();
                save.mutate(
                  pending
                    ? Array.from(new Set([...editing, pending]))
                    : editing,
                );
              }}
              disabled={save.isPending}
              className="px-3 py-2"
            >
              保存
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex items-center gap-1.5 flex-wrap xl:justify-end min-h-9 rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 py-1.5 shadow-sm">
          <span className="inline-flex items-center gap-1.5 mr-0.5 text-[12px] font-medium text-[var(--color-text-primary)] font-body">
            <Tag className="w-3.5 h-3.5" />
            标签
          </span>
          {tags.length === 0 ? (
            <span className="text-[12px] text-[var(--color-text-secondary)]">
              暂无
            </span>
          ) : (
            tags.map((t) => (
              <span
                key={t}
                className="px-2 py-0.5 rounded border border-[var(--color-border-subtle)] bg-[var(--color-bg-subtle)] text-[12px] text-[var(--color-text-primary)] font-body"
              >
                {t}
              </span>
            ))
          )}
          {canWrite && (
            <button
              type="button"
              onClick={() => setEditing([...tags])}
              className="p-1.5 rounded-md border border-[var(--color-border-subtle)] bg-[var(--color-bg-subtle)] text-[var(--color-text-primary)] hover:bg-[var(--color-bg-muted)]"
              title={tags.length === 0 ? "添加标签" : "编辑标签"}
              aria-label={tags.length === 0 ? "添加标签" : "编辑标签"}
            >
              {tags.length === 0 ? (
                <Plus className="w-3.5 h-3.5" />
              ) : (
                <Pencil className="w-3.5 h-3.5" />
              )}
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function BlacklistCard({
  cand,
  canWrite,
  qc,
}: {
  cand: TalentDetail;
  canWrite: boolean;
  qc: any;
}) {
  const confirm = useConfirm();
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");

  const add = useMutation({
    mutationFn: () =>
      fetchJSON(`/api/talents/${cand.id}/blacklist`, {
        method: "POST",
        body: JSON.stringify({ reason }),
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["talent", cand.id] });
      qc.invalidateQueries({ queryKey: ["talent-timeline", cand.id] });
      qc.invalidateQueries({ queryKey: ["talents"] });
      setOpen(false);
      setReason("");
    },
  });
  const remove = useMutation({
    mutationFn: () =>
      fetchJSON(`/api/talents/${cand.id}/blacklist`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["talent", cand.id] });
      qc.invalidateQueries({ queryKey: ["talent-timeline", cand.id] });
      qc.invalidateQueries({ queryKey: ["talents"] });
    },
  });

  return (
    <Section icon={Ban} title="黑名单">
      {cand.is_blacklisted ? (
        <div className="flex flex-col gap-2">
          <div className="text-[13px] text-[var(--color-danger)] bg-[var(--color-danger-soft)] px-3 py-2 rounded-md font-body">
            候选人已在黑名单中
            {cand.blacklist_reason && ` · ${cand.blacklist_reason}`}
          </div>
          {canWrite && (
            <Button
              variant="secondary"
              onClick={async () => {
                if (
                  await confirm({
                    title: "移出黑名单?",
                    description: "移出后该候选人将正常出现在列表与搜索中。",
                    confirmLabel: "移出",
                  })
                ) {
                  remove.mutate();
                }
              }}
            >
              移出黑名单
            </Button>
          )}
        </div>
      ) : canWrite ? (
        <>
          <Button variant="secondary" onClick={() => setOpen(true)}>
            <Ban className="w-4 h-4" />
            加入黑名单
          </Button>
          <Modal
            open={open}
            onClose={() => setOpen(false)}
            title="加入黑名单"
            description="请简要填写原因,审计中心会保留这条变更记录。"
          >
            <div className="flex flex-col gap-3">
              <textarea
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                rows={3}
                placeholder="例如:面试爽约 / 简历造假 / 客户黑名单"
                className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm font-body focus:outline-none focus:border-[var(--color-text-primary)]"
              />
              <div className="flex justify-end gap-2">
                <Button variant="secondary" onClick={() => setOpen(false)}>
                  取消
                </Button>
                <Button onClick={() => add.mutate()} disabled={add.isPending}>
                  {add.isPending ? "提交中…" : "确认加入"}
                </Button>
              </div>
            </div>
          </Modal>
        </>
      ) : (
        <div className="text-[12px] text-[var(--color-text-tertiary)]">
          候选人不在黑名单
        </div>
      )}
    </Section>
  );
}

function ResumeShareCard({ candidate }: { candidate: TalentDetail }) {
  const [open, setOpen] = useState(false);
  const [resumeId, setResumeId] = useState("");
  const [groupId, setGroupId] = useState("");
  const [ownerIds, setOwnerIds] = useState<string[]>([]);
  const [note, setNote] = useState("");
  const [idempotencyKey, setIdempotencyKey] = useState(newIdempotencyKey);
  const [result, setResult] = useState<ResumeShareResult | null>(null);

  const selectedResume = candidate.resumes.find((resume) => resume.id === resumeId);
  const jobId = selectedResume?.applied_job_id ?? "";
  const sendableResumes = candidate.resumes.filter((resume) => resume.applied_job_id);
  const {
    data: groups = [],
    isLoading: groupsLoading,
    error: groupsError,
  } = useQuery<WeComGroup[]>({
    queryKey: ["wecom-groups", "enabled"],
    queryFn: () => fetchJSON<WeComGroup[]>("/api/wecom/groups?enabled_only=true"),
    enabled: open,
  });
  const {
    data: readiness,
    isLoading: readinessLoading,
    error: readinessError,
  } = useQuery<WeComJobReadiness>({
    queryKey: ["wecom-job-readiness", jobId],
    queryFn: () => fetchJSON<WeComJobReadiness>(`/api/wecom/jobs/${jobId}/readiness`),
    enabled: open && !!jobId,
  });
  const availableOwners = readiness?.owners ?? [];

  const share = useMutation({
    mutationFn: () =>
      fetchJSON<ResumeShareResult>("/api/wecom/resume-shares", {
        method: "POST",
        body: JSON.stringify({
          candidate_id: candidate.id,
          resume_id: resumeId,
          group_id: groupId,
          owner_ids: ownerIds,
          note: note.trim() || null,
          idempotency_key: idempotencyKey,
        }),
      }),
    onSuccess: (response) => setResult(response),
    onError: (error: unknown) =>
      setResult({
        record_id: "",
        status: "failed",
        duplicate: false,
        message: error instanceof ApiError ? error.message : "发送失败，请稍后重试",
        steps: [],
      }),
  });

  function resetAttempt() {
    setIdempotencyKey(newIdempotencyKey());
    setResult(null);
    share.reset();
  }

  function openModal() {
    const first = sendableResumes[0];
    setResumeId(first?.id ?? "");
    setGroupId("");
    setOwnerIds([]);
    setNote("");
    resetAttempt();
    setOpen(true);
  }

  function closeModal() {
    if (share.isPending) return;
    setOpen(false);
  }

  return (
    <Section icon={Send} title="企业微信协作">
      <div className="flex items-center justify-between gap-4 rounded-lg border border-[var(--color-border-subtle)] bg-[var(--color-bg-canvas)] px-4 py-3">
        <div className="flex flex-col gap-0.5 min-w-0">
          <span className="text-sm font-medium text-[var(--color-text-primary)]">
            发到企业微信群
          </span>
          <span className="text-[12px] text-[var(--color-text-tertiary)] font-body">
            发送候选人摘要和原简历，可选 @ 岗位面试官
          </span>
        </div>
        <Button
          variant="secondary"
          onClick={openModal}
          disabled={sendableResumes.length === 0}
          className="shrink-0"
        >
          <Send className="w-4 h-4" />
          发到群聊
        </Button>
      </div>
      {sendableResumes.length === 0 && (
        <span className="text-[12px] text-[var(--color-warning-text)] font-body">
          候选人的简历尚未关联真实岗位，暂不能选择岗位面试官
        </span>
      )}
      <Modal
        open={open}
        onClose={closeModal}
        title="发到企业微信群"
        description="发送候选人摘要卡片及所选原简历，不会改变候选人的招聘状态。"
        width={600}
      >
        <div className="flex flex-col gap-4 pb-4">
          <label className="flex flex-col gap-1.5">
            <span className="text-[12px] text-[var(--color-text-secondary)] font-body">
              简历
            </span>
            <Select
              value={resumeId}
              onChange={(value) => {
                setResumeId(value);
                setOwnerIds([]);
                resetAttempt();
              }}
              options={sendableResumes.map((resume) => ({
                value: resume.id,
                label: resume.file_name,
                hint: `应聘岗位：${resume.applied_job_title ?? resume.job_title ?? "未命名岗位"}`,
              }))}
              disabled={share.isPending}
            />
          </label>
          <label className="flex flex-col gap-1.5">
            <span className="text-[12px] text-[var(--color-text-secondary)] font-body">
              内部群
            </span>
            <Select
              value={groupId}
              onChange={(value) => {
                setGroupId(value);
                resetAttempt();
              }}
              options={groups.map((group) => ({
                value: group.id,
                label: group.name,
                hint: group.webhook_set ? "群机器人已配置" : "群机器人未配置",
                disabled: group.provider !== "webhook" || !group.webhook_set,
              }))}
              placeholder={groupsLoading ? "加载内部群…" : "选择已接入内部群"}
              disabled={groupsLoading || share.isPending}
            />
            {groupsError && (
              <span className="text-[12px] text-[var(--color-danger)]">
                {groupsError instanceof ApiError ? groupsError.message : "内部群加载失败"}
              </span>
            )}
          </label>
          <div className="flex flex-col gap-1.5">
            <span className="text-[12px] text-[var(--color-text-secondary)] font-body">
              @ 岗位面试官（可选）
            </span>
            <div className="rounded-lg border border-[var(--color-border-subtle)] divide-y divide-[var(--color-border-row)]">
              {readinessLoading ? (
                <div className="px-3 py-3 text-[12px] text-[var(--color-text-tertiary)]">
                  加载岗位面试官…
                </div>
              ) : readinessError ? (
                <div className="px-3 py-3 text-[12px] text-[var(--color-danger)]">
                  {readinessError instanceof ApiError
                    ? readinessError.message
                    : "岗位面试官加载失败"}
                </div>
              ) : availableOwners.length === 0 ? (
                <div className="px-3 py-3 text-[12px] text-[var(--color-text-tertiary)]">
                  该岗位暂未设置面试官，可直接发送到群聊。
                </div>
              ) : (
                <>
                  {availableOwners.map((owner) => (
                    <label key={owner.id} className="flex items-center gap-3 px-3 py-2.5 text-sm">
                      <input
                        type="checkbox"
                        checked={ownerIds.includes(owner.id)}
                        disabled={share.isPending}
                        onChange={(event) => {
                          setOwnerIds((current) =>
                            event.target.checked
                              ? [...current, owner.id]
                              : current.filter((id) => id !== owner.id),
                          );
                          resetAttempt();
                        }}
                      />
                      <span className="text-[var(--color-text-primary)]">{owner.name}</span>
                      <span
                        className={`ml-auto text-[12px] ${
                          owner.is_wecom_bound
                            ? "text-[var(--color-success)]"
                            : "text-[var(--color-text-tertiary)]"
                        }`}
                      >
                        {owner.is_wecom_bound ? "可提醒" : "仅显示姓名"}
                      </span>
                    </label>
                  ))}
                  <div className="px-3 py-2 text-[12px] text-[var(--color-text-tertiary)]">
                    不勾选也可以发送；有企业微信账号的面试官可被提醒，没有账号时仅显示姓名。
                  </div>
                </>
              )}
            </div>
          </div>
          <label className="flex flex-col gap-1.5">
            <span className="text-[12px] text-[var(--color-text-secondary)] font-body">
              HR 备注（可选）
            </span>
            <textarea
              value={note}
              onChange={(event) => {
                setNote(event.target.value);
                resetAttempt();
              }}
              maxLength={1000}
              rows={3}
              placeholder="补充候选人亮点、风险或需要面试官重点确认的信息"
              disabled={share.isPending}
              className="resize-y rounded-md border border-[var(--color-border-subtle)] bg-white px-3 py-2 text-sm text-[var(--color-text-primary)] focus:border-[var(--color-text-primary)] focus:outline-none"
            />
          </label>
          {result && (
            <div
              className={`rounded-lg px-3 py-3 text-[12px] font-body ${
                result.status === "success"
                  ? "bg-[var(--color-success-soft)] text-[var(--color-success)]"
                  : "bg-[var(--color-danger-soft)] text-[var(--color-danger)]"
              }`}
            >
              <div className="font-medium">{result.message}</div>
              {result.steps.length > 0 && (
                <ul className="mt-2 flex flex-col gap-1">
                  {result.steps.map((step) => (
                    <li key={step.name} className="flex items-start justify-between gap-3">
                      <span>{RESUME_SHARE_STEP_LABEL[step.name] ?? step.name}</span>
                      <span>
                        {step.status === "success"
                          ? "成功"
                          : step.status === "failed"
                            ? `失败${step.error ? `：${step.error}` : ""}`
                            : "待执行"}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
          <div className="flex justify-end gap-2">
            <Button variant="secondary" onClick={closeModal} disabled={share.isPending}>
              {result?.status === "success" ? "关闭" : "取消"}
            </Button>
            {result?.status !== "success" && (
              <Button
                onClick={() => share.mutate()}
                disabled={
                  !resumeId ||
                  !groupId ||
                  share.isPending
                }
              >
                {share.isPending ? (
                  <Loader2 className="w-4 h-4 animate-spin" />
                ) : (
                  <Send className="w-4 h-4" />
                )}
                {share.isPending ? "发送中…" : result?.status === "failed" ? "重试" : "确认发送"}
              </Button>
            )}
          </div>
        </div>
      </Modal>
    </Section>
  );
}

function NotesCard({
  candidateId,
  notes,
  canWrite,
  qc,
}: {
  candidateId: string;
  notes: NoteRow[];
  canWrite: boolean;
  qc: any;
}) {
  const [content, setContent] = useState("");
  const add = useMutation({
    mutationFn: () =>
      fetchJSON<NoteRow>(`/api/talents/${candidateId}/notes`, {
        method: "POST",
        body: JSON.stringify({ content: content.trim() }),
      }),
    onSuccess: () => {
      setContent("");
      qc.invalidateQueries({ queryKey: ["talent", candidateId] });
      qc.invalidateQueries({ queryKey: ["talent-timeline", candidateId] });
    },
  });

  return (
    <Section icon={MessageCircle} title="备注">
      {canWrite && (
        <div className="flex flex-col gap-2">
          <textarea
            value={content}
            onChange={(e) => setContent(e.target.value)}
            rows={2}
            placeholder="记录你对这位候选人的判断,例如:'适合做技术面 2-3 轮' '需要 review 项目真实性'"
            className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm font-body focus:outline-none focus:border-[var(--color-text-primary)]"
          />
          <Button
            onClick={() => add.mutate()}
            disabled={!content.trim() || add.isPending}
            className="self-start"
          >
            <Plus className="w-4 h-4" />
            添加备注
          </Button>
        </div>
      )}
      {notes.length === 0 ? (
        <Empty
          icon={ClipboardList}
          title="还没有备注"
          description="备注会自动出现在右侧时间线"
        />
      ) : (
        <ul className="flex flex-col gap-2">
          {notes.map((n) => (
            <li
              key={n.id}
              className="flex flex-col gap-0.5 p-3 rounded-lg bg-[var(--color-bg-canvas)] border border-[var(--color-border-subtle)]"
            >
              <span className="text-[12px] text-[var(--color-text-tertiary)] font-body">
                {n.author_email} · {formatRelative(n.created_at)}
              </span>
              <span className="text-[13px] text-[var(--color-text-primary)] font-body whitespace-pre-wrap break-words">
                {n.content}
              </span>
            </li>
          ))}
        </ul>
      )}
    </Section>
  );
}

function RoundsCard({
  candidateId,
  rounds,
  jobs,
  candidateEmail,
  currentUserEmail,
  canWrite,
  qc,
}: {
  candidateId: string;
  rounds: Round[];
  jobs: { id: string; title: string | null }[];
  candidateEmail: string | null;
  currentUserEmail: string;
  canWrite: boolean;
  qc: any;
}) {
  const [open, setOpen] = useState(false);
  const [stage, setStage] = useState("initial");
  const [jobId, setJobId] = useState(jobs[0]?.id ?? "");
  const [scheduledAt, setScheduledAt] = useState("");
  const [scheduledEndAt, setScheduledEndAt] = useState("");
  const [interviewMethod, setInterviewMethod] = useState<"online" | "offline">("online");
  const [location, setLocation] = useState("");
  const [meetingUrl, setMeetingUrl] = useState("");
  const [notifyEmail, setNotifyEmail] = useState(candidateEmail ?? "");
  const [notifyCandidate, setNotifyCandidate] = useState(true);
  const [attendeeEmails, setAttendeeEmails] = useState<string[]>([]);
  const [attendeeInput, setAttendeeInput] = useState("");
  const [emailRoundId, setEmailRoundId] = useState<string | null>(null);
  const [emailDraft, setEmailDraft] = useState<CandidateEmailDraft | null>(null);
  const [emailError, setEmailError] = useState<string | null>(null);
  const [editingRoundId, setEditingRoundId] = useState<string | null>(null);
  const [endingRoundId, setEndingRoundId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const { data: jobInterviewers } = useQuery<JobInterviewer[]>({
    queryKey: ["job", jobId, "owners"],
    queryFn: () => fetchJSON<JobInterviewer[]>(`/api/jobs/${jobId}/owners`),
    enabled: open && !!jobId,
  });
  // 重新关联简历岗位后，历史轮次仍保留原岗位，改期时按真实 ID 补取名称。
  const { data: editingRoundJob, error: editingRoundJobError } = useQuery<{ id: string; title: string }>({
    queryKey: ["job", jobId],
    queryFn: () => fetchJSON<{ id: string; title: string }>(`/api/jobs/${jobId}`),
    enabled: open && !!editingRoundId && !!jobId && !jobs.some((job) => job.id === jobId),
  });

  useEffect(() => {
    if (!open || editingRoundId) return;
    const defaults = [
      currentUserEmail,
      ...(jobInterviewers ?? []).map((owner) => owner.email ?? ""),
    ]
      .map((email) => email.trim().toLowerCase())
      .filter(Boolean);
    setAttendeeEmails([...new Set(defaults)]);
  }, [currentUserEmail, editingRoundId, jobId, jobInterviewers, open]);

  const schedulePayload = () => ({
    scheduled_at: new Date(scheduledAt).toISOString(),
    scheduled_end_at: new Date(scheduledEndAt).toISOString(),
    interview_method: interviewMethod,
    location: location || null,
    meeting_url: interviewMethod === "online" ? meetingUrl || null : null,
    calendar_attendee_emails: attendeeEmails,
    notify_email: notifyEmail || null,
    notify_candidate_email: notifyCandidate,
  });

  const createRound = useMutation({
    mutationFn: () => {
      const jobRounds = rounds.filter((round) => round.job_id === jobId);
      // 同一岗位的初试、复试、终试共用连续轮次，重复创建同一阶段也继续递增。
      const roundNo = Math.max(0, ...jobRounds.map((round) => round.round_no)) + 1;
      return fetchJSON<Round>(
        `/api/candidates/${candidateId}/jobs/${jobId}/round`,
        {
          method: "POST",
          body: JSON.stringify({
            stage,
            round_no: roundNo,
            ...schedulePayload(),
          }),
        },
      );
    },
    onSuccess: (round) => {
      qc.invalidateQueries({ queryKey: ["talent-rounds", candidateId] });
      setOpen(false);
      setEditingRoundId(null);
      setScheduledAt("");
      setScheduledEndAt("");
      setActionError(null);
      setActionNotice(round.warning ?? null);
      if (round.candidate_email_status === "draft") void openCandidateEmail(round.id);
    },
    onError: (e) => setActionError(e instanceof ApiError ? e.message : "面试排期失败"),
  });

  const reschedule = useMutation({
    mutationFn: (roundId: string) =>
      fetchJSON<Round>(`/api/rounds/${roundId}/reschedule`, {
        method: "POST",
        body: JSON.stringify(schedulePayload()),
      }),
    onSuccess: (round) => {
      qc.invalidateQueries({ queryKey: ["talent-rounds", candidateId] });
      setOpen(false);
      setEditingRoundId(null);
      setActionError(null);
      setActionNotice(null);
      if (round.candidate_email_status === "draft") void openCandidateEmail(round.id);
    },
    onError: (e) => setActionError(e instanceof ApiError ? e.message : "改期失败"),
  });
  const notifyAction = useMutation({
    mutationFn: ({ id, action }: { id: string; action: "notify" | "cancel" }) =>
      fetchJSON<Round>(`/api/rounds/${id}/${action}`, { method: "POST" }),
    onSuccess: (round, variables) => {
      qc.invalidateQueries({ queryKey: ["talent-rounds", candidateId] });
      qc.invalidateQueries({ queryKey: ["recruitment"] });
      if (variables.action === "cancel" && round.candidate_email_status === "draft") {
        void openCandidateEmail(round.id);
      }
    },
    onError: (e) => setActionError(e instanceof ApiError ? e.message : "通知操作失败"),
  });
  const updateStatus = useMutation({
    mutationFn: ({
      id,
      status,
    }: {
      id: string;
      status: "in_progress" | "passed" | "failed" | "no_show";
    }) =>
      fetchJSON<Round>(`/api/rounds/${id}`, {
        method: "PUT",
        body: JSON.stringify({ status }),
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["talent", candidateId] });
      qc.invalidateQueries({ queryKey: ["talents"] });
      qc.invalidateQueries({ queryKey: ["talent-rounds", candidateId] });
      qc.invalidateQueries({ queryKey: ["recruitment"] });
      setEndingRoundId(null);
      setActionError(null);
    },
    onError: (e) => setActionError(e instanceof ApiError ? e.message : "面试状态更新失败"),
  });

  async function openCandidateEmail(roundId: string) {
    setEmailError(null);
    try {
      const draft = await fetchJSON<CandidateEmailDraft>(
        `/api/rounds/${roundId}/candidate-email`,
      );
      setEmailRoundId(roundId);
      setEmailDraft(draft);
    } catch (error) {
      setActionError(error instanceof ApiError ? error.message : "邮件草稿加载失败");
    }
  }

  const sendCandidateEmail = useMutation({
    mutationFn: async () => {
      if (!emailRoundId || !emailDraft) throw new Error("邮件草稿不存在");
      return fetchJSON<Round>(`/api/rounds/${emailRoundId}/candidate-email/send`, {
        method: "POST",
        body: JSON.stringify({
          recipient_email: emailDraft.recipient_email,
          subject: emailDraft.subject,
          text: emailDraft.text,
          html: emailDraft.html,
          confirmation: "确认发送",
        }),
      });
    },
    onSuccess: (round) => {
      qc.invalidateQueries({ queryKey: ["talent-rounds", candidateId] });
      if (round.candidate_email_status === "failed") {
        setEmailDraft((draft) =>
          draft
            ? { ...draft, status: "failed", error: round.candidate_email_error }
            : draft,
        );
        setEmailError(round.candidate_email_error ?? "邮件发送失败");
        return;
      }
      setEmailDraft(null);
      setEmailRoundId(null);
      setEmailError(null);
    },
    onError: (error) =>
      setEmailError(error instanceof ApiError ? error.message : "邮件发送失败"),
  });

  const ordered = ["initial", "second", "final"];
  const endingRound = rounds.find((round) => round.id === endingRoundId);

  return (
    <Section icon={Video} title="面试轮次">
      {rounds.length === 0 ? (
        <Empty
          icon={Video}
          title="还没有面试轮次"
          description="为候选人安排初试 / 复试 / 终试"
        />
      ) : (
        <ul className="flex flex-col gap-2">
          {rounds.map((r) => (
            <li
              key={r.id}
              className="flex flex-col gap-3 p-4 rounded-lg bg-[var(--color-bg-canvas)] border border-[var(--color-border-subtle)] sm:flex-row sm:items-center"
            >
              <span className="self-start px-2.5 py-1 rounded text-[13px] font-medium font-body bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]">
                {ROUND_STAGE_LABEL[r.stage] ?? r.stage}
              </span>
              <div className="flex-1 flex flex-col gap-1 min-w-0">
                <span className="text-[15px] font-medium text-[var(--color-text-primary)] font-body">
                  第 {r.round_no} 轮
                </span>
                <span className="text-sm text-[var(--color-text-secondary)] font-body">
                  {ROUND_STATUS_LABEL[r.status] ?? r.status}
                  {r.scheduled_at && ` · ${new Date(r.scheduled_at).toLocaleString("zh-CN")}`}
                  {r.score !== null && ` · 评分 ${r.score}`}
                </span>
                <span className="text-[13px] text-[var(--color-text-tertiary)] font-body">
                  邮件 {roundNotifyLabel(r.candidate_email_status)} · 日程 {calendarStatusLabel(r.calendar_status)} · 群通知 {roundNotifyLabel(r.group_notify_status)}
                </span>
                {(r.candidate_email_error || r.calendar_error || r.group_notify_error) && (
                  <span className="text-[13px] text-[var(--color-danger)] font-body">
                    {r.candidate_email_error || r.calendar_error || r.group_notify_error}
                  </span>
                )}
              </div>
              {canWrite && ["pending", "scheduled", "in_progress"].includes(r.status) && (
                <div className="flex flex-wrap items-center gap-2 sm:justify-end">
                  {!["not_requested", "cancelled"].includes(r.candidate_email_status) && (
                    <Button
                      variant="secondary"
                      onClick={() => void openCandidateEmail(r.id)}
                      disabled={["queued", "sending"].includes(r.candidate_email_status)}
                      className="px-3 py-2"
                    >
                      {r.candidate_email_status === "success"
                        ? "再次发送邮件"
                        : r.candidate_email_status === "failed"
                          ? "重新确认邮件"
                          : r.candidate_email_status === "draft"
                            ? "确认邮件"
                            : "邮件发送中"}
                    </Button>
                  )}
                  {r.status === "pending" && r.group_notify_status === "failed" && (
                      <Button
                        variant="secondary"
                        onClick={() => {
                          setActionError(null);
                          notifyAction.mutate({ id: r.id, action: "notify" });
                        }}
                        disabled={notifyAction.isPending}
                        className="px-3 py-2"
                      >
                        重试通知
                      </Button>
                    )}
                  {["pending", "scheduled"].includes(r.status) && (
                    <Button
                      variant="secondary"
                      onClick={() => {
                        setActionError(null);
                        setEditingRoundId(r.id);
                        setJobId(r.job_id);
                        setStage(r.stage);
                        setScheduledAt(r.scheduled_at ? formatDateTimeLocal(new Date(r.scheduled_at)) : "");
                        setScheduledEndAt(r.scheduled_end_at ? formatDateTimeLocal(new Date(r.scheduled_end_at)) : "");
                        setLocation(r.location ?? "");
                        setMeetingUrl(r.meeting_url ?? "");
                        setInterviewMethod(r.interview_method);
                        setNotifyEmail(r.notify_email ?? candidateEmail ?? "");
                        setAttendeeEmails(r.calendar_attendee_emails);
                        setNotifyCandidate(r.candidate_email_status !== "not_requested");
                        setOpen(true);
                      }}
                      className="px-3 py-2"
                    >
                      改期
                    </Button>
                  )}
                  {["pending", "scheduled"].includes(r.status) && (
                    <Button
                      variant="secondary"
                      onClick={() => {
                        setActionError(null);
                        notifyAction.mutate({ id: r.id, action: "cancel" });
                      }}
                      disabled={notifyAction.isPending}
                      className="px-3 py-2 text-[var(--color-danger)]"
                    >
                      取消面试
                    </Button>
                  )}
                  {/* 已排期必须由 HR 手动开始，进入面试中后才能登记最终结果。 */}
                  {r.status === "scheduled" && (
                    <Button
                      onClick={() => {
                        setActionError(null);
                        updateStatus.mutate({ id: r.id, status: "in_progress" });
                      }}
                      disabled={updateStatus.isPending}
                      className="px-4 py-2"
                    >
                      开始面试
                    </Button>
                  )}
                  {r.status === "in_progress" && (
                    <Button
                      onClick={() => {
                        setActionError(null);
                        setEndingRoundId(r.id);
                      }}
                      className="px-4 py-2"
                    >
                      结束面试
                    </Button>
                  )}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
      {actionError && !open && !endingRoundId && (
        <div className="rounded-lg bg-[var(--color-danger-soft)] px-3 py-2 text-sm text-[var(--color-danger)]">
          {actionError}
        </div>
      )}
      {actionNotice && !open && !endingRoundId && (
        <div className="rounded-lg bg-[var(--color-warning-soft)] px-3 py-2 text-sm text-[var(--color-warning-text)]">
          {actionNotice}
        </div>
      )}
      {canWrite && (
        <Button variant="secondary" onClick={() => {
          setEditingRoundId(null);
          // 岗位可能在关联简历后才更新，打开排期时同步实际岗位 ID。
          setJobId(jobs[0]?.id ?? "");
          // 新增排期不沿用上一轮改期的时间、方式和邮件设置。
          setStage("initial");
          setScheduledAt("");
          setScheduledEndAt("");
          setInterviewMethod("online");
          setLocation("");
          setMeetingUrl("");
          setNotifyEmail(candidateEmail ?? "");
          setNotifyCandidate(true);
          setAttendeeInput("");
          setActionError(null);
          setOpen(true);
        }} className="self-start">
          <Plus className="w-4 h-4" />
          新增轮次
        </Button>
      )}
      <Modal
        open={open}
        onClose={() => setOpen(false)}
        title={editingRoundId ? "修改面试排期" : "新增面试排期"}
        description="先保存排期；候选人邮件会在下一步确认后发送"
      >
        <div className="flex flex-col gap-3">
          <label className="flex flex-col gap-1">
            <span className="text-[12px] text-[var(--color-text-secondary)] font-body">
              岗位
            </span>
            <select
              value={jobId}
              onChange={(e) => setJobId(e.target.value)}
              // 改期接口只更新排期信息，岗位和阶段保持原轮次归属。
              disabled={!!editingRoundId}
              className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm font-body focus:outline-none focus:border-[var(--color-text-primary)]"
            >
              {jobs.map((j) => (
                <option key={j.id} value={j.id}>
                  {j.title ?? "未知岗位"}
                </option>
              ))}
              {editingRoundId && !jobs.some((job) => job.id === jobId) && (
                <option value={jobId}>
                  {editingRoundJob?.title ?? (editingRoundJobError ? "原排期岗位（名称加载失败）" : "原排期岗位（名称加载中…）")}
                </option>
              )}
            </select>
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-[12px] text-[var(--color-text-secondary)] font-body">
              阶段
            </span>
            <select
              value={stage}
              onChange={(e) => setStage(e.target.value)}
              disabled={!!editingRoundId}
              className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm font-body focus:outline-none focus:border-[var(--color-text-primary)]"
            >
              {ordered.map((s) => (
                <option key={s} value={s}>
                  {ROUND_STAGE_LABEL[s]}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-[12px] text-[var(--color-text-secondary)]">面试方式</span>
            <Select
              value={interviewMethod}
              onChange={(value) => {
                const method = value as "online" | "offline";
                setInterviewMethod(method);
                // 默认地点由明确的面试方式决定，HR 可继续修改实际地址。
                setLocation(method === "offline" ? "北京海淀区海龙大厦H座1426" : "");
                if (method === "offline") setMeetingUrl("");
              }}
              options={[{ value: "online", label: "线上" }, { value: "offline", label: "线下" }]}
            />
          </label>
          <div className="grid grid-cols-2 gap-3">
            <label className="flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">开始时间</span><input type="datetime-local" value={scheduledAt} onChange={(e) => {
              const value = e.target.value;
              setScheduledAt(value);
              if (!editingRoundId) setScheduledEndAt(value ? addInterviewDuration(value) : "");
            }} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>
            <label className="flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">结束时间</span><input type="datetime-local" value={scheduledEndAt} onChange={(e) => setScheduledEndAt(e.target.value)} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>
            <label className="flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">地点</span><input value={location} onChange={(e) => setLocation(e.target.value)} placeholder="会议室或线上" className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>
            {interviewMethod === "online" && <label className="flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">会议链接（可选）</span><input value={meetingUrl} onChange={(e) => setMeetingUrl(e.target.value)} placeholder="腾讯会议等链接" className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>}
          </div>
          <div className="flex flex-col gap-2">
            <span className="text-[12px] text-[var(--color-text-secondary)]">日程参与人邮箱</span>
            <div className="flex flex-wrap gap-2">
              {attendeeEmails.map((email) => (
                <span key={email} className="inline-flex items-center gap-1 rounded-md border border-[var(--color-border-subtle)] bg-[var(--color-bg-subtle)] px-2 py-1 text-[12px]">
                  {email}
                  <button
                    type="button"
                    onClick={() => setAttendeeEmails((current) => current.filter((item) => item !== email))}
                    aria-label={`移除 ${email}`}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </span>
              ))}
            </div>
            <div className="flex gap-2">
              <input
                type="email"
                value={attendeeInput}
                onChange={(event) => setAttendeeInput(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key !== "Enter") return;
                  event.preventDefault();
                  const email = attendeeInput.trim().toLowerCase();
                  if (!email || !email.includes("@")) return;
                  setAttendeeEmails((current) => [...new Set([...current, email])]);
                  setAttendeeInput("");
                }}
                placeholder="增加参与人邮箱"
                className="min-w-0 flex-1 px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm"
              />
              <Button
                type="button"
                variant="secondary"
                onClick={() => {
                  const email = attendeeInput.trim().toLowerCase();
                  if (!email || !email.includes("@")) {
                    setActionError("请输入有效的参与人邮箱");
                    return;
                  }
                  setAttendeeEmails((current) => [...new Set([...current, email])]);
                  setAttendeeInput("");
                  setActionError(null);
                }}
              >
                添加
              </Button>
            </div>
            {(jobInterviewers ?? []).filter((owner) => !owner.email).length > 0 && (
              <span className="text-[12px] text-[var(--color-warning-text)]">
                {(jobInterviewers ?? []).filter((owner) => !owner.email).map((owner) => owner.name).join("、")} 未填写邮箱，不会加入日程。
              </span>
            )}
          </div>
          <label className="flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">候选人邮箱</span><input type="email" value={notifyEmail} onChange={(e) => setNotifyEmail(e.target.value)} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>
          <div className="flex flex-col gap-2 rounded-lg bg-[var(--color-bg-muted)] p-3 text-[12px] text-[var(--color-text-secondary)]">
            <label className="flex items-center gap-2"><input type="checkbox" checked={notifyCandidate} onChange={(e) => setNotifyCandidate(e.target.checked)} />准备候选人面试邀请</label>
          </div>
          {actionError && <div className="rounded-lg bg-[var(--color-danger-soft)] px-3 py-2 text-[12px] text-[var(--color-danger)]">{actionError}</div>}
          <div className="flex justify-end gap-2">
            <Button variant="secondary" onClick={() => setOpen(false)}>取消</Button>
            <Button
              onClick={() => {
                setActionError(null);
                if (!scheduledAt || !scheduledEndAt) {
                  setActionError("请填写完整的开始和结束时间");
                  return;
                }
                if (new Date(scheduledEndAt) <= new Date(scheduledAt)) {
                  setActionError("结束时间必须晚于开始时间");
                  return;
                }
                if (attendeeEmails.length === 0) {
                  setActionError("请至少保留一个日程参与人邮箱");
                  return;
                }
                if (notifyCandidate && !notifyEmail.trim()) {
                  setActionError("发送候选人邮件需要填写邮箱");
                  return;
                }
                if (editingRoundId) reschedule.mutate(editingRoundId);
                else createRound.mutate();
              }}
              disabled={!jobId || createRound.isPending || reschedule.isPending}
            >
              {createRound.isPending || reschedule.isPending ? "处理中…" : editingRoundId ? "保存改期" : "保存排期"}
            </Button>
          </div>
        </div>
      </Modal>
      <Modal
        open={!!emailDraft}
        onClose={() => {
          setEmailDraft(null);
          setEmailRoundId(null);
          setEmailError(null);
        }}
        title={emailDraft?.kind === "cancellation" ? "确认候选人面试取消邮件" : "确认候选人面试邮件"}
        description={
          emailDraft?.status === "success"
            ? "该邮件已经发送过，再次确认会再次发送给候选人"
            : emailDraft?.kind === "cancellation"
              ? "面试已取消；请预览取消通知，确认后才会发送给候选人"
              : "请预览或修改邮件内容，确认后才会发送给候选人"
        }
        width={760}
      >
        {emailDraft && (
          <div className="flex flex-col gap-3 pb-4">
            <label className="flex flex-col gap-1">
              <span className="text-[12px] text-[var(--color-text-secondary)]">收件邮箱</span>
              <input type="email" value={emailDraft.recipient_email} onChange={(event) => setEmailDraft({ ...emailDraft, recipient_email: event.target.value })} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[12px] text-[var(--color-text-secondary)]">邮件主题</span>
              <input value={emailDraft.subject} onChange={(event) => setEmailDraft({ ...emailDraft, subject: event.target.value })} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[12px] text-[var(--color-text-secondary)]">纯文本正文</span>
              <textarea rows={12} value={emailDraft.text} onChange={(event) => setEmailDraft({ ...emailDraft, text: event.target.value })} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm font-mono" />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[12px] text-[var(--color-text-secondary)]">HTML 正文（可选）</span>
              <textarea rows={8} value={emailDraft.html ?? ""} onChange={(event) => setEmailDraft({ ...emailDraft, html: event.target.value || null })} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm font-mono" />
            </label>
            {emailError && <div className="rounded-lg bg-[var(--color-danger-soft)] px-3 py-2 text-sm text-[var(--color-danger)]">{emailError}</div>}
            <div className="flex justify-end gap-2">
              <Button variant="secondary" onClick={() => {
                setEmailDraft(null);
                setEmailRoundId(null);
                setEmailError(null);
              }}>稍后确认</Button>
              <Button
                onClick={() => {
                  setEmailError(null);
                  if (!emailDraft.recipient_email.trim() || !emailDraft.subject.trim() || !emailDraft.text.trim()) {
                    setEmailError("请填写收件邮箱、邮件主题和纯文本正文");
                    return;
                  }
                  if (
                    emailDraft.status === "success" &&
                    !window.confirm("该候选人邮件已经发送过，确定要再次发送吗？")
                  ) {
                    return;
                  }
                  sendCandidateEmail.mutate();
                }}
                disabled={sendCandidateEmail.isPending}
              >
                <Send className="w-4 h-4" />
                {sendCandidateEmail.isPending ? "发送中…" : "确认发送"}
              </Button>
            </div>
          </div>
        )}
      </Modal>
      <Modal
        open={!!endingRoundId}
        onClose={() => setEndingRoundId(null)}
        title="结束面试"
        description={
          endingRound
            ? `${ROUND_STAGE_LABEL[endingRound.stage] ?? endingRound.stage} · 第 ${endingRound.round_no} 轮`
            : undefined
        }
        width={440}
      >
        <div className="flex flex-col gap-5 pb-4">
          <p className="text-sm text-[var(--color-text-secondary)] font-body">
            请选择本轮面试结果，提交后轮次将结束。
          </p>
          {actionError && (
            <div className="rounded-lg bg-[var(--color-danger-soft)] px-3 py-2 text-sm text-[var(--color-danger)]">
              {actionError}
            </div>
          )}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <Button
              variant="secondary"
              onClick={() =>
                endingRoundId && updateStatus.mutate({ id: endingRoundId, status: "no_show" })
              }
              disabled={updateStatus.isPending}
              className="px-3 text-[var(--color-warning-text)]"
            >
              未到场
            </Button>
            <Button
              variant="secondary"
              onClick={() =>
                endingRoundId && updateStatus.mutate({ id: endingRoundId, status: "failed" })
              }
              disabled={updateStatus.isPending}
              className="text-[var(--color-danger)]"
            >
              面试未通过
            </Button>
            <Button
              onClick={() =>
                endingRoundId && updateStatus.mutate({ id: endingRoundId, status: "passed" })
              }
              disabled={updateStatus.isPending}
            >
              {updateStatus.isPending ? "提交中…" : "面试通过"}
            </Button>
          </div>
        </div>
      </Modal>
    </Section>
  );
}

function OffersCard({
  candidateId,
  offers,
  jobs,
  candidateEmail,
  canWrite,
  qc,
}: {
  candidateId: string;
  offers: Offer[];
  jobs: { id: string; title: string | null }[];
  candidateEmail: string | null;
  canWrite: boolean;
  qc: any;
}) {
  const [open, setOpen] = useState(false);
  const [jobId, setJobId] = useState(jobs[0]?.id ?? "");
  const [offerType, setOfferType] = useState<Offer["offer_type"]>("social");
  const [salary, setSalary] = useState("");
  const [startDate, setStartDate] = useState("");
  const [workLocation, setWorkLocation] = useState("");
  const [recipientEmail, setRecipientEmail] = useState(candidateEmail ?? "");
  const [note, setNote] = useState("");
  const [attachmentFile, setAttachmentFile] = useState<File | null>(null);
  const [createdOfferId, setCreatedOfferId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [emailPreviewId, setEmailPreviewId] = useState<string | null>(null);
  // 预览和列表共用同一份 Offer，轮询返回发送结果时不会被旧弹窗状态覆盖。
  const emailPreview = offers.find((offer) => offer.id === emailPreviewId) ?? null;

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["talent-offers", candidateId] });
    qc.invalidateQueries({ queryKey: ["recruitment"] });
  };
  const finishCreate = () => {
    refresh();
    setOpen(false);
    setSalary("");
    setOfferType("social");
    setStartDate("");
    setWorkLocation("");
    setNote("");
    setAttachmentFile(null);
    setCreatedOfferId(null);
    setError(null);
  };
  const updateOfferCache = (updated: Offer) => {
    qc.setQueryData(
      ["talent-offers", candidateId],
      (current: Offer[] | undefined) =>
        current?.some((offer) => offer.id === updated.id)
          ? current.map((offer) => (offer.id === updated.id ? updated : offer))
          : [updated, ...(current ?? [])],
    );
  };
  const prepareOffer = useMutation({
    mutationFn: ({ id }: { id: string; afterCreate?: boolean }) =>
      fetchJSON<Offer>(`/api/offers/${id}/prepare`, { method: "POST" }),
    onSuccess: (offer, variables) => {
      updateOfferCache(offer);
      setEmailPreviewId(offer.id);
      setError(null);
      refresh();
      if (variables.afterCreate) finishCreate();
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : "Offer 邮件预览生成失败"),
  });
  const uploadAttachment = useMutation({
    mutationFn: ({ id, file }: { id: string; file: File; closeAfterSuccess?: boolean }) => {
      const body = new FormData();
      body.append("file", file);
      return fetchJSON<Offer>(`/api/offers/${id}/attachment`, {
        method: "POST",
        body,
      });
    },
    onSuccess: (offer, variables) => {
      updateOfferCache(offer);
      refresh();
      if (variables.closeAfterSuccess) {
        setAttachmentFile(null);
        prepareOffer.mutate({ id: offer.id, afterCreate: true });
      } else setError(null);
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : "上传邮件附件失败"),
  });
  const createOffer = useMutation({
    mutationFn: () =>
      fetchJSON<Offer>("/api/offers", {
        method: "POST",
        body: JSON.stringify({
          candidate_id: candidateId,
          job_id: jobId,
          offer_type: offerType,
          salary: offerType === "intern" ? salary : null,
          // Offer 只记录入职日，不做时区换算，避免北京时间零点被转换成前一天。
          pay_date: startDate ? `${startDate}T00:00:00` : null,
          work_location: workLocation || null,
          probation: null,
          recipient_email: recipientEmail || null,
          note: note || null,
        }),
      }),
    onSuccess: (offer) => {
      updateOfferCache(offer);
      setCreatedOfferId(offer.id);
      if (attachmentFile) {
        uploadAttachment.mutate({ id: offer.id, file: attachmentFile, closeAfterSuccess: true });
      } else {
        prepareOffer.mutate({ id: offer.id, afterCreate: true });
      }
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : "创建 Offer 失败"),
  });
  const sendOffer = useMutation({
    mutationFn: (id: string) =>
      fetchJSON<Offer>(`/api/offers/${id}/send`, {
        method: "POST",
        body: JSON.stringify({ confirmation: "确认发送" }),
      }),
    onSuccess: (offer) => {
      updateOfferCache(offer);
      setEmailPreviewId(offer.id);
      setError(null);
      refresh();
    },
    onError: (e) => {
      setError(e instanceof ApiError ? e.message : "Offer 邮件发送失败");
      refresh();
    },
  });
  const offerActionPending = createOffer.isPending || uploadAttachment.isPending || prepareOffer.isPending;
  const openOfferForm = () => {
    setJobId(jobs[0]?.id ?? "");
    setOfferType("social");
    setSalary("");
    setStartDate("");
    setWorkLocation("");
    setRecipientEmail(candidateEmail ?? "");
    setNote("");
    setAttachmentFile(null);
    setCreatedOfferId(null);
    setError(null);
    setOpen(true);
  };
  const closeOfferForm = () => {
    if (offerActionPending) return;
    if (createdOfferId) refresh();
    setOpen(false);
    setAttachmentFile(null);
    setCreatedOfferId(null);
    setError(null);
  };

  return (
    <Section icon={ClipboardList} title="Offer">
      {offers.length === 0 ? (
        <Empty icon={ClipboardList} title="还没有 Offer" description="填写内容、预览邮件并通过邮件真实发送" />
      ) : (
        <ul className="flex flex-col gap-2">
          {offers.map((offer) => (
            <li key={offer.id} className="flex items-center gap-3 p-3 rounded-lg bg-[var(--color-bg-canvas)] border border-[var(--color-border-subtle)]">
                <span className="px-2 py-0.5 rounded text-[12px] font-medium font-body bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]">
                {offerTypeLabel(offer.offer_type)} · {OFFER_STATUS_LABEL[offer.status] ?? offer.status}
              </span>
              <div className="flex-1 flex flex-col gap-0.5 min-w-0">
                <span className="text-[13px] text-[var(--color-text-primary)] font-body">{offer.salary ?? "—"} · {offer.recipient_email ?? "未填写邮箱"}</span>
                {offer.has_attachment && offer.attachment_file_name && (
                  <span className="text-[12px] text-[var(--color-text-secondary)] font-body">邮件附件：{offer.attachment_file_name}{offer.attachment_size ? ` · ${formatBytes(offer.attachment_size)}` : ""}</span>
                )}
                <span className={`text-[12px] font-body ${offer.delivery_status === "failed" ? "text-[var(--color-danger)]" : "text-[var(--color-text-tertiary)]"}`}>
                  {offer.delivery_status === "sent" ? (offer.status === "sent" ? "邮件已发送，等待候选人确认" : `邮件已发送，${OFFER_STATUS_LABEL[offer.status] ?? offer.status}`) : offer.delivery_status === "failed" ? `发送失败：${offer.delivery_error ?? "未知错误"}` : ["queued", "sending"].includes(offer.delivery_status) ? "邮件发送中" : offer.delivery_status === "ready" ? "邮件已预览，待确认发送" : "草稿，尚未生成邮件预览"}
                </span>
              </div>
              {canWrite && offer.status === "draft" && !["queued", "sending", "sent"].includes(offer.delivery_status) && (
                <label className="cursor-pointer text-[12px] text-[var(--color-text-secondary)] hover:underline">
                  <input
                    type="file"
                    className="sr-only"
                    onChange={(e) => {
                      const file = e.target.files?.[0];
                      e.currentTarget.value = "";
                      if (!file) return;
                      if (file.size > OFFER_ATTACHMENT_MAX_BYTES) {
                        setError("附件超过 20 MB 限制，请选择更小的文件");
                        return;
                      }
                      setError(null);
                      uploadAttachment.mutate({ id: offer.id, file });
                    }}
                    disabled={uploadAttachment.isPending}
                  />
                  {offer.has_attachment ? "替换附件" : "上传附件"}
                </label>
              )}
              {canWrite && offer.status === "draft" && !["queued", "sending"].includes(offer.delivery_status) && (
                <button
                  type="button"
                  onClick={() => prepareOffer.mutate({ id: offer.id })}
                  disabled={prepareOffer.isPending}
                  className="text-[12px] text-[var(--color-success)] hover:underline disabled:opacity-50"
                >
                  {offer.delivery_status === "failed" ? "预览并重试" : offer.delivery_status === "ready" ? "重新预览" : "预览邮件"}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {error && !open && !emailPreview && <div className="rounded-lg bg-[var(--color-danger-soft)] px-3 py-2 text-[12px] text-[var(--color-danger)]">{error}</div>}
      {canWrite && (
        <Button variant="secondary" onClick={openOfferForm} className="self-start">
          <Plus className="w-4 h-4" />发起 Offer
        </Button>
      )}
      <Modal open={open} onClose={closeOfferForm} title="发起 Offer" description="创建草稿后将自动打开邮件模板预览">
        <div className="grid grid-cols-2 gap-3">
          <label className="col-span-2 flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">岗位</span><select value={jobId} onChange={(e) => setJobId(e.target.value)} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm">{jobs.map((job) => <option key={job.id} value={job.id}>{job.title ?? "未知岗位"}</option>)}</select></label>
          <label className="col-span-2 flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">邮件模板</span><select value={offerType} onChange={(e) => { const next = e.target.value as Offer["offer_type"]; setOfferType(next); if (next === "intern") setAttachmentFile(null); }} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm">{OFFER_TYPE_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}</select></label>
          {offerType === "intern" && <label className="flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">日薪</span><input value={salary} onChange={(e) => setSalary(e.target.value)} placeholder="如：300" className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>}
          <label className="flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">入职日期</span><input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>
          <label className="flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">工作地点</span><select value={workLocation} onChange={(e) => setWorkLocation(e.target.value)} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm"><option value="">请选择地址</option>{OFFER_LOCATIONS.map((location) => <option key={location} value={location}>{location}</option>)}</select></label>
          <label className="col-span-2 flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">候选人邮箱</span><input type="email" value={recipientEmail} onChange={(e) => setRecipientEmail(e.target.value)} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>
          <label className="col-span-2 flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">补充说明</span><textarea value={note} onChange={(e) => setNote(e.target.value)} rows={3} className="px-3 py-2 rounded-md bg-white border border-[var(--color-border-subtle)] text-sm" /></label>
          {offerType !== "intern" && <label className="col-span-2 flex flex-col gap-1"><span className="text-[12px] text-[var(--color-text-secondary)]">邮件附件（可选，单个不超过 20 MB）</span><input type="file" onChange={(e) => { const file = e.target.files?.[0] ?? null; if (file && file.size > OFFER_ATTACHMENT_MAX_BYTES) { e.currentTarget.value = ""; setAttachmentFile(null); setError("附件超过 20 MB 限制，请选择更小的文件"); return; } setError(null); setAttachmentFile(file); }} className="text-sm" />{attachmentFile && <span className="text-[12px] text-[var(--color-text-tertiary)]">已选择：{attachmentFile.name} · {formatBytes(attachmentFile.size)}</span>}{createdOfferId && <span className="text-[12px] text-[var(--color-warning-text)]">Offer 草稿已创建，附件上传失败时可重新选择后重试。</span>}</label>}
          {error && <div role="alert" className="col-span-2 rounded-lg bg-[var(--color-danger-soft)] px-3 py-2 text-sm text-[var(--color-danger)]">{error}</div>}
          <div className="col-span-2 flex justify-end gap-2"><Button variant="secondary" onClick={closeOfferForm} disabled={offerActionPending}>取消</Button><Button onClick={() => { if (createdOfferId && attachmentFile) { uploadAttachment.mutate({ id: createdOfferId, file: attachmentFile, closeAfterSuccess: true }); } else if (createdOfferId) { prepareOffer.mutate({ id: createdOfferId, afterCreate: true }); } else { createOffer.mutate(); } }} disabled={(!createdOfferId && (!jobId || !startDate || !workLocation || !recipientEmail.trim() || (offerType === "intern" && !salary.trim()))) || offerActionPending}>{uploadAttachment.isPending ? "上传中…" : prepareOffer.isPending ? "生成预览中…" : createOffer.isPending ? "创建中…" : createdOfferId && attachmentFile ? "重新上传附件" : createdOfferId ? "重新生成预览" : "创建草稿"}</Button></div>
        </div>
      </Modal>
      <Modal
        open={!!emailPreview}
        onClose={() => setEmailPreviewId(null)}
        title="Offer 邮件"
        width={760}
        footer={emailPreview && (
          <>
            <Button variant="secondary" onClick={() => setEmailPreviewId(null)}>
              {["queued", "sending", "sent"].includes(emailPreview.delivery_status) ? "关闭" : "稍后发送"}
            </Button>
            {emailPreview.status === "draft" && emailPreview.delivery_status !== "sent" && (
              <Button
                onClick={() => { setError(null); sendOffer.mutate(emailPreview.id); }}
                disabled={sendOffer.isPending || ["queued", "sending"].includes(emailPreview.delivery_status)}
              >
                <Send className="h-4 w-4" />
                {sendOffer.isPending ? "提交中…" : emailPreview.delivery_status === "queued" ? "等待发送…" : emailPreview.delivery_status === "sending" ? "发送中…" : emailPreview.delivery_status === "failed" ? "重新发送" : "确认发送"}
              </Button>
            )}
          </>
        )}
      >
        {emailPreview && (
          <div className="flex flex-col gap-3 pb-4">
            <div className="flex flex-col gap-1">
              <span className="text-[12px] text-[var(--color-text-secondary)]">收件邮箱</span>
              <div className="rounded-md bg-[var(--color-bg-muted)] px-3 py-2 text-sm font-body">{emailPreview.recipient_email ?? "未填写邮箱"}</div>
            </div>
            <div className="flex flex-col gap-1">
              <span className="text-[12px] text-[var(--color-text-secondary)]">邮件主题</span>
              <div className="rounded-md bg-[var(--color-bg-muted)] px-3 py-2 text-sm font-body">{emailPreview.subject_snapshot ?? "—"}</div>
            </div>
            <div className="flex flex-col gap-1">
              <span className="text-[12px] text-[var(--color-text-secondary)]">邮件附件</span>
              <div className="break-words rounded-md bg-[var(--color-bg-muted)] px-3 py-2 text-sm font-body">{emailPreview.has_attachment && emailPreview.attachment_file_name ? `${emailPreview.attachment_file_name}${emailPreview.attachment_size ? ` · ${formatBytes(emailPreview.attachment_size)}` : ""}` : "无附件"}</div>
            </div>
            {emailPreview.html_snapshot ? (
              <div className="flex flex-col gap-1">
                <span className="text-[12px] text-[var(--color-text-secondary)]">模板预览</span>
                <iframe
                  sandbox=""
                  srcDoc={emailPreview.html_snapshot}
                  title="Offer 邮件模板预览"
                  className="h-[360px] w-full shrink-0 rounded-md border border-[var(--color-border-subtle)] bg-white"
                />
              </div>
            ) : (
              <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-md bg-[var(--color-bg-muted)] px-3 py-2 text-[12px] leading-6 font-body">{emailPreview.text_snapshot ?? "—"}</pre>
            )}
            {["queued", "sending", "sent", "failed"].includes(emailPreview.delivery_status) && (
              <div role="status" className={`rounded-lg px-3 py-2 text-sm ${emailPreview.delivery_status === "failed" ? "bg-[var(--color-danger-soft)] text-[var(--color-danger)]" : "bg-[var(--color-success-soft)] text-[var(--color-success)]"}`}>
                {emailPreview.delivery_status === "queued" ? "邮件已提交，等待发送任务处理。" : emailPreview.delivery_status === "sending" ? "邮件发送中，请稍候。" : emailPreview.delivery_status === "sent" ? (emailPreview.status === "sent" ? "邮件已发送，等待候选人确认。" : `邮件已发送，${OFFER_STATUS_LABEL[emailPreview.status] ?? emailPreview.status}。`) : emailPreview.delivery_status === "failed" ? `发送失败：${emailPreview.delivery_error ?? "未知错误"}` : ""}
              </div>
            )}
            {error && <div className="rounded-lg bg-[var(--color-danger-soft)] px-3 py-2 text-sm text-[var(--color-danger)]">{error}</div>}
          </div>
        )}
      </Modal>
    </Section>
  );
}
