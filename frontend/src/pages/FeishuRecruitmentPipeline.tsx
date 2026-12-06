import { useEffect, useRef, useState, type ReactNode } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { CalendarDays, ExternalLink, ListTodo, RefreshCw, type LucideIcon } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Empty } from "@/components/ui/empty";
import { Pagination } from "@/components/ui/pagination";
import { SearchInput } from "@/components/ui/search-input";
import { ApiError, fetchJSON } from "@/lib/api";
import { FeishuHRActions, type HRApplicationTarget } from "@/pages/FeishuHRActions";
import { APPLICATIONS_KEY, JOB_CATEGORIES, FeishuStageEditor, FeishuStageFeedback, type StageNotice } from "@/pages/FeishuRecruitment";

const API = "/api/feishu-recruitment";
const INTERVIEWS_KEY = ["feishu-recruitment", "interviews"];
const PAGE_SIZE = 25;
const DATE_TIME = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
const SECONDARY = "text-[var(--color-text-secondary)]";
const TABLE_HEADER = "bg-[var(--color-bg-muted)] text-[var(--color-text-secondary)] [&>th]:px-4 [&>th]:py-3 [&>th]:font-medium";
const TABLE_ROW = "align-top [&>th]:px-4 [&>th]:py-3 [&>td]:px-4 [&>td]:py-3";

type Scope = "mine" | "all";
type Person = { id: string; name: string };
type ListPage<Item> = { items: Item[]; total: number };
type ApplicationItem = {
  id: string;
  candidate_name: string;
  position_title: string;
  position_category: string;
  owners: Person[];
  stage: string;
  phase: string;
  last_followup: string;
  next_followup_at: number | null;
  feishu_url: string;
  source_id?: string;
  can_update_stage: boolean;
  can_manage_actions: boolean;
};
type InterviewItem = {
  id: string;
  application_id: string | null;
  application_stage: string;
  can_manage_actions: boolean;
  candidate_name: string;
  position_title: string;
  position_category: string;
  start_at: number | null;
  end_at: number | null;
  interviewers: Person[];
  method: string;
  location: string;
  status: string;
  result: string;
  confirmation: string;
  feedback: string;
  feishu_url: string;
};
type ApplicationsPage = ListPage<ApplicationItem> & { stage_options: string[] };
type InterviewsPage = ListPage<InterviewItem>;
const LIST_KEYS = { applications: APPLICATIONS_KEY, interviews: INTERVIEWS_KEY };

