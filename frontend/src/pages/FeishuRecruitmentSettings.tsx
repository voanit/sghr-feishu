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
const MAILBOX_PROVIDERS = [
  { name: "腾讯企业邮", host: "imap.exmail.qq.com", url: "https://exmail.qq.com", help: "登录企业邮箱网页版，在设置中开启 IMAP 服务并生成客户端专用密码。若企业关闭了客户端收信，请联系企业邮箱管理员开通。" },
  { name: "QQ 邮箱", host: "imap.qq.com", url: "https://mail.qq.com", help: "登录 QQ 邮箱网页版，在设置中找到 POP3/IMAP/SMTP 服务，开启 IMAP 后按提示生成授权码。" },
  { name: "163 邮箱", host: "imap.163.com", url: "https://mail.163.com", help: "登录 163 邮箱网页版，在设置中找到 POP3/SMTP/IMAP，开启 IMAP/SMTP 服务并获取客户端授权码。" },
  { name: "阿里企业邮", host: "imap.qiye.aliyun.com", url: "https://mail.aliyun.com", help: "登录企业邮箱网页版，确认已开启 IMAP 客户端访问，并按企业设置获取客户端密码。" },
];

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
type Mailboxes = { items: Mailbox[]; members: Person[] };
type Settings = {
  email: string;
  imap_host: string;
  imap_port: number;
  sender_allowlist: string;
  sync_start_date: string;
  password: string;
  is_enabled: boolean;
  automatic: boolean;
  interval_seconds: number;
};
type SmtpSettings = {
  smtp_host: string;
  smtp_port: number;
  encryption: "ssl" | "starttls";
  username: string;
  from_email: string;
  from_name: string;
};
type SmtpConfiguration = SmtpSettings & {
  id: string;
  email: string;
  credentials_configured: boolean;
  configuration_error?: string;
};

export function FeishuMailboxSettings() {
  const cache = useQueryClient();
  const [editing, setEditing] = useState<Mailbox | null>(null);
  const [smtpEditing, setSmtpEditing] = useState<Mailbox | null>(null);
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
          <h1 className="font-heading text-2xl font-semibold">我的招聘邮箱</h1>
          <p className="mt-2 text-sm text-[var(--color-text-secondary)]">在这里添加和维护自己的收件邮箱。支持多个邮箱，收到的简历会自动关联到你的飞书账号。</p>
        </div>
        <div className="flex gap-2">
          <Button variant="secondary" disabled={boxes.isFetching} onClick={() => void boxes.refetch()}><RefreshCw className="size-4" />刷新</Button>
          <Button disabled={!boxes.data} onClick={() => setCreating(true)}><Plus className="size-4" />添加邮箱</Button>
        </div>
      </div>
      <section className="rounded-xl bg-[var(--color-bg-subtle)] p-5 text-sm">
        <h2 className="font-semibold">第一次配置</h2>
        <ol className="mt-3 grid gap-3 text-[var(--color-text-secondary)] sm:grid-cols-3">
          <li><strong className="block font-medium text-[var(--color-text-primary)]">开启邮箱收信服务</strong><span className="mt-1 block">登录邮箱网页版，开启 IMAP，生成客户端授权码。</span></li>
          <li><strong className="block font-medium text-[var(--color-text-primary)]">添加自己的邮箱</strong><span className="mt-1 block">选择邮箱类型，填写邮箱地址和授权码，设置拉取起始日期后保存。</span></li>
          <li><strong className="block font-medium text-[var(--color-text-primary)]">测试连接并开始收件</strong><span className="mt-1 block">保存后点击“测试连接”。启用自动拉取后，关闭网页仍会定时收取新简历。</span></li>
        </ol>
      </section>
      {boxes.isPending && <p role="status">正在读取飞书邮箱配置…</p>}
      {boxes.isError && <p role="alert" className={ERROR}>{boxes.error instanceof ApiError ? boxes.error.message : "邮箱配置读取失败"}</p>}
      {boxes.data && (
        <>
          {boxes.data.items.length === 0 && <p className="rounded-xl bg-white p-6">你还没有配置招聘邮箱。点击“添加邮箱”，保存后会自动关联当前飞书账号。</p>}
          <div className="grid gap-4">
            {boxes.data.items.map((box) => (
              <MailboxCard key={box.id} box={box} onEdit={() => setEditing(box)} onSmtpEdit={() => setSmtpEditing(box)} onChanged={() => void cache.invalidateQueries({ queryKey: KEY })} />
            ))}
          </div>
          {editing && <MailboxEditor key={editing.id} mailbox={editing} members={boxes.data.members} onClose={() => setEditing(null)} />}
          {smtpEditing && <SmtpEditor key={smtpEditing.id} mailbox={smtpEditing} onClose={() => setSmtpEditing(null)} />}
          {creating && <MailboxEditor key="new" members={boxes.data.members} onClose={() => setCreating(false)} />}
        </>
      )}
    </main>
  );
}

