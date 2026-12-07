import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ClipboardList, Mail, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Empty } from "@/components/ui/empty";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { SearchInput } from "@/components/ui/search-input";
import { ApiError, fetchJSON } from "@/lib/api";
import { JOB_CATEGORIES } from "@/pages/FeishuRecruitment";

const API = "/api/feishu-recruitment";
const DEMANDS_KEY = ["feishu-recruitment", "demands"];
const TEMPLATES_KEY = ["feishu-recruitment", "templates"];
const PAGE_STYLE = "mx-auto flex max-w-7xl flex-col gap-5 px-4 py-6 sm:px-8 sm:py-8";
const CARD_STYLE = "overflow-hidden rounded-2xl border border-[var(--color-border-subtle)] bg-white";
const FIELD_STYLE = "rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 py-2 text-sm";
const ERROR_STYLE = "rounded-lg bg-[var(--color-danger-soft)] px-4 py-3 text-sm text-red-800";
const TABLE_STYLE = "w-full min-w-[680px] text-left text-sm";
const TABLE_HEADER = "bg-[var(--color-bg-muted)] text-[var(--color-text-secondary)] [&>th]:px-4 [&>th]:py-3 [&>th]:font-medium";
const TABLE_ROW = "align-top [&>td]:px-4 [&>td]:py-3";

type TextCell = string | { type: "text"; text: string }[] | null;
type BaseRow<T> = { record_id: string; fields: T };
type PositionLink = { link_record_ids?: string[] } | { type: "text"; table_id: string; record_ids?: string[] }[] | null;

// Base 文本列在不同读接口返回字符串或文本片段，编辑时使用原始文本内容。
function cellText(value?: TextCell) {
  if (typeof value === "string") return value;
  return Array.isArray(value) ? value.map((fragment) => fragment.text).join("") : "";
}

type Demand = BaseRow<{
  需求编号?: TextCell;
  关联岗位?: PositionLink;
  部门?: TextCell;
  城市?: TextCell;
  用工类型?: string;
  招聘负责人?: { id: string; name: string }[];
  计划人数?: number | null;
  状态?: string;
}>;
type DemandsData = {
  items: Demand[];
  application_counts: Record<string, number>;
  options: { 状态: string[]; 用工类型: string[] };
  positions: BaseRow<{ 标准名称?: TextCell; 岗位编号?: TextCell; 岗位类别?: TextCell }>[];
  can_edit: boolean;
};
type DemandPatch = { status?: string; planned_count?: number; city?: string; department?: string };

function positionIds(link: PositionLink | undefined) {
  // Search 给关联 ID 对象，GET 给 text 片段，均按记录 ID 与岗位库关联。
  return Array.isArray(link) ? link.flatMap((entry) => entry.record_ids ?? []) : link?.link_record_ids ?? [];
}

function displayPositions(link: PositionLink | undefined, positions: Map<string, string>) {
  return positionIds(link).map((id) => positions.get(id) || "岗位不可见").join("、");
}

function EnumField({ name, value, options, onChange }: {
  name: string;
  value: string;
  options: string[];
  onChange: (value: string) => void;
}) {
  return (
    <label className="flex flex-col gap-1.5 text-sm">
      {name}
      <select className={FIELD_STYLE} value={value} onChange={(event) => onChange(event.target.value)}>
        {!options.includes(value) && <option value={value} disabled>{value || "未设置"}</option>}
        {options.map((option) => <option key={option} value={option}>{option}</option>)}
      </select>
    </label>
  );
}

function ReloadButton({ pending, onClick }: { pending: boolean; onClick: () => void }) {
  return (
    <Button type="button" variant="secondary" disabled={pending} onClick={onClick}>
      <RefreshCw aria-hidden="true" className={`size-4 ${pending ? "animate-spin" : ""}`} />
      {pending ? "读取中…" : "刷新列表"}
    </Button>
  );
}

