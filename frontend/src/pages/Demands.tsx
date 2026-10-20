import { useEffect, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ClipboardList, Pencil, Plus, RefreshCw, Save } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { Empty } from "@/components/ui/empty";
import { SearchInput } from "@/components/ui/search-input";
import { Pagination } from "@/components/ui/pagination";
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
  salary_range: string;
  demand_note: string;
};

type DemandOrg = { id: string; name: string };
type FormMode = { kind: "create" } | { kind: "edit"; demand: Demand };

export function Demands() {
  const { hasPermission } = useAuth();
  const canWrite = hasPermission(PERM.WRITE_JOBS);
  const queryClient = useQueryClient();
  const [formMode, setFormMode] = useState<FormMode | null>(null);
  const { data, isLoading, isError, error, page, pageCount, total, goto, q, setQ } =
    usePagedQuery<Demand>({
      key: ["demands"],
      url: "/api/demands/",
      // Offer 发送由后台异步完成，停留在台账时也刷新成功人数。
      refetchInterval: () => 15000,
    });
  const [inputQ, setInputQ] = useState(q);
  useEffect(() => setInputQ(q), [q]);
  const items = data?.items ?? [];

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
        <span className="text-sm text-[var(--color-text-secondary)]">共 {total} 个岗位</span>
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
                  <th scope="col" className="w-[13%]">部门</th>
                  <th scope="col" className="w-[17%]">岗位名称</th>
                  <th scope="col" className="w-[9%] text-right">需求人数</th>
                  <th scope="col" className="w-[10%] text-right" title="已成功发送 Offer 的候选人数，同一岗位按候选人去重">Offer 人数</th>
                  <th scope="col" className="w-[13%]">薪资</th>
                  <th scope="col" className="w-[17%]">岗位 ID</th>
                  <th scope="col" className="w-[16%]">备注</th>
                  <th scope="col" className="w-[5%]"><span className="sr-only">操作</span></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--color-border-row)]">
                {items.map((demand) => (
                  <tr key={demand.id} className="hover:bg-[var(--color-bg-muted)] [&>td]:px-4 [&>td]:py-4 [&>td]:align-top [&>td]:break-words">
                    <td className="text-[var(--color-text-secondary)]">{demand.org_unit_name ?? "未分配部门"}</td>
                    <td><Link to={`/jobs/${demand.id}`} className="font-medium hover:underline">{demand.title}</Link></td>
                    <td className="text-right font-mono tabular-nums">{demand.required_headcount ?? "未填写"}</td>
                    <td className="text-right font-mono tabular-nums">{demand.offer_count}</td>
                    <td>{demand.salary_range || "未填写"}</td>
                    <td className="font-mono text-xs text-[var(--color-text-tertiary)]">{demand.id}</td>
                    <td className="whitespace-pre-wrap text-[var(--color-text-secondary)]">{demand.demand_note || "-"}</td>
                    <td>
                      {canWrite && (
                        <button
                          type="button"
                          title="编辑需求"
                          aria-label={`编辑 ${demand.title} 的需求`}
                          onClick={() => setFormMode({ kind: "edit", demand })}
                          className="w-8 h-8 -my-1 -mx-2 inline-flex items-center justify-center rounded-lg hover:bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]"
                        ><Pencil className="w-4 h-4" /></button>
                      )}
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
        <DemandForm key={formMode.kind === "edit" ? formMode.demand.id : "create"} mode={formMode} onClose={() => setFormMode(null)} />
      )}
    </main>
  );
}

function DemandForm({ mode, onClose }: { mode: FormMode; onClose: () => void }) {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const demand = mode.kind === "edit" ? mode.demand : null;
  const [title, setTitle] = useState(demand?.title ?? "");
  const [orgId, setOrgId] = useState(demand ? demand.org_unit_id ?? "" : user?.org_unit_id ?? "");
  const [headcount, setHeadcount] = useState(demand?.required_headcount?.toString() ?? "");
  const [salary, setSalary] = useState(demand?.salary_range ?? "");
  const [note, setNote] = useState(demand?.demand_note ?? "");
  const orgs = useQuery({
    queryKey: ["demand-org-options"],
    queryFn: () => fetchJSON<DemandOrg[]>("/api/demands/org-options"),
  });
  const save = useMutation({
    mutationFn: () => {
      const metadata = {
        org_unit_id: orgId || null,
        required_headcount: headcount === "" ? null : Number(headcount),
        salary_range: salary.trim(),
        demand_note: note.trim(),
      };
      // 新需求走现有岗位创建接口，复用配额、权限、首版快照及真实岗位 ID。
      return fetchJSON<{ id: string }>(demand ? `/api/demands/${demand.id}` : "/api/jobs/", {
        method: demand ? "PUT" : "POST",
        body: JSON.stringify(demand ? metadata : { ...metadata, title: title.trim() }),
      });
    },
    onSuccess: (saved) => {
      queryClient.invalidateQueries({ queryKey: ["demands"] });
      queryClient.invalidateQueries({ queryKey: ["jobs"] });
      queryClient.invalidateQueries({ queryKey: ["job", saved.id] });
      onClose();
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!save.isPending && !orgs.isPending && !orgs.isError && title.trim()) save.mutate();
  }
  const close = () => { if (!save.isPending) onClose(); };

  return (
    <Modal open title={demand ? "编辑需求" : "新增需求"} onClose={close} footer={
      <>
        <Button variant="secondary" onClick={close} disabled={save.isPending}>取消</Button>
        <Button type="submit" form="demand-form" disabled={save.isPending || orgs.isPending || orgs.isError || !title.trim()}>
          <Save className="w-4 h-4" />{save.isPending ? "保存中..." : "保存"}
        </Button>
      </>
    }>
      <form id="demand-form" onSubmit={submit} className="flex flex-col gap-4 pb-4">
        <fieldset disabled={save.isPending} className="flex flex-col gap-4 min-w-0">
          <Input id="demand-title" label="岗位名称" value={title} onChange={(event) => setTitle(event.target.value)} required maxLength={256} readOnly={Boolean(demand)} />
          <div className="flex flex-col gap-1.5">
            <label htmlFor="demand-org" className="text-[13px] font-medium text-[#374151]">部门</label>
            <select id="demand-org" value={orgId} onChange={(event) => setOrgId(event.target.value)} disabled={orgs.isPending || orgs.isError} className="h-10 w-full min-w-0 px-3 rounded-lg border border-[var(--color-border-subtle)] bg-white text-sm">
              <option value="">未分配部门</option>
              {orgs.data?.map((org) => <option key={org.id} value={org.id}>{org.name}</option>)}
            </select>
            {orgs.isError && <div role="alert" className="text-sm text-red-600 flex flex-wrap items-center gap-2">
              部门加载失败
              <button type="button" className="underline" onClick={() => orgs.refetch()}>重试</button>
            </div>}
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <Input id="demand-headcount" label="需求人数" type="number" min={0} max={2147483647} step={1} value={headcount} onChange={(event) => setHeadcount(event.target.value)} />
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