function MailboxCard({ box, onEdit, onSmtpEdit, onChanged }: { box: Mailbox; onEdit: () => void; onSmtpEdit: () => void; onChanged: () => void }) {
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
        {box.can_edit && <Button variant="secondary" onClick={onSmtpEdit}>发件配置</Button>}
        {box.can_edit && <Button variant="secondary" disabled={!box.credentials_configured || test.isPending} onClick={() => test.mutate()}>{test.isPending ? "测试中…" : "测试连接"}</Button>}
        {box.can_pull && <MailboxPull mailbox={box} selected />}
        <a className="text-sm underline" href={box.feishu_url} target="_blank" rel="noopener noreferrer">查看飞书记录</a>
      </div>
      {test.data && <p role="status" className={`mt-3 text-sm ${test.data.ok ? "text-green-800" : "text-red-800"}`}>{test.data.message}</p>}
      {test.isError && <p role="alert" className={`${ERROR} mt-3`}>{test.error instanceof ApiError ? test.error.message : "连接测试失败"}</p>}
    </section>
  );
}

function SmtpEditor({ mailbox, onClose }: { mailbox: Mailbox; onClose: () => void }) {
  const configuration = useQuery({
    queryKey: [...KEY, mailbox.id, "smtp"],
    queryFn: ({ signal }) => fetchJSON<SmtpConfiguration>(`${API}/mailboxes/${mailbox.id}/smtp`, { signal }),
    retry: false,
    gcTime: 0,
  });
  if (configuration.data) return <SmtpForm mailbox={mailbox} configuration={configuration.data} onClose={onClose} />;

  return (
    <Modal open title="配置发件邮箱" description={mailbox.email} width={640} onClose={onClose} footer={
      <Button variant="secondary" onClick={onClose}>关闭</Button>
    }>
      {configuration.isError ? <div className="space-y-3">
        <p role="alert" className={ERROR}>{configuration.error instanceof ApiError ? configuration.error.message : "发件配置读取失败"}</p>
        <Button variant="secondary" disabled={configuration.isFetching} onClick={() => void configuration.refetch()}>重新读取</Button>
      </div> : <p role="status" className="text-sm text-[var(--color-text-secondary)]">正在读取发件配置…</p>}
    </Modal>
  );
}

