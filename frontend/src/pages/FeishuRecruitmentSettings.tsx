import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLink, Mail, Plus, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { ApiError, fetchJSON } from "@/lib/api";
import { MailboxPull } from "@/pages/FeishuRecruitment";

const API = "/api/feishu-recruitment";
const KEY = ["feishu-recruitment", "mailboxes"];
const ERROR = "rounded-lg bg-[var(--color-danger-soft)] px-4 py-3 text-sm text-red-800";
const SELECT = "h-10 rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 text-sm";

type Person = { id: string; name: string };
type Mailbox = {
  id: string;
  email: string;
  imap_host: string;
  imap_port: number;
  folder: string;
  sender_allowlist: string;
  sync_start_date: string;
  owners: Person[];
  is_enabled: boolean;
  automatic: boolean;
  interval_seconds: number;
  credentials_configured: boolean;
  worker_ready: boolean;
  can_edit: boolean;
  configuration_writable: boolean;
  can_pull: boolean;
  connection_status: string;
  feishu_url: string;
  last_run: { state: string; updated_at: string; fetched_messages?: number; new_resumes?: number } | null;
};
type Mailboxes = { items: Mailbox[]; members: Person[]; can_manage_all: boolean; feishu_url: string };
type Settings = {
  email: string;
  imap_host: string;
  imap_port: number;
  sender_allowlist: string;
  sync_start_date: string;
  owner_open_id: string;
  password: string;
  is_enabled: boolean;
  automatic: boolean;
  interval_seconds: number;
};

export function FeishuMailboxSettings() {
  const cache = useQueryClient();
  const [editing, setEditing] = useState<Mailbox | null>(null);
  const [creating, setCreating] = useState(false);
  const boxes = useQuery({
    queryKey: KEY,
    queryFn: ({ signal }) => fetchJSON<Mailboxes>(`${API}/mailboxes`, { signal }),
    retry: false,
    refetchInterval: 10000,
  });

  return (
    <main className="mx-auto flex w-full max-w-6xl flex-col gap-5 px-4 py-6 sm:px-8">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="font-heading text-2xl font-semibold">邮箱获取</h1>
          <p className="mt-2 text-sm text-[var(--color-text-secondary)]">邮箱配置和收件归属同步到飞书，多位员工共用一套招聘数据。每人可关联多个邮箱。</p>
        </div>
        <div className="flex gap-2">
          <Button variant="secondary" disabled={boxes.isFetching} onClick={() => void boxes.refetch()}><RefreshCw className="size-4" />刷新</Button>
          <Button disabled={!boxes.data} onClick={() => setCreating(true)}><Plus className="size-4" />添加邮箱</Button>
        </div>
      </div>
      {boxes.isPending && <p role="status">正在读取飞书邮箱配置…</p>}
      {boxes.isError && <p role="alert" className={ERROR}>{boxes.error instanceof ApiError ? boxes.error.message : "邮箱配置读取失败"}</p>}
      {boxes.data && (
        <>
          <a className="inline-flex items-center gap-1 self-start text-sm underline" href={boxes.data.feishu_url} target="_blank" rel="noopener noreferrer">
            打开飞书邮箱连接表<ExternalLink className="size-3.5" />
          </a>
          {boxes.data.items.length === 0 && <p className="rounded-xl bg-white p-6">当前飞书用户尚未关联收件邮箱，请在飞书「邮箱连接」中关联本人。</p>}
          <div className="grid gap-4">
            {boxes.data.items.map((box) => (
              <MailboxCard key={box.id} box={box} onEdit={() => setEditing(box)} onChanged={() => void cache.invalidateQueries({ queryKey: KEY })} />
            ))}
          </div>
          {editing && <MailboxEditor key={editing.id} mailbox={editing} members={boxes.data.members} canManageAll={boxes.data.can_manage_all} onClose={() => setEditing(null)} />}
          {creating && <MailboxEditor key="new" members={boxes.data.members} canManageAll={boxes.data.can_manage_all} onClose={() => setCreating(false)} />}
        </>
      )}
    </main>
  );
}

