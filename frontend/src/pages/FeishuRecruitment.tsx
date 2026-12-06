import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  keepPreviousData,
  skipToken,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { Navigate, NavLink, Outlet, useLocation, useMatch, useOutletContext, useSearchParams } from "react-router-dom";
import { CalendarDays, ClipboardList, FileText, ListTodo, RefreshCw, Settings, Sparkles } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Empty } from "@/components/ui/empty";
import { Modal } from "@/components/ui/modal";
import { Pagination } from "@/components/ui/pagination";
import { SearchInput } from "@/components/ui/search-input";
import { ApiError, fetchJSON } from "@/lib/api";
import { FeishuHRActions, type HRApplicationTarget } from "@/pages/FeishuHRActions";

const API = "/api/feishu-recruitment";
const LOGIN_RETURN_KEY = "feishu-recruitment-return";
const RESUMES_KEY = ["feishu-recruitment", "resumes"];
export const APPLICATIONS_KEY = ["feishu-recruitment", "applications"];
export const JOB_CATEGORIES = ["教研", "区域运营", "伴学师", "技术"];
const PAGE_SIZE = 25;
const RECEIVED_DATE = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
const SELECT_STYLE = "h-10 rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 text-sm";
const ERROR_STYLE = "rounded-lg bg-[var(--color-danger-soft)] px-4 py-3 text-sm text-red-800";
const WORKSPACE_NAV = [
  { to: "/", label: "简历收件箱", icon: FileText },
  { to: "/applications", label: "招聘进度", icon: ListTodo },
  { to: "/interviews", label: "面试安排", icon: CalendarDays },
  { to: "/demands", label: "招聘需求", icon: ClipboardList },
  { to: "/settings/feishu", label: "系统配置", icon: Settings },
];
const SETTINGS_NAV = [
  { to: "feishu", label: "飞书入口" },
  { to: "email", label: "我的招聘邮箱" },
  { to: "offer-templates", label: "Offer 模板" },
  { to: "llm", label: "LLM 配置" },
];

type Member = { role: string; name?: string; can_manage_llm: boolean };
type Mailbox = { id: string; email: string; can_pull: boolean };
type Application = { id: string; stage: string; phase: string };
export type StageNotice = { text: string; error?: boolean };
type Resume = {
  source_id: string;
  mailbox_id: string;
  mailbox_email: string;
  owners: { id: string; name: string }[];
  received_at: number | null;
  filename: string;
  candidate_name: string;
  position_title: string;
  position_category: string;
  original_position_title: string;
  parse_status: string;
  source_status: string;
  can_update_stage: boolean;
  can_manage_actions: boolean;
  attachments: { name: string; url: string }[];
  application?: Application;
};
type ResumePage = {
  items: Resume[];
  total: number;
  mailboxes: Mailbox[];
  stage_options: string[];
  can_update_stage: boolean;
};

function Brand() {
  return (
    <div className="flex shrink-0 items-center gap-2.5 font-heading font-semibold">
      <span aria-hidden="true" className="grid size-8 place-items-center rounded-lg bg-[var(--color-accent)] text-white">F</span>
      拾光HR
    </div>
  );
}

function navClass(active: boolean) {
  return `inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg px-3 py-2 text-sm ${
    active
      ? "bg-[var(--color-bg-subtle)] font-semibold text-[var(--color-text-primary)]"
      : "font-medium text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-muted)]"
  }`;
}

export function FeishuRecruitmentLogin() {
  const [params] = useSearchParams();

  return (
    <main className="grid min-h-full place-items-center p-4">
      <div className="flex w-full max-w-[440px] flex-col gap-6 rounded-2xl border border-[var(--color-border-subtle)] bg-white p-8 shadow-[0_4px_24px_rgba(15,17,21,0.06)] sm:p-10">
        <Brand />
        <div className="space-y-2">
          <h1 className="font-heading text-2xl font-semibold">登录招聘工作台</h1>
          <p className="text-sm text-[var(--color-text-secondary)]">请使用本人飞书账号扫码登录。</p>
        </div>
        {params.get("feishu_error") === "1" && (
          <p role="alert" className={ERROR_STYLE}>飞书登录未完成。请用已开通招聘权限的飞书账号重试。</p>
        )}
        {/* 走飞书官方授权页，由后端回跳首页并建立本站会话。 */}
        <Button type="button" fullWidth onClick={() => window.location.assign(`${API}/auth/start?${new URLSearchParams({ next: params.get("next") ?? sessionStorage.getItem(LOGIN_RETURN_KEY) ?? "/" })}`)}>
          飞书扫码登录
        </Button>
      </div>
    </main>
  );
}