function SmtpForm({ mailbox, configuration, onClose }: { mailbox: Mailbox; configuration: SmtpConfiguration; onClose: () => void }) {
  const [form, setForm] = useState<SmtpSettings>({
    smtp_host: configuration.smtp_host, smtp_port: configuration.smtp_port, encryption: configuration.encryption,
    username: configuration.username, from_email: mailbox.email, from_name: configuration.from_name,
  });
  const [password, setPassword] = useState("");
  const [saved, setSaved] = useState(configuration);
  const [notice, setNotice] = useState("");
  const test = useMutation({
    mutationFn: () => fetchJSON<{ ok: boolean; message: string }>(`${API}/mailboxes/${mailbox.id}/smtp/test`, { method: "POST" }),
    retry: false,
    networkMode: "always",
  });
  const save = useMutation({
    mutationFn: () => fetchJSON<SmtpConfiguration>(`${API}/mailboxes/${mailbox.id}/smtp`, {
      method: "PUT", body: JSON.stringify({ ...form, password }),
    }),
    retry: false,
    networkMode: "always",
    onSuccess: (data) => {
      setSaved(data);
      setPassword("");
      setNotice("发件配置已保存到飞书，可测试已保存的连接。");
      test.reset();
    },
  });
  const pending = save.isPending || test.isPending;
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!pending) { setNotice(""); save.mutate(); }
  }

  return (
    <Modal open title="配置发件邮箱" description={mailbox.email} width={640} onClose={() => { if (!pending) onClose(); }} footer={<>
      <Button variant="secondary" disabled={pending} onClick={onClose}>关闭</Button>
      <Button type="submit" form="feishu-smtp-settings" disabled={pending}>{save.isPending ? "保存中…" : "保存发件配置"}</Button>
    </>}>
      <form id="feishu-smtp-settings" className="space-y-4" onSubmit={submit}>
        <p className="text-sm text-[var(--color-text-secondary)]">面试邀请与 Offer 邮件使用此邮箱发出，发件地址对应本人已关联的招聘邮箱。</p>
        <Input name="smtp-from-email" label="发件邮箱" type="email" value={form.from_email} readOnly />
        <div className="grid gap-3 sm:grid-cols-2">
          <Input name="smtp-host" label="SMTP 主机" value={form.smtp_host} required disabled={pending} onChange={(event) => setForm({ ...form, smtp_host: event.target.value })} />
          <Input name="smtp-port" label="SMTP 端口" type="number" min={1} max={65535} value={form.smtp_port} required disabled={pending} onChange={(event) => setForm({ ...form, smtp_port: Number(event.target.value) })} />
        </div>
        <label className="flex flex-col gap-1.5 text-sm">SMTP 加密方式
          <select aria-label="SMTP 加密方式" className={SELECT} value={form.encryption} disabled={pending} onChange={(event) => setForm({ ...form, encryption: event.target.value as SmtpSettings["encryption"] })}>
            <option value="ssl">SSL / TLS</option>
            <option value="starttls">STARTTLS</option>
          </select>
        </label>
        <Input name="smtp-username" label="SMTP 登录账号" value={form.username} required disabled={pending} autoComplete="username" onChange={(event) => setForm({ ...form, username: event.target.value })} />
        <Input name="smtp-from-name" label="发件名称" value={form.from_name} disabled={pending} onChange={(event) => setForm({ ...form, from_name: event.target.value })} />
        <Input name="smtp-password" label="SMTP 客户端授权码 / 专用密码" type="password" autoComplete="new-password" value={password} required={!saved.credentials_configured} disabled={pending}
          placeholder={saved.credentials_configured ? "留空保留现有 SMTP 授权码" : "填写邮箱生成的 SMTP 授权码"} onChange={(event) => setPassword(event.target.value)} />
        <p className="text-xs text-[var(--color-text-secondary)]">授权码加密保存。测试仅连接 SMTP 并登录，发送邀请与 Offer 时会使用已保存的配置。</p>
        {saved.configuration_error && <p role="alert" className={ERROR}>{saved.configuration_error}</p>}
        {notice && <p role="status" className="text-sm text-green-800">{notice}</p>}
        {save.isError && <p role="alert" className={ERROR}>{save.error instanceof ApiError ? save.error.message : "发件配置保存失败"}</p>}
        <Button type="button" variant="secondary" disabled={pending || !saved.credentials_configured || !!saved.configuration_error} onClick={() => test.mutate()}>
          {test.isPending ? "测试中…" : "测试已保存配置"}
        </Button>
        {test.data && <p role="status" className={`text-sm ${test.data.ok ? "text-green-800" : "text-red-800"}`}>{test.data.message}</p>}
        {test.isError && <p role="alert" className={ERROR}>{test.error instanceof ApiError ? test.error.message : "SMTP 连接测试失败"}</p>}
      </form>
    </Modal>
  );
}