function MailboxCard({ box, onEdit, onChanged }: { box: Mailbox; onEdit: () => void; onChanged: () => void }) {
  const test = useMutation({
    mutationFn: () => fetchJSON<{ ok: boolean; message: string }>(`${API}/mailboxes/${box.id}/test`, { method: "POST" }),
    retry: false,
    onSuccess: onChanged,
  });
  return (
    <section className="rounded-xl border border-[var(--color-border-subtle)] bg-white p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="inline-flex min-w-0 items-center gap-2 font-semibold"><Mail className="size-4 shrink-0" /><span className="break-all">{box.email}</span></h2>
        {box.can_edit && box.configuration_writable && <Button variant="secondary" onClick={onEdit}>配置邮箱</Button>}
      </div>
      <dl className="mt-4 grid gap-x-8 gap-y-3 text-sm sm:grid-cols-2 lg:grid-cols-3">
        <div><dt className="text-[var(--color-text-secondary)]">飞书关联人</dt><dd className="mt-1">{box.owners.map((person) => person.name).join("、") || "待关联"}</dd></div>
        <div><dt className="text-[var(--color-text-secondary)]">IMAP 收件</dt><dd className="mt-1 break-all">{box.imap_host}:{box.imap_port} · {box.folder}</dd></div>
        <div><dt className="text-[var(--color-text-secondary)]">自动拉取</dt><dd className="mt-1">{box.automatic ? `每 ${box.interval_seconds / 60} 分钟` : "已关闭"}</dd></div>
        <div><dt className="text-[var(--color-text-secondary)]">授权码</dt><dd className="mt-1">{box.credentials_configured ? "已加密保存" : "待配置"}</dd></div>
        <div><dt className="text-[var(--color-text-secondary)]">采集服务</dt><dd className="mt-1">{box.worker_ready ? "已就绪" : "等待邮箱配置"}</dd></div>
        <div><dt className="text-[var(--color-text-secondary)]">连接测试</dt><dd className="mt-1">{box.connection_status || "待测试"}</dd></div>
      </dl>
      {box.last_run && <p className="mt-4 text-sm text-[var(--color-text-secondary)]">
        最近采集 {new Date(box.last_run.updated_at).toLocaleString("zh-CN")} · {box.last_run.state === "success"
          ? `完成，处理 ${box.last_run.fetched_messages ?? 0} 封邮件，新增 ${box.last_run.new_resumes ?? 0} 份简历`
          : "失败，请检查配置后重试"}
      </p>}
      <div className="mt-4 flex flex-wrap items-center gap-3">
        {box.can_edit && <Button variant="secondary" disabled={!box.credentials_configured || test.isPending} onClick={() => test.mutate()}>{test.isPending ? "测试中…" : "测试连接"}</Button>}
        {box.can_pull && <MailboxPull mailbox={box} selected />}
        <a className="text-sm underline" href={box.feishu_url} target="_blank" rel="noopener noreferrer">飞书配置记录</a>
      </div>
      {test.data && <p role="status" className={`mt-3 text-sm ${test.data.ok ? "text-green-800" : "text-red-800"}`}>{test.data.message}</p>}
      {test.isError && <p role="alert" className={`${ERROR} mt-3`}>{test.error instanceof ApiError ? test.error.message : "连接测试失败"}</p>}
    </section>
  );
}