function PipelineList<Data extends ListPage<unknown>>({ resource, title, mineLabel, allLabel, emptyTitle, icon, notice, enabled = true, children }: {
  resource: keyof typeof LIST_KEYS;
  title: string;
  mineLabel: string;
  allLabel: string;
  emptyTitle: string;
  icon: LucideIcon;
  notice?: StageNotice | null;
  enabled?: boolean;
  children: (data: Data, refreshing: boolean) => ReactNode;
}) {
  const [scope, setScope] = useState<Scope>("mine");
  const [category, setCategory] = useState("");
  const [search, setSearch] = useState("");
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const freshRead = useRef(false);
  const list = useQuery({
    queryKey: [...LIST_KEYS[resource], { scope, q, page, category }],
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({ scope, page: String(page), limit: String(PAGE_SIZE) });
      if (q) params.set("q", q);
      if (category) params.set("category", category);
      // 手动刷新只为本次请求追加强制读取标记。
      if (freshRead.current) params.set("fresh", "true");
      freshRead.current = false;
      return fetchJSON<Data>(`${API}/${resource}?${params}`, { signal });
    },
    placeholderData: keepPreviousData,
    enabled,
    retry: false,
    // 保留短时内存列表，返回页面即时展示并重新核对最新进度。
    gcTime: 5 * 60 * 1000,
    staleTime: 0,
  });
  const data = list.isError ? undefined : list.data;
  const total = data?.total ?? 0;
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const term = search.trim();
  const searchTooLong = [...term].length > 100;

  useEffect(() => {
    // 飞书记录被移除或改归属后，重新定位到实际存在的尾页。
    if (data && !list.isPlaceholderData && page > pageCount) setPage(pageCount);
  }, [data, list.isPlaceholderData, page, pageCount]);

  return (
    <main className="mx-auto flex max-w-7xl flex-col gap-5 px-4 py-6 sm:px-8 sm:py-8">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="font-heading text-2xl font-semibold">{title}</h1>
        <Button type="button" variant="secondary" disabled={!enabled || list.isFetching} onClick={() => { freshRead.current = true; void list.refetch(); }}>
          <RefreshCw aria-hidden="true" className={`size-4 ${list.isFetching ? "animate-spin" : ""}`} />
          {list.isFetching ? "读取中…" : "刷新列表"}
        </Button>
      </div>

      <div className="flex flex-wrap items-start gap-3">
        <select aria-label={`${title}查看范围`} value={scope}
          className="h-10 rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 text-sm"
          onChange={(event) => { setScope(event.target.value as Scope); setPage(1); }}>
          <option value="mine">{mineLabel}</option>
          <option value="all">{allLabel}</option>
        </select>
        <select aria-label="筛选招聘方向" value={category}
          className="h-10 rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 text-sm"
          onChange={(event) => { setCategory(event.target.value); setPage(1); }}>
          <option value="">全部招聘方向</option>
          {JOB_CATEGORIES.map((name) => <option key={name} value={name}>{name}</option>)}
        </select>
        <div className="w-full sm:w-auto">
          <form className="flex items-center gap-2" onSubmit={(event) => {
            event.preventDefault();
            if (!searchTooLong) { setQ(term); setPage(1); }
          }}>
            <SearchInput className="h-10 min-w-0 flex-1 sm:w-72" value={search} placeholder="搜索候选人或岗位"
              ariaLabel={`搜索${title}`} onChange={(value) => {
                setSearch(value);
                if (!value) { setQ(""); setPage(1); }
              }} />
            <Button type="submit" variant="secondary" disabled={searchTooLong}>搜索</Button>
          </form>
          {searchTooLong && <p role="alert" className="mt-1 text-xs text-red-800">搜索词最多 100 个字符。</p>}
        </div>
      </div>

      {notice && <FeishuStageFeedback notice={notice} />}
      <section aria-label={`${title}列表`} aria-busy={list.isFetching} className="overflow-hidden rounded-2xl border border-[var(--color-border-subtle)] bg-white">
        {list.isError ? (
          <p role="alert" className="m-4 rounded-lg bg-[var(--color-danger-soft)] px-4 py-3 text-sm text-red-800">
            {list.error instanceof ApiError && list.error.status === 403 ? `当前账号无法查看${title}。` : `${title}加载失败，请刷新列表重试。`}
          </p>
        ) : !data || list.isPlaceholderData || page > pageCount ? (
          <p role="status" className={`p-12 text-center text-sm ${SECONDARY}`}>正在加载{title}…</p>
        ) : data.items.length === 0 ? (
          <Empty icon={icon} title={q || category ? "没有匹配的记录" : emptyTitle}
            description={q || category ? "试试其他候选人姓名、岗位名称或招聘方向。" : undefined} />
        ) : (
          <>
            <div className="overflow-x-auto">{children(data, list.isFetching)}</div>
            <Pagination page={page} pageCount={pageCount} total={total} pageSize={PAGE_SIZE} onChange={setPage}
              className="flex-wrap border-t border-[var(--color-border-subtle)]" />
          </>
        )}
      </section>
    </main>
  );
}

function FeishuRecordLink({ url }: { url: string }) {
  return (
    <a className={`inline-flex shrink-0 items-center gap-1 whitespace-nowrap underline underline-offset-2 ${SECONDARY}`} href={url} target="_blank" rel="noopener noreferrer">
      打开飞书<ExternalLink aria-hidden="true" className="size-3.5" />
    </a>
  );
}

