import { useEffect, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ClipboardList, Pencil, Plus, RefreshCw, Save, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { Empty } from "@/components/ui/empty";
import { SearchInput } from "@/components/ui/search-input";
import { Pagination } from "@/components/ui/pagination";
import { JobSelect } from "@/components/JobSelect";
import { useConfirm } from "@/components/ui/confirm";
import { fetchJSON } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { PERM } from "@/lib/roles";
import { PAGE_SIZE, usePagedQuery } from "@/lib/usePagedQuery";

type Demand = {
  id: string;
  title: string;
  org_unit_id: string | null;
  org_unit_name: string | null;
  required_headcount: number | null;
  offer_count: number;
  monthly_target: number | null;
  month: string;
  salary_range: string;
  demand_note: string;
};

type DemandOrg = { id: string; name: string };
type FormMode = { kind: "create" } | { kind: "edit"; demand: Demand };

export function Demands() {
  const { hasPermission } = useAuth();
  const confirm = useConfirm();
  const [month, setMonth] = useState(new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(new Date()).slice(0, 7));
  const canWrite = hasPermission(PERM.WRITE_JOBS);
  const queryClient = useQueryClient();
  const [formMode, setFormMode] = useState<FormMode | null>(null);
  const { data, isLoading, isError, error, page, pageCount, total, goto, q, setQ } =
    usePagedQuery<Demand>({
      key: ["demands"],
      url: "/api/demands/",
      params: { month },
      // Offer 发送由后台异步完成，停留在台账时也刷新成功人数。
      refetchInterval: () => 15000,
    });
  const [inputQ, setInputQ] = useState(q);
  useEffect(() => setInputQ(q), [q]);
  const items = data?.items ?? [];
  const remove = useMutation({
    mutationFn: (id: string) => fetchJSON(`/api/demands/${id}`, { method: "DELETE" }),
    onSuccess: () => { queryClient.invalidateQueries({ queryKey: ["demands"] }); queryClient.invalidateQueries({ queryKey: ["recruitment"] }); },
  });

  return (
    <main className="p-4 sm:p-8 flex flex-col gap-6 w-full max-w-[1440px] mx-auto min-w-0 font-body">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <h2 className="font-heading font-semibold text-2xl text-[var(--color-text-primary)]">
          需求管理
        </h2>
        {canWrite && (
          <Button onClick={() => setFormMode({ kind: "create" })}>
            <Plus className="w-4 h-4" />
            新增需求
          </Button>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <SearchInput
          value={inputQ}
          onChange={(value) => { setInputQ(value); setQ(value); }}
          placeholder="搜索部门、岗位名称或岗位 ID"
          className="w-full sm:w-[360px] max-w-full"
        />
        <label className="text-sm flex items-center gap-2">目标月份<input aria-label="目标月份" type="month" min="2000-01" max="9998-12" value={month} onChange={(event) => { if (event.target.value) setMonth(event.target.value); }} className="h-9 border rounded-lg px-2" /></label>
        <span className="text-sm text-[var(--color-text-secondary)]">共 {total} 项人工需求</span>
        <button
          type="button"
          aria-label="刷新需求"
          title="刷新需求"
          onClick={() => queryClient.invalidateQueries({ queryKey: ["demands"] })}
          className="w-9 h-9 inline-flex items-center justify-center rounded-lg hover:bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]"
        >
          <RefreshCw className="w-4 h-4" />
        </button>
      </div>
      <p className="text-sm text-[var(--color-text-secondary)]">需求由 HR 人工添加；移除需求保留岗位及全部招聘历史。本月目标按月份独立保存。</p>
      {remove.isError && <p role="alert" className="text-red-600 text-sm">{remove.error instanceof Error ? remove.error.message : "移除失败"}</p>}
      {isLoading ? (
        <div className="py-16 text-center text-sm text-[var(--color-text-tertiary)]">加载中...</div>
      ) : isError ? (
        <div role="alert" className="py-10 flex flex-col items-center gap-4 text-sm text-[var(--color-text-secondary)]">
          <p>{error instanceof Error ? error.message : "需求加载失败"}</p>
          <Button variant="secondary" onClick={() => queryClient.invalidateQueries({ queryKey: ["demands"] })}>
            <RefreshCw className="w-4 h-4" />重试
          </Button>
        </div>
      ) : items.length === 0 ? (
        <Empty icon={ClipboardList} title={q ? "没有匹配的需求" : "暂无招聘需求"} />
      ) : (
        <div className="min-w-0">
          <div className="overflow-x-auto border-y border-[var(--color-border-subtle)]">
            <table className="w-full min-w-[1000px] text-sm text-left table-fixed">
              <thead className="bg-[var(--color-bg-muted)] text-[var(--color-text-secondary)]">
                <tr className="[&>th]:px-4 [&>th]:py-3 [&>th]:font-medium">
                  <th scope="col" className="w-[10%]">部门</th>
                  <th scope="col" className="w-[15%]">岗位名称</th>
                  <th scope="col" className="w-[8%] text-right">需求人数</th>
                  <th scope="col" className="w-[8%] text-right">当月目标</th>
                  <th scope="col" className="w-[9%] text-right" title="已成功发送 Offer 的候选人数，同一岗位按候选人去重">Offer 人数</th>
                  <th scope="col" className="w-[10%]">薪资</th>
                  <th scope="col" className="w-[14%]">岗位 ID</th>
                  <th scope="col" className="w-[16%]">备注</th>
                  <th scope="col" className="w-[10%]"><span className="sr-only">操作</span></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--color-border-row)]">
                {items.map((demand) => (
                  <tr key={demand.id} className="hover:bg-[var(--color-bg-muted)] [&>td]:px-4 [&>td]:py-4 [&>td]:align-top [&>td]:break-words">
                    <td className="text-[var(--color-text-secondary)]">{demand.org_unit_name ?? "未分配部门"}</td>
                    <td><Link to={`/jobs/${demand.id}`} className="font-medium hover:underline">{demand.title}</Link></td>
                    <td className="text-right font-mono tabular-nums">{demand.required_headcount ?? "未填写"}</td>
                    <td className="text-right font-mono tabular-nums">{demand.monthly_target ?? "未设置"}</td>
                    <td className="text-right font-mono tabular-nums">{demand.offer_count}</td>
                    <td>{demand.salary_range || "未填写"}</td>
                    <td className="font-mono text-xs text-[var(--color-text-tertiary)]">{demand.id}</td>
                    <td className="whitespace-pre-wrap text-[var(--color-text-secondary)]">{demand.demand_note || "-"}</td>
                    <td>
                      {canWrite && <div className="flex items-center gap-1">
                        <button type="button" title="移出需求" aria-label={`移出 ${demand.title} 的需求`} disabled={remove.isPending} onClick={async () => { if (await confirm({ title: "移出需求台账？", description: "保留岗位、简历、面试、Offer和历史月目标。", confirmLabel: "移出" })) remove.mutate(demand.id); }} className="w-8 h-8 inline-flex items-center justify-center rounded-lg hover:bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]"><Trash2 className="w-4 h-4" /></button>
                        <button
                          type="button"
                          title="编辑需求"
                          aria-label={`编辑 ${demand.title} 的需求`}
                          onClick={() => setFormMode({ kind: "edit", demand })}
                          className="w-8 h-8 inline-flex items-center justify-center rounded-lg hover:bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]"
                        ><Pencil className="w-4 h-4" /></button>
                      </div>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pagination page={page} pageCount={pageCount} total={total} pageSize={PAGE_SIZE} onChange={goto} />
        </div>
      )}
      {formMode && (
        <DemandForm key={formMode.kind === "edit" ? formMode.demand.id : "create"} month={formMode.kind === "edit" ? formMode.demand.month : month} mode={formMode} onClose={() => setFormMode(null)} />
      )}
    </main>
  );
}

function DemandForm({ mode, month, onClose }: { mode: FormMode; month: string; onClose: () => void }) {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const demand = mode.kind === "edit" ? mode.demand : null;
  const [existingJobId, setExistingJobId] = useState("");
  const [createdJobId, setCreatedJobId] = useState("");
  const [filledJobId, setFilledJobId] = useState("");
  const [monthlyTarget, setMonthlyTarget] = useState(demand?.monthly_target?.toString() ?? "");
  const [title, setTitle] = useState(demand?.title ?? "");
  const [orgId, setOrgId] = useState(demand ? demand.org_unit_id ?? "" : user?.org_unit_id ?? "");
  const [headcount, setHeadcount] = useState(demand?.required_headcount?.toString() ?? "");
  const [salary, setSalary] = useState(demand?.salary_range ?? "");
  const [note, setNote] = useState(demand?.demand_note ?? "");
  const selectedJob = useQuery({
    queryKey: ["job", existingJobId],
    queryFn: () => fetchJSON<{ id: string; org_unit_id: string | null }>(`/api/jobs/${existingJobId}`),
    enabled: Boolean(existingJobId) && !demand,
    retry: false,
  });
  // 部门成功回填前禁止保存；旧选择的迟到响应不能覆盖当前岗位部门。
  useEffect(() => {
    if (selectedJob.data?.id !== existingJobId || selectedJob.isFetching) return;
    setOrgId(selectedJob.data.org_unit_id ?? "");
    setFilledJobId(existingJobId);
  }, [existingJobId, selectedJob.data, selectedJob.isFetching]);
  const jobOrgReady = !existingJobId || (
    filledJobId === existingJobId && !selectedJob.isFetching && !selectedJob.isError
  );
  const orgs = useQuery({
    queryKey: ["demand-org-options"],
    queryFn: () => fetchJSON<DemandOrg[]>("/api/demands/org-options"),
  });
  const save = useMutation({
    mutationFn: async () => {
      const metadata = {
        org_unit_id: orgId || null,
        required_headcount: headcount === "" ? null : Number(headcount),
        salary_range: salary.trim(),
        demand_note: note.trim(),
      };
      // 优先复用已有岗位；只有HR明确填写新名称时创建岗位。
      const saved = demand ?? (existingJobId ? { id: existingJobId } : createdJobId ? { id: createdJobId } : await fetchJSON<{ id: string }>("/api/jobs/", { method: "POST", body: JSON.stringify({ ...metadata, title: title.trim() }) }));
      // 岗位创建与需求保存分两次请求，后一步失败时复用已创建ID，避免重试重复建岗。
      if (!demand && !existingJobId) setCreatedJobId(saved.id);
      return fetchJSON<{ id: string }>(`/api/demands/${saved.id}`, {
        method: "PUT", body: JSON.stringify({ ...metadata, month, monthly_target: monthlyTarget === "" ? null : Number(monthlyTarget) }),
      });
    },
    onSuccess: (saved) => {
      queryClient.invalidateQueries({ queryKey: ["demands"] });
      queryClient.invalidateQueries({ queryKey: ["jobs"] });
      queryClient.invalidateQueries({ queryKey: ["recruitment"] });
      queryClient.invalidateQueries({ queryKey: ["job", saved.id] });
      onClose();
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!save.isPending && !orgs.isPending && !orgs.isError && jobOrgReady && (title.trim() || existingJobId)) save.mutate();
  }
  const close = () => { if (!save.isPending) onClose(); };

  return (
    <Modal open title={demand ? "编辑需求" : "新增需求"} onClose={close} footer={
      <>
        <Button variant="secondary" onClick={close} disabled={save.isPending}>取消</Button>
        <Button type="submit" form="demand-form" disabled={save.isPending || orgs.isPending || orgs.isError || !jobOrgReady || (!title.trim() && !existingJobId)}>
          <Save className="w-4 h-4" />{save.isPending ? "保存中..." : "保存"}
        </Button>
      </>
    }>
      <form id="demand-form" onSubmit={submit} className="flex flex-col gap-4 pb-4">
        <fieldset disabled={save.isPending} className="flex flex-col gap-4 min-w-0">
          {!demand && <div className="flex flex-col gap-2 text-sm"><span>选择已有岗位（或下方填写新岗位）</span><JobSelect value={existingJobId} selectedTitle={null} onChange={(jobId) => { if (jobId !== existingJobId) { setFilledJobId(""); setExistingJobId(jobId); } }} disabled={Boolean(createdJobId)} /></div>}
          {!existingJobId && <Input id="demand-title" label="岗位名称" value={title} onChange={(event) => setTitle(event.target.value)} required maxLength={256} readOnly={Boolean(demand || createdJobId)} />}
          {createdJobId && <p className="text-sm text-[var(--color-text-secondary)]">岗位已创建，重试将继续保存此岗位的需求。</p>}
          <div className="flex flex-col gap-1.5">
            <label htmlFor="demand-org" className="text-[13px] font-medium text-[#374151]">部门</label>
            <select id="demand-org" value={orgId} onChange={(event) => setOrgId(event.target.value)} disabled={orgs.isPending || orgs.isError || !jobOrgReady} className="h-10 w-full min-w-0 px-3 rounded-lg border border-[var(--color-border-subtle)] bg-white text-sm">
              <option value="">未分配部门</option>
              {orgs.data?.map((org) => <option key={org.id} value={org.id}>{org.name}</option>)}
            </select>
            {orgs.isError && <div role="alert" className="text-sm text-red-600 flex flex-wrap items-center gap-2">
              部门加载失败
              <button type="button" className="underline" onClick={() => orgs.refetch()}>重试</button>
            </div>}
            {existingJobId && selectedJob.isFetching && <p className="text-sm text-[var(--color-text-secondary)]">正在回填岗位部门…</p>}
            {existingJobId && selectedJob.isError && <div role="alert" className="text-sm text-red-600 flex flex-wrap items-center gap-2">
              岗位部门加载失败
              <button type="button" className="underline" onClick={() => void selectedJob.refetch()}>重试</button>
            </div>}
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <Input id="demand-headcount" label="需求人数" type="number" min={0} max={2147483647} step={1} value={headcount} onChange={(event) => setHeadcount(event.target.value)} />
            <Input id="demand-monthly" label={`${month} 招聘目标`} type="number" min={0} max={2147483647} step={1} value={monthlyTarget} onChange={(event) => setMonthlyTarget(event.target.value)} />
            {demand && <Input id="demand-offers" label="Offer 人数" type="number" value={demand.offer_count} readOnly />}
          </div>
          <Input id="demand-salary" label="薪资" value={salary} maxLength={128} onChange={(event) => setSalary(event.target.value)} />
          <div className="flex flex-col gap-1.5">
            <label htmlFor="demand-note" className="text-[13px] font-medium text-[#374151]">备注</label>
            <textarea id="demand-note" value={note} maxLength={2000} onChange={(event) => setNote(event.target.value)} rows={3} className="w-full px-3.5 py-2.5 rounded-lg border border-[var(--color-border-subtle)] text-sm resize-y" />
          </div>
        </fieldset>
        {save.isError && <p role="alert" className="text-sm text-red-600 break-words">{save.error instanceof Error ? save.error.message : "保存失败"}</p>}
      </form>
    </Modal>
  );
}