function MailboxEditor({ mailbox, members, canManageAll, onClose }: { mailbox?: Mailbox; members: Person[]; canManageAll: boolean; onClose: () => void }) {
  const cache = useQueryClient();
  const [form, setForm] = useState<Settings>({
    email: mailbox?.email ?? "", imap_host: mailbox?.imap_host ?? "imap.exmail.qq.com", imap_port: mailbox?.imap_port ?? 993,
    sender_allowlist: mailbox?.sender_allowlist || "cv@service.bosszhipin.com", sync_start_date: mailbox?.sync_start_date ?? new Date().toISOString().slice(0,10),
    owner_open_id: mailbox?.owners.length === 1 ? mailbox.owners[0].id : members.length === 1 ? members[0].id : "", password: "",
    is_enabled: mailbox?.is_enabled ?? true, automatic: mailbox?.automatic ?? false, interval_seconds: mailbox?.interval_seconds ?? 300,
  });
  const save = useMutation({
    mutationFn: () => fetchJSON<Mailbox>(`${API}/mailboxes${mailbox ? `/${mailbox.id}` : ""}`, { method: mailbox ? "PUT" : "POST", body: JSON.stringify(form) }),
    retry: false,
    networkMode: "always",
    onSuccess: () => {
      void cache.invalidateQueries({ queryKey: KEY });
      void cache.invalidateQueries({ queryKey: ["feishu-recruitment", "resumes"] });
      onClose();
    },
  });
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!save.isPending) save.mutate();
  }
  return (
    <Modal open title="配置收件邮箱" onClose={onClose} footer={<>
      <Button variant="secondary" disabled={save.isPending} onClick={onClose}>取消</Button>
      <Button type="submit" form="feishu-mailbox-settings" disabled={save.isPending}>{save.isPending ? "保存中…" : "保存到飞书"}</Button>
    </>}>
      <form id="feishu-mailbox-settings" className="space-y-4" onSubmit={submit}>
        <Input name="mailbox-email" label="邮箱地址" type="email" value={form.email} readOnly={!!mailbox} required onChange={(event) => setForm({ ...form, email: event.target.value })} />
        <label className="flex flex-col gap-1.5 text-sm">飞书关联人
          <select aria-label="飞书关联人" className={SELECT} required disabled={!canManageAll} value={form.owner_open_id} onChange={(event) => setForm({ ...form, owner_open_id: event.target.value })}>
            <option value="">请选择</option>
            {members.map((person) => <option key={person.id} value={person.id}>{person.name}</option>)}
          </select>
        </label>
        <div className="grid gap-3 sm:grid-cols-2">
          <Input name="imap-host" label="IMAP 主机" value={form.imap_host} required onChange={(event) => setForm({ ...form, imap_host: event.target.value })} />
          <Input name="imap-port" label="IMAP 端口（隐式 TLS）" type="number" min={1} max={65535} value={form.imap_port} required onChange={(event) => setForm({ ...form, imap_port: Number(event.target.value) })} />
        </div>
        <Input name="imap-password" label="IMAP 授权码或密码" type="password" autoComplete="new-password" value={form.password} required={!mailbox?.credentials_configured} placeholder={mailbox?.credentials_configured ? "留空保留现有授权码" : "输入邮箱授权码"} onChange={(event) => setForm({ ...form, password: event.target.value })} />
        <Input name="sender-allowlist" label="招聘来信发件人（英文逗号分隔）" value={form.sender_allowlist} required onChange={(event) => setForm({ ...form, sender_allowlist: event.target.value })} />
        <Input name="sync-start-date" label="首次拉取起始日期" type="date" value={form.sync_start_date} required onChange={(event) => setForm({ ...form, sync_start_date: event.target.value })} />
        <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={form.is_enabled} onChange={(event) => setForm({ ...form, is_enabled: event.target.checked })} />启用收件</label>
        <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={form.automatic} onChange={(event) => setForm({ ...form, automatic: event.target.checked })} />自动拉取</label>
        <Input name="sync-interval" label="自动拉取间隔（分钟）" type="number" min={1} max={1440} value={form.interval_seconds / 60} required onChange={(event) => setForm({ ...form, interval_seconds: Number(event.target.value) * 60 })} />
        <p className="text-xs text-[var(--color-text-secondary)]">收件文件夹为 INBOX。关闭自动拉取后仍可点击立即拉取。</p>
        {save.isError && <p role="alert" className={ERROR}>{save.error instanceof ApiError ? save.error.message : "邮箱设置保存失败"}</p>}
      </form>
    </Modal>
  );
}