export function FeishuRecruitmentLayout() {
  const location = useLocation();
  const inSettings = useMatch("/settings/*");
  const member = useQuery({
    queryKey: ["feishu-recruitment", "member"],
    queryFn: async ({ signal }) => {
      // 公共请求封装遇 401 会整页进入登录页，先在本标签页保留群卡片的候选人地址。
      sessionStorage.setItem(LOGIN_RETURN_KEY, location.pathname + location.search);
      const current = await fetchJSON<Member>(`${API}/auth/me`, { signal });
      sessionStorage.removeItem(LOGIN_RETURN_KEY);
      return current;
    },
    retry: false,
    // 身份仅留在当前内存，重新进入时仍后台核对最新授权。
    gcTime: 5 * 60 * 1000,
    staleTime: 0,
  });
  const logout = useMutation({
    mutationFn: () => fetchJSON<void>(`${API}/auth/logout`, { method: "POST" }),
    // 整页返回登录页，清掉工作台各页面留在当前会话里的缓存。
    onSuccess: () => window.location.replace("/login"),
  });

  if (member.error instanceof ApiError && member.error.status === 401) {
    return <Navigate to={`/login?${new URLSearchParams({ next: location.pathname + location.search })}`} replace />;
  }
  if (member.isError) {
    return (
      <main className="mx-auto max-w-lg p-6 sm:pt-16">
        <div className="space-y-3">
          <p role="alert" className={ERROR_STYLE}>无法确认飞书登录状态，请重试。</p>
          <Button type="button" variant="secondary" onClick={() => void member.refetch()} disabled={member.isFetching}>重试</Button>
        </div>
      </main>
    );
  }

  return (
    <>
      <header className="border-b border-[var(--color-border-subtle)] bg-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-x-6 gap-y-3 px-4 py-3 sm:px-8">
          <Brand />
          <div className="flex min-w-0 items-center gap-2 lg:order-3">
            <NavLink to="/assistant" end className={({ isActive }) => navClass(isActive)}>
              <Sparkles aria-hidden="true" className="size-4" />AI 助手
            </NavLink>
            {member.data?.name && <span className="hidden max-w-28 truncate text-sm text-[var(--color-text-secondary)] sm:inline">{member.data.name}</span>}
            <Button type="button" variant="secondary" className="shrink-0 px-3 py-2" onClick={() => logout.mutate()} disabled={logout.isPending}>
              {logout.isPending ? "退出中…" : "退出登录"}
            </Button>
          </div>
          <nav aria-label="招聘工作台" className="order-3 flex w-full flex-wrap gap-1 lg:order-2 lg:w-auto">
            {WORKSPACE_NAV.map(({ to, label, icon: Icon }) => (
              <NavLink
                key={to}
                to={to}
                end
                className={({ isActive }) => navClass(isActive || (to === "/settings/feishu" && inSettings !== null))}
              >
                <Icon aria-hidden="true" className="size-4" />
                {label}
              </NavLink>
            ))}
          </nav>
        </div>
      </header>
      {logout.isError && <p role="alert" className={`${ERROR_STYLE} mx-auto mt-4 max-w-7xl`}>未能退出登录，请重试。</p>}
      {/* 业务接口各自校验会话，身份读取与首屏数据并行，权限入口等待成员结果。 */}
      <Outlet context={member.data} />
    </>
  );
}