export function FeishuDemands() {
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("");
  const [category, setCategory] = useState("");
  const [editing, setEditing] = useState<Demand | null>(null);
  const [saved, setSaved] = useState(false);
  const { data, error, isFetching, refetch } = useQuery({
    queryKey: DEMANDS_KEY,
    queryFn: ({ signal }) => fetchJSON<DemandsData>(`${API}/demands`, { signal }),
    retry: false,
  });

  const positions = new Map(data?.positions.map((position) => [
    position.record_id,
    cellText(position.fields.标准名称) || cellText(position.fields.岗位编号),
  ]));
  const positionCategories = new Map(data?.positions.map((position) => [
    position.record_id, cellText(position.fields.岗位类别),
  ]));
  // 一条需求可关联多个具体岗位，方向由这些岗位的类别汇总。
  const demandCategories = new Map(data?.items.map((row) => [row.record_id,
    [...new Set(positionIds(row.fields.关联岗位).map((id) => positionCategories.get(id)).filter(Boolean))],
  ]));
  const term = search.trim().toLowerCase();
  const items = data?.items.filter(({ record_id, fields }) => {
    if (status && fields.状态 !== status) return false;
    if (category && !demandCategories.get(record_id)?.includes(category)) return false;
    return !term || [cellText(fields.需求编号), cellText(fields.部门), cellText(fields.城市), displayPositions(fields.关联岗位, positions)]
      .some((text) => text.toLowerCase().includes(term));
  }) ?? [];

  return (
    <main className={PAGE_STYLE}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="font-heading text-2xl font-semibold">招聘需求</h1>
        <ReloadButton pending={isFetching} onClick={() => void refetch()} />
      </div>
      {data && !error && (
        <div className="flex flex-wrap items-center gap-3">
          <SearchInput value={search} onChange={setSearch} placeholder="搜索需求编号、岗位、部门或城市" ariaLabel="搜索招聘需求" className="w-full sm:w-80" />
          <select aria-label="筛选招聘方向" className={FIELD_STYLE} value={category} onChange={(event) => setCategory(event.target.value)}>
            <option value="">全部招聘方向</option>
            {JOB_CATEGORIES.map((name) => <option key={name} value={name}>{name}</option>)}
          </select>
          <select aria-label="筛选需求状态" className={FIELD_STYLE} value={status} onChange={(event) => setStatus(event.target.value)}>
            <option value="">全部状态</option>
            {data.options.状态.map((option) => <option key={option} value={option}>{option}</option>)}
          </select>
        </div>
      )}
      {saved && <p role="status" className="rounded-lg bg-[var(--color-success-soft)] px-4 py-2 text-sm text-emerald-900">招聘需求已保存。</p>}
      <section aria-label="招聘需求列表" aria-busy={isFetching} className={CARD_STYLE}>
        {error ? (
          <p role="alert" className={`${ERROR_STYLE} m-4`}>
            {error instanceof ApiError && error.status === 403 ? "当前账号无权查看招聘需求。" : "招聘需求加载失败，请刷新列表。"}
          </p>
        ) : !data ? (
          <p role="status" className="p-12 text-center text-sm">正在加载招聘需求…</p>
        ) : items.length === 0 ? (
          <Empty
            icon={ClipboardList}
            title={data.items.length > 0 ? "没有匹配的需求" : "暂无可查看的招聘需求"}
            description={data.items.length === 0 ? "可在飞书「招聘需求」表录入，保存后刷新列表即可查看。" : undefined}
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[840px] text-left text-sm">
              <thead><tr className={TABLE_HEADER}>
                <th scope="col">招聘方向 / 具体岗位</th><th scope="col">部门 / 城市</th><th scope="col">用工类型</th>
                <th scope="col">招聘负责人</th><th scope="col">计划人数</th><th scope="col">招聘进度</th>
                <th scope="col">状态</th>{data.can_edit && <th scope="col">操作</th>}
              </tr></thead>
              <tbody className="divide-y divide-[var(--color-border-row)]">
                {items.map((row) => (
                  <tr key={row.record_id} className={TABLE_ROW}>
                    <td>
                      <div className="font-medium">{demandCategories.get(row.record_id)?.join("、") || "方向待确认"}</div>
                      <div className="mt-1">{displayPositions(row.fields.关联岗位, positions) || "未关联具体岗位"}</div>
                      <div className="mt-1 text-xs text-[var(--color-text-secondary)]">{cellText(row.fields.需求编号) || "—"}</div>
                    </td>
                    <td><div>{cellText(row.fields.部门) || "—"}</div><div className="mt-1 text-xs text-[var(--color-text-secondary)]">{cellText(row.fields.城市) || "—"}</div></td>
                    <td>{row.fields.用工类型 || "—"}</td>
                    <td>{row.fields.招聘负责人?.map((person) => person.name || "姓名未同步").join("、") || "—"}</td>
                    <td>{row.fields.计划人数 ?? "—"}</td>
                    {/* 按需求记录 ID 读取关联应聘数，同一岗位下的多条需求分别统计。 */}
                    <td>{data.application_counts ? `应聘 ${data.application_counts[row.record_id] ?? 0} 人` : "—"}</td>
                    <td>{row.fields.状态 || "—"}</td>
                    {data.can_edit && (
                      <td><Button type="button" variant="secondary" className="px-3 py-1.5" disabled={isFetching} onClick={() => { setSaved(false); setEditing(row); }}>编辑</Button></td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {editing && data && (
        <DemandEditor key={editing.record_id} row={editing} statuses={data.options.状态}
          onClose={() => setEditing(null)} onSaved={() => { setEditing(null); setSaved(true); }} />
      )}
    </main>
  );
}

function DemandEditor({ row, statuses, onClose, onSaved }: {
  row: Demand;
  statuses: string[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const qc = useQueryClient();
  const fields = row.fields;
  const originalCount = fields.计划人数?.toString() ?? "";
  const [count, setCount] = useState(originalCount);
  const [status, setStatus] = useState(fields.状态 ?? "");
  const [city, setCity] = useState(cellText(fields.城市));
  const [department, setDepartment] = useState(cellText(fields.部门));
  const change: DemandPatch = {};
  // 仅写改动过的字段，旧数据中的空值和其他成员管理的字段保留原样。
  if (count !== originalCount) change.planned_count = Number(count);
  if (status !== (fields.状态 ?? "")) change.status = status;
  if (city !== cellText(fields.城市)) change.city = city;
  if (department !== cellText(fields.部门)) change.department = department;
  const changed = Object.keys(change).length > 0;
  const invalidCount = count !== originalCount && (!/^\d+$/.test(count) || !Number.isSafeInteger(Number(count)));
  const save = useMutation({
    mutationFn: (patch: DemandPatch) => fetchJSON<Demand>(`${API}/demands/${encodeURIComponent(row.record_id)}`, {
      method: "PATCH", body: JSON.stringify(patch),
    }),
    onSuccess: async () => {
      await qc.invalidateQueries({ queryKey: DEMANDS_KEY });
      onSaved();
    },
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (changed && !invalidCount && !save.isPending) save.mutate(change);
  }

  return (
    <Modal open title="编辑招聘需求" description={cellText(fields.需求编号)}
      onClose={() => { if (!save.isPending) onClose(); }} footer={(
        <>
          <Button type="button" variant="secondary" disabled={save.isPending} onClick={onClose}>取消</Button>
          <Button type="submit" form="feishu-demand-editor" disabled={!changed || invalidCount || save.isPending}>{save.isPending ? "保存中…" : "保存到飞书"}</Button>
        </>
      )}>
      <form id="feishu-demand-editor" className="space-y-3 pb-3" onSubmit={submit}>
        <fieldset disabled={save.isPending} className="grid gap-3 sm:grid-cols-2">
          <EnumField name="需求状态" value={status} options={statuses} onChange={setStatus} />
          <Input label="计划人数" name="feishu-demand-count" inputMode="numeric" value={count} onChange={(event) => setCount(event.target.value)} />
          <Input label="部门" name="feishu-demand-dept" value={department} onChange={(event) => setDepartment(event.target.value)} />
          <Input label="城市" name="feishu-demand-city" value={city} onChange={(event) => setCity(event.target.value)} />
        </fieldset>
        {invalidCount && <p role="alert" className="text-sm text-red-800">请输入非负整数作为计划人数。</p>}
        {save.isError && <p role="alert" className={ERROR_STYLE}>{save.error instanceof ApiError ? save.error.message : "未能确认需求保存结果。"}</p>}
      </form>
    </Modal>
  );
}

const OFFER_PURPOSES = new Set(["offer", "offer_social", "offer_fresh_graduate", "offer_intern"]);
type Template = BaseRow<{
  模板名称?: TextCell;
  用途编码?: TextCell;
  实际发送主题?: TextCell;
  正文纯文本?: TextCell;
  正文HTML?: TextCell;
  允许变量?: TextCell;
  必填变量?: TextCell;
  版本?: TextCell;
  发布状态?: string;
  可发送?: boolean | null;
}>;
type TemplatesData = { items: Template[]; options: { 发布状态: string[] }; can_edit: boolean };

export function FeishuOfferTemplates() {
  const [offerOnly, setOfferOnly] = useState(true);
  const [editing, setEditing] = useState<Template | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const { data, error, isFetching, refetch } = useQuery({
    queryKey: TEMPLATES_KEY,
    queryFn: ({ signal }) => fetchJSON<TemplatesData>(`${API}/templates`, { signal }),
    retry: false,
  });
  // Offer 的四个用途编码包含历史模板；不用模板标题推断用途。
  const items = data?.items.filter(({ fields }) => !offerOnly || OFFER_PURPOSES.has(cellText(fields.用途编码))) ?? [];

  return (
    <main className={PAGE_STYLE}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="font-heading text-2xl font-semibold">Offer 模板</h1>
        <ReloadButton pending={isFetching} onClick={() => void refetch()} />
      </div>
      {data && !error && (
        <div className="flex flex-wrap gap-2" role="group" aria-label="模板用途范围">
          <Button type="button" variant={offerOnly ? "primary" : "secondary"} aria-pressed={offerOnly} onClick={() => setOfferOnly(true)}>Offer 模板</Button>
          <Button type="button" variant={offerOnly ? "secondary" : "primary"} aria-pressed={!offerOnly} onClick={() => setOfferOnly(false)}>全部邮件模板</Button>
        </div>
      )}
      {notice && <p role="status" className="rounded-lg bg-[var(--color-success-soft)] px-4 py-2 text-sm text-emerald-900">{notice}</p>}
      <section aria-label="邮件模板列表" aria-busy={isFetching} className={CARD_STYLE}>
        {error ? (
          <p role="alert" className={`${ERROR_STYLE} m-4`}>
            {error instanceof ApiError && error.status === 403 ? "当前账号无权查看邮件模板。" : "邮件模板加载失败，请刷新列表。"}
          </p>
        ) : !data ? (
          <p role="status" className="p-12 text-center text-sm">正在加载邮件模板…</p>
        ) : items.length === 0 ? (
          <Empty icon={Mail} title={offerOnly ? "暂无 Offer 模板" : "暂无邮件模板"} />
        ) : (
          <div className="overflow-x-auto">
            <table className={TABLE_STYLE}>
              <thead><tr className={TABLE_HEADER}>
                <th scope="col">模板名称 / 实际发送主题</th><th scope="col">用途编码</th><th scope="col">版本</th>
                <th scope="col">发布状态</th><th scope="col">发送资格</th><th scope="col">操作</th>
              </tr></thead>
              <tbody className="divide-y divide-[var(--color-border-row)]">
                {items.map((row) => (
                  <tr key={row.record_id} className={TABLE_ROW}>
                    <td><div className="font-medium">{cellText(row.fields.模板名称) || "未命名模板"}</div><div className="mt-1 text-xs text-[var(--color-text-secondary)]">{cellText(row.fields.实际发送主题) || "—"}</div></td>
                    <td>{cellText(row.fields.用途编码) || "—"}</td><td>{cellText(row.fields.版本) || "—"}</td><td>{row.fields.发布状态 || "—"}</td>
                    <td>{row.fields.可发送 == null ? "—" : row.fields.可发送 ? "可发送" : "不可发送"}</td>
                    <td><Button type="button" variant="secondary" className="px-3 py-1.5" disabled={isFetching} onClick={() => { setNotice(null); setEditing(row); }}>{data.can_edit ? "编辑" : "查看"}</Button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {editing && data && (
        <TemplateEditor key={editing.record_id} row={editing} statuses={data.options.发布状态} canEdit={data.can_edit}
          onClose={() => setEditing(null)} onSaved={(updated) => {
            setEditing(null);
            const version = cellText(updated.fields.版本);
            setNotice(updated.fields.可发送 === false
              ? "邮件模板已保存，当前不可发送。"
              : `邮件模板已保存${version ? `为版本 ${version}` : ""}，可用于发送。`);
          }} />
      )}
    </main>
  );
}

function TemplateEditor({ row, statuses, canEdit, onClose, onSaved }: {
  row: Template;
  statuses: string[];
  canEdit: boolean;
  onClose: () => void;
  onSaved: (row: Template) => void;
}) {
  const qc = useQueryClient();
  const original = {
    name: cellText(row.fields.模板名称),
    subject: cellText(row.fields.实际发送主题),
    body: cellText(row.fields.正文纯文本),
    purpose: cellText(row.fields.用途编码),
    version: cellText(row.fields.版本),
    status: row.fields.发布状态 ?? "",
  };
  const [form, setForm] = useState(original);
  const html = cellText(row.fields.正文HTML);
  const published = original.status === "已发布";
  const canEditContent = canEdit;
  const availableStatuses = published ? statuses.filter((status) => status === "已发布" || status === "停用") : statuses;
  type Patch = Partial<typeof original> & { expected_version?: string };
  const patch: Patch = {};
  for (const key of Object.keys(original) as (keyof typeof original)[]) {
    if (form[key] !== original[key]) patch[key] = form[key];
  }
  const changed = Object.keys(patch).length > 0;
  const save = useMutation({
    mutationFn: (values: Patch) => fetchJSON<Template>(`${API}/templates/${encodeURIComponent(row.record_id)}`, {
      method: "PATCH", body: JSON.stringify(values),
    }),
    onSuccess: async (updated) => {
      await qc.invalidateQueries({ queryKey: TEMPLATES_KEY });
      onSaved(updated);
    },
  });
  const conflict = save.error instanceof ApiError && save.error.status === 409;

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canEdit || !changed || save.isPending || conflict) return;
    // 始终用打开编辑时读到的版本校验，版本只有在表单中变更过才写入。
    if (original.version) patch.expected_version = original.version;
    save.mutate(patch);
  }

  return (
    <Modal open title={canEdit ? "编辑邮件模板" : "查看邮件模板"} width={680}
      description={canEdit && published ? "修改后系统自动递增版本号，保存内容仍保持已发布并可发送。" : undefined}
      onClose={() => { if (!save.isPending) onClose(); }} footer={(
        <>
          <Button type="button" variant="secondary" disabled={save.isPending} onClick={onClose}>{canEdit ? "取消" : "关闭"}</Button>
          {conflict ? (
            <Button type="button" onClick={() => { onClose(); void qc.invalidateQueries({ queryKey: TEMPLATES_KEY }); }}>关闭并刷新模板</Button>
          ) : canEdit && (
            <Button type="submit" form="feishu-template-editor" disabled={!changed || save.isPending}>{save.isPending ? "保存中…" : "保存到飞书"}</Button>
          )}
        </>
      )}>
      <form id="feishu-template-editor" className="space-y-3 pb-3" onSubmit={submit}>
        <fieldset disabled={save.isPending} className="space-y-3">
          <Input label="模板名称" name="feishu-template-name" value={form.name} readOnly={!canEditContent} onChange={(event) => setForm({ ...form, name: event.target.value })} />
          <div className="grid gap-3 sm:grid-cols-3">
            <Input label="用途编码" name="feishu-template-purpose" value={form.purpose} readOnly />
            <Input label="版本" name="feishu-template-version" value={form.version} readOnly />
            {canEdit ? <EnumField name="发布状态" value={form.status} options={availableStatuses} onChange={(status) => setForm({ ...form, status })} />
              : <Input label="发布状态" name="feishu-template-status" value={form.status} readOnly />}
          </div>
          <Input label="实际发送主题" name="feishu-template-subject" value={form.subject} readOnly={!canEditContent} onChange={(event) => setForm({ ...form, subject: event.target.value })} />
          <label htmlFor="feishu-template-body" className="flex flex-col gap-1.5 text-sm">
            纯文本正文
            <textarea id="feishu-template-body" name="feishu-template-body" aria-label="纯文本正文" className={`${FIELD_STYLE} min-h-48 font-mono`} value={form.body} readOnly={!canEditContent} onChange={(event) => setForm({ ...form, body: event.target.value })} />
          </label>
        </fieldset>
        {html && (
          <details className="rounded-lg bg-[var(--color-bg-muted)] p-3 text-sm">
            <summary className="cursor-pointer font-medium">HTML 正文（只读）</summary>
            <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap wrap-anywhere text-xs">{html}</pre>
          </details>
        )}
        {canEdit && changed && <p role="status" className="rounded-lg bg-[var(--color-warning-soft)] px-3 py-2 text-sm text-[var(--color-warning-text)]">
          {published ? "保存后版本号将自动递增，并继续用于发送。" : "草稿保存后须选择已发布才能用于发送。"}
          {html && form.body !== original.body && " 修改纯文本正文会清空原 HTML 正文。"}
        </p>}
        {cellText(row.fields.允许变量) && <p className="whitespace-pre-wrap text-xs text-[var(--color-text-secondary)]">允许变量：{cellText(row.fields.允许变量)}</p>}
        {cellText(row.fields.必填变量) && <p className="whitespace-pre-wrap text-xs text-[var(--color-text-secondary)]">必填变量：{cellText(row.fields.必填变量)}</p>}
        {save.isError && <p role="alert" className={ERROR_STYLE}>{save.error instanceof ApiError ? save.error.message : "未能确认模板保存结果。"}</p>}
      </form>
    </Modal>
  );
}