export function FeishuApplications() {
  const [editing, setEditing] = useState<{ sourceId: string; row: ApplicationItem; options: string[] } | null>(null);
  const [params, setParams] = useSearchParams();
  const [selected, setSelected] = useState<HRApplicationTarget | null>(null);
  const [notice, setNotice] = useState<StageNotice | null>(null);
  const applicationId = params.get("application_id");
  // 群卡片按应聘 ID 直接进入，面板自行读取并核权，不依赖当前列表的范围和分页。
  const managing = applicationId
    ? selected?.applicationId === applicationId ? selected : { applicationId, candidateName: "" }
    : null;

  function closeManaging() {
    setParams((current) => {
      current.delete("application_id");
      return current;
    }, { replace: true });
    setSelected(null);
  }

  return (
    <>
      <PipelineList<ApplicationsPage> resource="applications" title="招聘进度"
        // 卡片直达先查询当前候选人，关闭跟进面板后再读取完整列表，避免同时争用飞书请求。
        enabled={!applicationId} mineLabel="我的应聘" allLabel="全部应聘" emptyTitle="暂无应聘记录" icon={ListTodo} notice={notice}>
        {(data, refreshing) => (
          <table className="w-full min-w-[830px] table-fixed text-left text-sm">
            <thead><tr className={TABLE_HEADER}>
              <th scope="col" className="w-[22%]">候选人 / 岗位</th>
              <th scope="col" className="w-[16%]">招聘负责人</th>
              <th scope="col" className="w-[16%]">应聘阶段</th>
              <th scope="col" className="w-[29%]">跟进</th>
              <th scope="col">操作</th>
            </tr></thead>
            <tbody className="divide-y divide-[var(--color-border-row)]">
              {data.items.map((row) => (
                <tr key={row.id} className={TABLE_ROW}>
                  <th scope="row" className="wrap-anywhere text-left font-normal">
                    <div className="font-medium">{row.candidate_name || "姓名待核对"}</div>
                    {row.position_category && <div className={`mt-1 text-xs ${SECONDARY}`}>{row.position_category}</div>}
                    <div className={`mt-1 text-xs ${SECONDARY}`}>{row.position_title || "待确认归岗"}</div>
                  </th>
                  <td className="wrap-anywhere">{row.owners.map((person) => person.name || "姓名未同步").join("、") || "—"}</td>
                  <td className="wrap-anywhere">
                    <div className="font-medium">{row.stage || "未设置"}</div>
                    {row.phase && row.phase !== row.stage && <div className={`mt-1 text-xs ${SECONDARY}`}>{row.phase}</div>}
                  </td>
                  <td className="wrap-anywhere">
                    <div className="whitespace-pre-wrap">{row.last_followup || "—"}</div>
                    {row.next_followup_at !== null && <div className={`mt-1 text-xs ${SECONDARY}`}>下次跟进 {DATE_TIME.format(row.next_followup_at)}</div>}
                  </td>
                  <td>
                    <div className="flex flex-wrap items-center gap-2">
                      {row.can_manage_actions && (
                        <Button type="button" variant="secondary" className="shrink-0 px-2.5 py-1 text-xs" disabled={refreshing}
                          onClick={() => {
                            setNotice(null);
                            setSelected({ applicationId: row.id, candidateName: row.candidate_name, expectedStage: row.stage });
                            setParams((current) => {
                              current.set("application_id", row.id);
                              return current;
                            });
                          }}>跟进候选人</Button>
                      )}
                      {/* 应聘可见范围大于可编辑范围，仍使用本人可操作的投递记录提交阶段。 */}
                      {row.can_update_stage && !row.can_manage_actions && row.source_id && data.stage_options.length > 0 && (
                        <Button type="button" variant="secondary" className="shrink-0 px-2.5 py-1 text-xs" disabled={refreshing}
                          onClick={() => {
                            if (!row.source_id) return;
                            setNotice(null);
                            setEditing({ sourceId: row.source_id, row, options: data.stage_options });
                          }}>修改阶段</Button>
                      )}
                      <FeishuRecordLink url={row.feishu_url} />
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </PipelineList>
      {editing && <FeishuStageEditor sourceId={editing.sourceId} candidateName={editing.row.candidate_name}
        applicationId={editing.row.id} currentStage={editing.row.stage} options={editing.options} onClose={() => setEditing(null)} onResult={setNotice} />}
      {managing && <FeishuHRActions key={managing.applicationId} target={managing}
        onClose={closeManaging} onResult={setNotice} />}
    </>
  );
}

export function FeishuInterviews() {
  const [managing, setManaging] = useState<HRApplicationTarget | null>(null);
  const [notice, setNotice] = useState<StageNotice | null>(null);
  return (
    <>
    <PipelineList<InterviewsPage> resource="interviews" title="面试安排"
      mineLabel="我的面试" allLabel="全部面试" emptyTitle="暂无面试安排" icon={CalendarDays} notice={notice}>
      {(data) => (
        <table className="w-full min-w-[950px] table-fixed text-left text-sm">
          <thead><tr className={TABLE_HEADER}>
            <th scope="col" className="w-[15%]">候选人 / 岗位</th>
            <th scope="col" className="w-[16%]">面试时间</th>
            <th scope="col" className="w-[12%]">面试官</th>
            <th scope="col" className="w-[16%]">方式 / 地点</th>
            <th scope="col" className="w-[12%]">状态 / 结果</th>
            <th scope="col" className="w-[19%]">评价</th>
            <th scope="col">操作</th>
          </tr></thead>
          <tbody className="divide-y divide-[var(--color-border-row)]">
            {data.items.map((row) => (
              <tr key={row.id} className={TABLE_ROW}>
                <th scope="row" className="wrap-anywhere text-left font-normal">
                  <div className="font-medium">{row.candidate_name || "姓名待核对"}</div>
                  {row.position_category && <div className={`mt-1 text-xs ${SECONDARY}`}>{row.position_category}</div>}
                  <div className={`mt-1 text-xs ${SECONDARY}`}>{row.position_title || "待确认归岗"}</div>
                </th>
                <td>
                  <div>{row.start_at === null ? "未设置开始时间" : DATE_TIME.format(row.start_at)}</div>
                  {row.end_at !== null && <div className={`mt-1 text-xs ${SECONDARY}`}>结束 {DATE_TIME.format(row.end_at)}</div>}
                </td>
                <td className="wrap-anywhere">{row.interviewers.map((person) => person.name || "姓名未同步").join("、") || "—"}</td>
                <td className="wrap-anywhere">
                  <div>{row.method || "—"}</div>
                  {row.location && <div className={`mt-1 whitespace-pre-wrap text-xs ${SECONDARY}`}>{row.location}</div>}
                </td>
                <td className="wrap-anywhere">
                  <div>{row.status || "—"}</div>
                  <div className={`mt-1 text-xs ${SECONDARY}`}>{row.confirmation || "未确认"}</div>
                  {row.result && <div className={`mt-1 text-xs ${SECONDARY}`}>{row.result}</div>}
                </td>
                <td className="whitespace-pre-wrap wrap-anywhere">{row.feedback || "—"}</td>
                <td>
                  <div className="flex flex-wrap items-center gap-2">
                    {row.can_manage_actions && row.application_id && <Button type="button" variant="secondary" className="shrink-0 px-2.5 py-1 text-xs"
                      onClick={() => {
                        if (!row.application_id) return;
                        setNotice(null);
                        setManaging({ applicationId: row.application_id, candidateName: row.candidate_name,
                          expectedStage: row.application_stage, interviewId: row.id });
                      }}>跟进候选人</Button>}
                    <FeishuRecordLink url={row.feishu_url} />
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </PipelineList>
    {managing && <FeishuHRActions key={`${managing.applicationId}:${managing.interviewId}`} target={managing}
      onClose={() => setManaging(null)} onResult={setNotice} />}
    </>
  );
}