export function FeishuSettingsLayout() {
  const member = useOutletContext<Member | undefined>();
  return (
    <>
      <div className="border-b border-[var(--color-border-subtle)] bg-white">
        <nav aria-label="系统配置" className="mx-auto flex max-w-7xl flex-wrap gap-1 px-4 py-2 sm:px-8">
          {/* LLM 子入口沿用登录接口权限，直接访问仍由路由守卫复核。 */}
          {SETTINGS_NAV.filter(({ to }) => to !== "llm" || member?.can_manage_llm === true).map(({ to, label }) => (
            <NavLink key={to} to={to} end className={({ isActive }) => navClass(isActive)}>{label}</NavLink>
          ))}
        </nav>
      </div>
      <Outlet context={member} />
    </>
  );
}

export function FeishuModelSettingsGate() {
  const member = useOutletContext<Member | undefined>();
  if (!member) return <p role="status" className="p-6 text-sm text-[var(--color-text-secondary)]">正在验证配置权限…</p>;
  if (member.can_manage_llm === true) return <Outlet />;
  return (
    <main className="mx-auto max-w-7xl px-4 py-6 sm:px-8">
      <h1 className="font-heading text-2xl font-semibold">LLM 配置</h1>
      <p role="alert" className={`${ERROR_STYLE} mt-4`}>当前飞书账号无权查看全站 LLM 配置。</p>
    </main>
  );
}