type FeishuLink = { name: string; url: string };
type FeishuSettings = {
  app_id: string;
  base_url: string;
  tables: FeishuLink[];
  // 兼容尚未返回 views 的设置接口，入口以服务端提供的视图为准。
  views?: (FeishuLink & { table_name: string })[];
};

export function FeishuConnectionSettings() {
  const state = useQuery({
    queryKey: ["feishu-recruitment", "feishu-settings"],
    queryFn: ({ signal }) => fetchJSON<FeishuSettings>(`${API}/settings/feishu`, { signal }),
    retry: false,
  });
  const views = state.data?.views ?? [];

  return (
    <main className="mx-auto flex w-full max-w-5xl flex-col gap-5 px-4 py-6 sm:px-8">
      <h1 className="font-heading text-2xl font-semibold">飞书入口</h1>
      {state.isPending && <p role="status" className="text-sm text-[var(--color-text-secondary)]">正在读取飞书入口…</p>}
      {state.isError && (
        <p role="alert" className={ERROR}>{state.error instanceof ApiError ? state.error.message : "飞书入口读取失败"}</p>
      )}
      {state.data && (
        <>
          <section className="rounded-xl border border-[var(--color-border-subtle)] bg-white p-5">
            <h2 className="font-heading font-semibold">日常视图</h2>
            {views.length > 0 ? (
              <ul className="mt-4 grid gap-3 sm:grid-cols-2">
                {views.map((view) => (
                  <li key={view.url}>
                    <a
                      className="flex h-full items-start justify-between gap-3 rounded-lg border border-[var(--color-border-subtle)] px-4 py-3 transition-colors hover:bg-[var(--color-bg-muted)]"
                      href={view.url}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      <span className="min-w-0 wrap-anywhere">
                        <span className="block text-sm font-medium">{view.name}</span>
                        <span className="mt-1 block text-xs text-[var(--color-text-secondary)]">{view.table_name}</span>
                      </span>
                      <ExternalLink aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 text-[var(--color-text-secondary)]" />
                    </a>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-2 text-sm text-[var(--color-text-secondary)]">暂无可用的日常飞书视图。</p>
            )}
          </section>

          <details className="rounded-xl border border-[var(--color-border-subtle)] bg-white">
            <summary className="cursor-pointer px-5 py-4 text-sm font-medium">维护台账</summary>
            <div className="space-y-3 px-5 pb-5 text-sm">
              {state.data.base_url && (
                <a className="inline-flex items-center gap-1 underline" href={state.data.base_url} target="_blank" rel="noopener noreferrer">
                  打开招聘多维表格<ExternalLink aria-hidden="true" className="size-3.5" />
                </a>
              )}
              {state.data.tables.length > 0 ? (
                <ul className="grid gap-2 sm:grid-cols-2">
                  {state.data.tables.map((table) => (
                    <li key={table.url}>
                      <a className="underline" href={table.url} target="_blank" rel="noopener noreferrer">{table.name}</a>
                    </li>
                  ))}
                </ul>
              ) : <p className="text-[var(--color-text-secondary)]">暂无台账链接。</p>}
            </div>
          </details>

          <details className="rounded-xl border border-[var(--color-border-subtle)] bg-white">
            <summary className="cursor-pointer px-5 py-4 text-sm font-medium">App ID</summary>
            <p className="break-all px-5 pb-5 text-sm text-[var(--color-text-secondary)]">{state.data.app_id || "暂无 App ID。"}</p>
          </details>
        </>
      )}
    </main>
  );
}