function MailboxEditor({ mailbox, members, onClose }: { mailbox?: Mailbox; members: Person[]; onClose: () => void }) {
  const cache = useQueryClient();
  const today = new Date();
  const [form, setForm] = useState<Settings>({
    email: mailbox?.email ?? "", imap_host: mailbox?.imap_host ?? "imap.exmail.qq.com", imap_port: mailbox?.imap_port ?? 993,
    sender_allowlist: mailbox?.sender_allowlist || "cv@service.bosszhipin.com", sync_start_date: mailbox?.sync_start_date ?? `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`,
    password: "",
    is_enabled: mailbox?.is_enabled ?? true, automatic: mailbox?.automatic ?? true, interval_seconds: mailbox?.interval_seconds ?? 300,
  });
  const provider = MAILBOX_PROVIDERS.find((item) => item.host === form.imap_host);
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
    <Modal open title={mailbox ? "配置我的邮箱" : "添加我的邮箱"} description="邮箱自动关联当前飞书账号，网站仅展示本人邮箱，由本人维护配置。" width={640} onClose={onClose} footer={<>
      <Button variant="secondary" disabled={save.isPending} onClick={onClose}>取消</Button>
      <Button type="submit" form="feishu-mailbox-settings" disabled={save.isPending}>{save.isPending ? "保存中…" : "保存到飞书"}</Button>
    </>}>
      <form id="feishu-mailbox-settings" className="space-y-4" onSubmit={submit}>
        <label className="flex flex-col gap-1.5 text-sm">邮箱类型
          <select aria-label="邮箱类型" className={SELECT} value={provider?.host ?? "custom"} onChange={(event) => {
            const selected = MAILBOX_PROVIDERS.find((item) => item.host === event.target.value);
            setForm({ ...form, imap_host: selected?.host ?? "", imap_port: 993 });
          }}>
            {MAILBOX_PROVIDERS.map((item) => <option key={item.host} value={item.host}>{item.name}</option>)}
            <option value="custom">其他邮箱 / 手动填写</option>
          </select>
        </label>
        {provider && <div className="rounded-lg bg-[var(--color-bg-subtle)] p-4 text-sm">
          <p>{provider.help}</p>
          <a className="mt-2 inline-flex items-center gap-1 underline" href={provider.url} target="_blank" rel="noopener noreferrer">打开{provider.name}<ExternalLink className="size-3.5" /></a>
        </div>}
        <Input name="mailbox-email" label="邮箱地址" type="email" value={form.email} readOnly={!!mailbox} placeholder="例如 zhangsan@company.com" required onChange={(event) => setForm({ ...form, email: event.target.value })} />
        <p className="text-sm text-[var(--color-text-secondary)]">飞书关联人 {members[0]?.name || "当前登录人"}。新简历会归属到该账号。</p>
        <div className="grid gap-3 sm:grid-cols-2">
          <Input name="imap-host" label="IMAP 主机" value={form.imap_host} required onChange={(event) => setForm({ ...form, imap_host: event.target.value })} />
          <Input name="imap-port" label="IMAP 端口（隐式 TLS）" type="number" min={1} max={65535} value={form.imap_port} required onChange={(event) => setForm({ ...form, imap_port: Number(event.target.value) })} />
        </div>
        <Input name="imap-password" label="客户端授权码 / 专用密码" type="password" autoComplete="new-password" value={form.password} required={!mailbox?.credentials_configured} placeholder={mailbox?.credentials_configured ? "留空保留现有授权码" : "粘贴邮箱设置中生成的授权码"} onChange={(event) => setForm({ ...form, password: event.target.value })} />
        <p className="text-xs text-[var(--color-text-secondary)]">QQ、163 等邮箱需在网页版生成客户端授权码。修改 IMAP 服务器时需要重新填写授权码。</p>
        <Input name="sender-allowlist" label="招聘来信发件人（英文逗号分隔）" value={form.sender_allowlist} required onChange={(event) => setForm({ ...form, sender_allowlist: event.target.value })} />
        <p className="text-xs text-[var(--color-text-secondary)]">BOSS 简历来信默认使用 cv@service.bosszhipin.com。收取其他招聘渠道时，填写该渠道邮件的实际发件地址。</p>
        <Input name="sync-start-date" label="首次拉取起始日期" type="date" value={form.sync_start_date} required onChange={(event) => setForm({ ...form, sync_start_date: event.target.value })} />
        <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={form.is_enabled} onChange={(event) => setForm({ ...form, is_enabled: event.target.checked })} />启用收件</label>
        <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={form.automatic} onChange={(event) => setForm({ ...form, automatic: event.target.checked })} />自动拉取</label>
        <Input name="sync-interval" label="自动拉取间隔（分钟）" type="number" min={1} max={1440} value={form.interval_seconds / 60} required onChange={(event) => setForm({ ...form, interval_seconds: Number(event.target.value) * 60 })} />
        <p className="text-xs text-[var(--color-text-secondary)]">从起始日期当天开始收取 INBOX 中符合发件人条件的简历附件。首次会分批补拉，此后按设置间隔检查新邮件。关闭自动拉取后可手动拉取。</p>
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