export function FeishuRecruitment() {
  const [page, setPage] = useState(1);
  const [mailboxId, setMailboxId] = useState("");
  const [scope, setScope] = useState<"mine" | "all">("mine");
  const [category, setCategory] = useState("");
  const [search, setSearch] = useState("");
  const [q, setQ] = useState("");
  const [editing, setEditing] = useState<Resume | null>(null);
  const [managing, setManaging] = useState<HRApplicationTarget | null>(null);
  const [stageNotice, setStageNotice] = useState<StageNotice | null>(null);
  const freshRead = useRef(false);

  const resumes = useQuery({
    queryKey: [...RESUMES_KEY, { page, q, mailboxId, scope, category }],
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({ page: String(page), limit: String(PAGE_SIZE), scope });
      if (q) params.set("q", q);
      if (mailboxId) params.set("mailbox_id", mailboxId);
      if (category) params.set("category", category);
      // 只有本人点击刷新时绕过服务端快照，随后自动读取继续复用短时缓存。
      if (freshRead.current) params.set("fresh", "true");
      freshRead.current = false;
      return fetchJSON<ResumePage>(`${API}/resumes?${params}`, { signal });
    },
    placeholderData: keepPreviousData,
    retry: false,
    // 回页先展示内存中的列表，再后台读取飞书，手动刷新仍立即请求。
    gcTime: 5 * 60 * 1000,
    staleTime: 0,
  });
  // 后台请求被拒绝后隐藏旧快照，包括邮箱筛选信息。
  const data = resumes.isError ? undefined : resumes.data;
  const mailboxes = data?.mailboxes ?? [];
  const selectedMailbox = mailboxId
    ? mailboxes.find((box) => box.id === mailboxId)
    : mailboxes.length === 1 ? mailboxes[0] : undefined;
  const pullMailboxes = mailboxes.filter((box) => box.can_pull);
  const total = data?.total ?? 0;
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const searchTerm = search.trim();
  const searchTooLong = [...searchTerm].length > 100;

  useEffect(() => {
    if (data && !resumes.isPlaceholderData && page > pageCount) setPage(pageCount);
  }, [data, page, pageCount, resumes.isPlaceholderData]);

  function searchResumes(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (searchTooLong) return;
    setQ(searchTerm);
    setPage(1);
  }

  function openStageEditor(resume: Resume) {
    if (!resume.can_update_stage || !resume.application) return;
    setStageNotice(null);
    setEditing(resume);
  }

  return (
    <>
      <main className="mx-auto flex max-w-7xl flex-col gap-5 px-4 py-6 sm:px-8 sm:py-8">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-1">
            <h1 className="font-heading text-2xl font-semibold">简历收件箱</h1>
            <p className="text-sm text-[var(--color-text-secondary)]">{scope === "mine" ? "显示本人关联招聘邮箱的投递。" : "显示全部招聘邮箱的投递。"}</p>
          </div>
          <Button type="button" variant="secondary" onClick={() => { freshRead.current = true; void resumes.refetch(); }} disabled={resumes.isFetching}>
            <RefreshCw aria-hidden="true" className={`size-4 ${resumes.isFetching ? "animate-spin" : ""}`} />
            {resumes.isFetching ? "读取中…" : "刷新列表"}
          </Button>
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <select className={SELECT_STYLE} aria-label="简历查看范围" value={scope} onChange={(event) => {
            setScope(event.target.value as "mine" | "all");
            setMailboxId("");
            setPage(1);
          }}>
            <option value="mine">我的收件</option>
            <option value="all">全部收件</option>
          </select>
          <select className={SELECT_STYLE} aria-label="筛选招聘方向" value={category} onChange={(event) => {
            setCategory(event.target.value);
            setPage(1);
          }}>
            <option value="">全部招聘方向</option>
            {JOB_CATEGORIES.map((name) => <option key={name} value={name}>{name}</option>)}
          </select>
          <div className="w-full sm:w-auto">
            <form className="flex items-center gap-2" onSubmit={searchResumes}>
              <SearchInput
                className="h-10 min-w-0 flex-1 sm:w-72"
                value={search}
                placeholder="搜索姓名、标准岗位或原始职位"
                ariaLabel="搜索已收简历"
                onChange={(value) => {
                  setSearch(value);
                  if (!value) {
                    setQ("");
                    setPage(1);
                  }
                }}
              />
              <Button type="submit" variant="secondary" className="shrink-0" disabled={searchTooLong}>搜索</Button>
            </form>
            {searchTooLong && <p role="alert" className="mt-1 text-xs text-red-800">搜索词最多 100 个字符。</p>}
          </div>
          {mailboxes.length > 1 && (
            <select className={`${SELECT_STYLE} max-w-full`} aria-label="筛选收件邮箱" value={mailboxId} onChange={(event) => {
              setMailboxId(event.target.value);
              setPage(1);
            }}>
              <option value="">{scope === "mine" ? "全部关联邮箱" : "全部收件邮箱"}</option>
              {mailboxes.map((box) => <option key={box.id} value={box.id}>{box.email}</option>)}
            </select>
          )}
          {mailboxes.length === 1 && (
            <span className="break-all text-sm text-[var(--color-text-secondary)]">{mailboxes[0].email}</span>
          )}
          {pullMailboxes.length > 0 && !selectedMailbox && (
            <span className="text-xs text-[var(--color-text-secondary)]">选择邮箱后可手动拉取。</span>
          )}
          {selectedMailbox && !selectedMailbox.can_pull && (
            <span className="text-xs text-[var(--color-text-secondary)]">此邮箱未启用手动拉取。</span>
          )}
          {pullMailboxes.map((box) => (
            <MailboxPull key={box.id} mailbox={box} selected={selectedMailbox?.id === box.id} />
          ))}
        </div>

        {stageNotice && <FeishuStageFeedback notice={stageNotice} />}
        <section aria-label="收件投递列表" aria-busy={resumes.isFetching} className="rounded-2xl border border-[var(--color-border-subtle)] bg-white">
          {resumes.isError ? (
            <div className="space-y-3 p-5">
              <p role="alert" className={ERROR_STYLE}>简历加载失败，请刷新列表重试。</p>
              {(q || mailboxId || category) && (
                <Button type="button" variant="secondary" onClick={() => {
                  setSearch("");
                  setQ("");
                  setMailboxId("");
                  setCategory("");
                  setPage(1);
                }}>清除筛选</Button>
              )}
            </div>
          ) : !data || resumes.isPlaceholderData || page > pageCount ? (
            <p role="status" className="p-12 text-center text-sm text-[var(--color-text-secondary)]">正在加载简历…</p>
          ) : mailboxes.length === 0 && scope === "mine" ? (
            <Empty icon={FileText} title="当前飞书账号未关联招聘邮箱" description="可切换范围，查看其他招聘邮箱的投递。"
              action={<Button type="button" onClick={() => { setScope("all"); setMailboxId(""); setPage(1); }}>查看全部收件</Button>} />
          ) : data.items.length === 0 ? (
            <Empty icon={FileText} title={q || category ? "没有匹配的投递" : "暂无投递记录"} description={
              q || category ? "试试其他关键词或招聘方向。" : "所选邮箱范围内暂无投递。"
            } />
          ) : (
            <>
              <div className="overflow-x-auto rounded-t-2xl">
                <table className="w-full min-w-[780px] table-fixed text-left text-sm">
                  <thead className="bg-[var(--color-bg-muted)] text-left text-[var(--color-text-secondary)]">
                    <tr>
                      <th scope="col" className="w-[25%] px-4 py-3 font-medium">候选人 / 标准岗位</th>
                      <th scope="col" className="w-[23%] px-4 py-3 font-medium">收件邮箱 / 负责人</th>
                      <th scope="col" className="w-[20%] px-4 py-3 font-medium">投递处理 / 应聘阶段</th>
                      <th scope="col" className="w-[32%] px-4 py-3 font-medium">简历附件</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--color-border-row)]">
                    {data.items.map((resume) => (
                      <ResumeRow key={resume.source_id} resume={resume} onEdit={openStageEditor}
                        onManage={(item) => {
                          if (!item.application) return;
                          setStageNotice(null);
                          setManaging({ applicationId: item.application.id, candidateName: item.candidate_name,
                            expectedStage: item.application.stage });
                        }}
                        editable={resume.can_update_stage && data.stage_options.length > 0}
                        manageable={resume.can_manage_actions}
                        busy={resumes.isFetching} />
                    ))}
                  </tbody>
                </table>
              </div>
              <Pagination className="flex-wrap border-t border-[var(--color-border-subtle)]" page={page} pageCount={pageCount} total={total} pageSize={PAGE_SIZE} onChange={setPage} />
            </>
          )}
        </section>
      </main>

      {editing?.application && data && (
        <FeishuStageEditor sourceId={editing.source_id} candidateName={editing.candidate_name}
          applicationId={editing.application.id} currentStage={editing.application.stage} options={data.stage_options}
          onClose={() => setEditing(null)} onResult={setStageNotice} />
      )}
      {managing && <FeishuHRActions key={managing.applicationId} target={managing}
        onClose={() => setManaging(null)} onResult={setStageNotice} />}
    </>
  );
}

export function FeishuStageFeedback({ notice }: { notice: StageNotice }) {
  return (
    <p role={notice.error ? "alert" : "status"} className={notice.error ? ERROR_STYLE : "rounded-lg bg-[var(--color-success-soft)] px-4 py-3 text-sm text-emerald-900"}>
      {notice.text}
    </p>
  );
}

export function FeishuStageEditor({ sourceId, applicationId, candidateName, currentStage, options, onClose, onResult }: {
  sourceId: string;
  applicationId: string;
  candidateName: string;
  currentStage: string;
  options: string[];
  onClose: () => void;
  onResult: (notice: StageNotice) => void;
}) {
  const client = useQueryClient();
  const [stage, setStage] = useState(currentStage);
  const update = useMutation({
    // 同时核对应聘 ID 和阶段，避免弹窗期间投递被重新关联后改错应聘。
    mutationFn: () => fetchJSON<Application>(`${API}/resumes/${encodeURIComponent(sourceId)}/stage`, {
      method: "PATCH",
      body: JSON.stringify({ stage, expected_stage: currentStage, expected_application_id: applicationId }),
    }),
    onSuccess: (application) => finish({ text: `应聘阶段已更新为「${application.stage}」。` }),
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) {
        return finish({ text: error.message, error: true });
      }
    },
  });

  async function finish(notice: StageNotice) {
    onResult(notice);
    onClose();
    await Promise.all([
      client.invalidateQueries({ queryKey: RESUMES_KEY }),
      client.invalidateQueries({ queryKey: APPLICATIONS_KEY }),
      client.invalidateQueries({ queryKey: ["feishu-recruitment", "interviews"] }),
      client.invalidateQueries({ queryKey: ["feishu-recruitment", "hr-context", applicationId] }),
    ]);
  }

  return (
    <Modal open onClose={() => { if (!update.isPending) onClose(); }} title="修改应聘阶段"
      description={`${candidateName || "姓名待核对"} · 当前阶段：${currentStage || "未设置"}`}
      footer={(
        <>
          <Button type="button" variant="secondary" disabled={update.isPending} onClick={onClose}>取消</Button>
          <Button type="button" disabled={update.isPending || !options.includes(stage) || stage === currentStage} onClick={() => update.mutate()}>
            {update.isPending ? "保存中…" : "保存到飞书"}
          </Button>
        </>
      )}
    >
      <label className="flex flex-col gap-2 text-sm">
        新阶段
        <select autoFocus className={SELECT_STYLE} value={stage} onChange={(event) => setStage(event.target.value)} disabled={update.isPending}>
          {!options.includes(currentStage) && (
            <option value={currentStage} disabled>{currentStage || "请选择阶段"}</option>
          )}
          {options.map((option) => <option key={option} value={option}>{option}</option>)}
        </select>
      </label>
      {update.isError && (
        <p role="alert" className={`${ERROR_STYLE} mt-3`}>
          {update.error instanceof ApiError && update.error.status < 500
            ? update.error.message
            : "未能确认保存结果，请刷新列表核对阶段。"}
        </p>
      )}
    </Modal>
  );
}

function ResumeRow({ resume, onEdit, onManage, editable, manageable, busy }: {
  resume: Resume;
  onEdit: (resume: Resume) => void;
  onManage: (resume: Resume) => void;
  editable: boolean;
  manageable: boolean;
  busy: boolean;
}) {
  return (
    <tr className="align-top">
      <th scope="row" className="break-words px-4 py-4 text-left font-normal">
        <div className="font-medium">{resume.candidate_name || "姓名待核对"}</div>
        {resume.position_category && <div className="mt-1 text-xs text-[var(--color-text-secondary)]">{resume.position_category}</div>}
        <div className="mt-1 text-sm">{resume.position_title || "待确认归岗"}</div>
        {resume.original_position_title && resume.original_position_title !== resume.position_title && (
          <div className="mt-1 text-xs text-[var(--color-text-secondary)]">原始职位 {resume.original_position_title}</div>
        )}
      </th>
      <td className="break-all px-4 py-4">
        <div>{resume.mailbox_email}</div>
        <div className="mt-1 text-xs text-[var(--color-text-secondary)]">{resume.owners.map((person) => person.name || "姓名未同步").join("、") || "未关联负责人"}</div>
        {resume.received_at !== null && (
          <div className="mt-1 text-xs text-[var(--color-text-secondary)]">{RECEIVED_DATE.format(resume.received_at)}</div>
        )}
      </td>
      <td className="break-words px-4 py-4">
        {/* 投递可以先入箱，再解析或归岗，分开显示投递状态和应聘阶段。 */}
        <div className="mb-1.5 text-xs text-[var(--color-text-secondary)]">{resume.source_status || "未记录投递状态"}</div>
        {resume.application ? (
          <>
            <div className="font-medium">{resume.application.stage || "阶段未设置"}</div>
            {resume.application.phase && resume.application.phase !== resume.application.stage && (
              <div className="mt-1 text-xs text-[var(--color-text-secondary)]">{resume.application.phase}</div>
            )}
            {(editable || manageable) && (
              <div className="mt-2 flex flex-wrap gap-2">
                {manageable && <Button type="button" variant="secondary" className="px-2.5 py-1 text-xs" onClick={() => onManage(resume)} disabled={busy}>
                  跟进候选人
                </Button>}
                {editable && !manageable && <Button type="button" variant="secondary" className="px-2.5 py-1 text-xs" onClick={() => onEdit(resume)} disabled={busy}>
                  修改阶段
                </Button>}
              </div>
            )}
          </>
        ) : <span className="text-[var(--color-text-secondary)]">未关联应聘记录</span>}
      </td>
      <td className="break-words px-4 py-4">
        {resume.attachments.length > 0 ? (
          <ul className="space-y-1.5">
            {resume.attachments.map((file, index) => (
              <li key={index}>
                {/* 点击时由服务端交换当前附件的飞书临时直链。 */}
                <a className="inline-flex max-w-full items-baseline gap-2 underline-offset-2 hover:underline"
                  href={file.url} target="_blank" rel="noopener noreferrer">
                  <span className="shrink-0 text-xs text-[var(--color-text-secondary)]">打开附件</span>
                  <span className="min-w-0 wrap-anywhere">{file.name}</span>
                </a>
              </li>
            ))}
          </ul>
        ) : (
          <div>
            {resume.filename && <div className="wrap-anywhere">{resume.filename}</div>}
            <div className="text-xs text-[var(--color-text-secondary)]">暂无简历附件</div>
          </div>
        )}
        <div className="mt-2 text-xs text-[var(--color-text-secondary)]">{resume.parse_status || "未记录解析状态"}</div>
      </td>
    </tr>
  );
}

type PullState = "queued" | "running" | "success" | "failed";
type PullJob = { job_id: string; state: PullState; error?: string };
type QueuedPull = { job_id: string; state: PullState; reused: boolean };

export function MailboxPull({ mailbox, selected }: { mailbox: Mailbox; selected: boolean }) {
  const client = useQueryClient();
  const pull = useMutation({
    mutationFn: () => fetchJSON<QueuedPull>(`${API}/mailboxes/${encodeURIComponent(mailbox.id)}/pull`, { method: "POST" }),
  });
  const jobId = pull.data?.job_id;
  const job = useQuery({
    queryKey: ["feishu-recruitment", "mailbox-job", jobId],
    queryFn: jobId
      ? ({ signal }) => fetchJSON<PullJob>(`${API}/mailbox-jobs/${encodeURIComponent(jobId)}`, { signal })
      : skipToken,
    retry: false,
    gcTime: 0,
    refetchInterval: ({ state }) => {
      if (!state.error && (state.data?.state === "queued" || state.data?.state === "running")) return 2500;
      return false;
    },
  });
  const state = job.data?.state;
  const unavailable = job.error instanceof ApiError && [403, 404].includes(job.error.status);
  const processing = Boolean(jobId) && !unavailable && state !== "success" && state !== "failed";

  useEffect(() => {
    // 采集结束可能新增投递和应聘，入队时不刷新业务结果。
    if (state === "success") {
      void client.invalidateQueries({ queryKey: RESUMES_KEY });
      void client.invalidateQueries({ queryKey: APPLICATIONS_KEY });
      void client.invalidateQueries({ queryKey: ["feishu-recruitment", "interviews"] });
      void client.invalidateQueries({ queryKey: ["feishu-recruitment", "hr-context"] });
    }
  }, [state, jobId, client]);

  let result = "";
  if (pull.isError) result = "未能确认拉取请求，请重试。";
  else if (job.isError) result = unavailable ? "当前无法查看该拉取任务。" : "暂时无法查询拉取状态。";
  else if (state === "failed") result = job.data?.error || "拉取未完成，请稍后重试。";
  else if (state === "success") result = "拉取完成。";
  else if (state === "running") result = "正在拉取邮件并处理附件…";
  else if (processing) result = pull.data?.reused ? "已有拉取任务，正在等待处理…" : "拉取请求已受理，正在等待处理…";

  return (
    <>
      {selected && (
        <Button type="button" variant="secondary" disabled={pull.isPending || processing} onClick={() => pull.mutate()}>
          {pull.isPending ? "提交中…" : "拉取邮件"}
        </Button>
      )}
      {result && (
        <div role="status" className="flex w-full flex-wrap items-center gap-x-2 rounded-lg bg-[var(--color-bg-subtle)] px-3 py-2 text-sm text-[var(--color-text-secondary)]">
          <span className="wrap-anywhere">{mailbox.email} · {result}</span>
          {job.isError && !unavailable && (
            <button type="button" className="shrink-0 font-medium underline" onClick={() => void job.refetch()} disabled={job.isFetching}>重试查询</button>
          )}
        </div>
      )}
    </>
  );
}
