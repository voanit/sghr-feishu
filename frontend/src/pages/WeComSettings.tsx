import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Bot,
  Building2,
  CheckCircle2,
  Loader2,
  MessageSquareText,
  Plus,
  Send,
  Trash2,
  UserRoundCheck,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useConfirm } from "@/components/ui/confirm";
import { ApiError, fetchJSON } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { formatRelative } from "@/lib/format";
import { PERM } from "@/lib/roles";

type WeComConfig = {
  id: string;
  corp_id: string;
  agent_id: string;
  secret_set: boolean;
  is_enabled: boolean;
  last_tested_at: string | null;
  last_status: string | null;
  last_error: string | null;
};

type MyBinding = {
  user_id: string;
  email: string;
  wecom_userid: string | null;
  is_bound: boolean;
};

type InternalGroup = {
  id: string;
  name: string;
  provider: "webhook" | "api_bot";
  webhook_set: boolean;
  description: string | null;
  is_enabled: boolean;
  last_tested_at: string | null;
  last_status: string | null;
  last_error: string | null;
  created_at: string;
};

type TestResult = { ok: boolean; message: string };

type Feedback = TestResult & { scope: "config" | "binding" | "group" };

function errorMessage(error: unknown, fallback: string) {
  return error instanceof ApiError ? error.message : fallback;
}

function StatusLine({
  status,
  testedAt,
  error,
}: {
  status: string | null;
  testedAt: string | null;
  error: string | null;
}) {
  if (!status && !testedAt && !error) return null;
  return (
    <div className="flex flex-wrap items-center gap-2 text-[12px] font-body">
      {status === "ok" && (
        <span className="rounded-md bg-[var(--color-success-soft)] px-2 py-0.5 font-medium text-[var(--color-success)]">
          连通正常
        </span>
      )}
      {status === "error" && (
        <span className="rounded-md bg-[var(--color-danger-soft)] px-2 py-0.5 font-medium text-[var(--color-danger)]">
          连通失败
        </span>
      )}
      {testedAt && (
        <span className="text-[var(--color-text-tertiary)]">
          最近测试 {formatRelative(testedAt)}
        </span>
      )}
      {error && <span className="text-[var(--color-danger)]">{error}</span>}
    </div>
  );
}

export function WeComSettings() {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const { user, hasPermission } = useAuth();
  const canManage = hasPermission(PERM.MANAGE_SETTINGS);

  const { data: binding, isLoading: bindingLoading } = useQuery({
    queryKey: ["wecom-my-binding"],
    queryFn: () => fetchJSON<MyBinding>("/api/wecom/me-binding"),
  });
  const { data: config, isLoading: configLoading } = useQuery({
    queryKey: ["wecom-config"],
    queryFn: () => fetchJSON<WeComConfig | null>("/api/wecom/config"),
    enabled: canManage,
  });
  const { data: groups = [], isLoading: groupsLoading } = useQuery({
    queryKey: ["wecom-groups"],
    queryFn: () => fetchJSON<InternalGroup[]>("/api/wecom/groups"),
  });

  const [wecomUserId, setWecomUserId] = useState("");
  const [corpId, setCorpId] = useState("");
  const [agentId, setAgentId] = useState("");
  const [secret, setSecret] = useState("");
  const [configEnabled, setConfigEnabled] = useState(true);
  const [groupName, setGroupName] = useState("");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [groupDescription, setGroupDescription] = useState("");
  const [feedback, setFeedback] = useState<Feedback | null>(null);

  useEffect(() => {
    if (binding) setWecomUserId(binding.wecom_userid || "");
  }, [binding?.user_id, binding?.wecom_userid]);

  useEffect(() => {
    if (!config) return;
    setCorpId(config.corp_id);
    setAgentId(config.agent_id);
    setConfigEnabled(config.is_enabled);
    setSecret("");
  }, [config?.id]);

  const saveBinding = useMutation({
    mutationFn: () =>
      fetchJSON<MyBinding>("/api/wecom/me-binding", {
        method: "PUT",
        body: JSON.stringify({ wecom_userid: wecomUserId.trim() || null }),
      }),
    onSuccess: (result) => {
      qc.setQueryData(["wecom-my-binding"], result);
      setFeedback({ ok: true, message: "企微成员绑定已保存", scope: "binding" });
    },
    onError: (error: unknown) =>
      setFeedback({
        ok: false,
        message: errorMessage(error, "保存企微成员绑定失败"),
        scope: "binding",
      }),
  });

  const saveConfig = useMutation({
    mutationFn: () =>
      fetchJSON<WeComConfig>("/api/wecom/config", {
        method: "PUT",
        body: JSON.stringify({
          corp_id: corpId.trim(),
          agent_id: agentId.trim(),
          secret: secret.trim() || null,
          is_enabled: configEnabled,
        }),
      }),
    onSuccess: (result) => {
      qc.setQueryData(["wecom-config"], result);
      setSecret("");
      setFeedback({ ok: true, message: "企业微信应用配置已保存", scope: "config" });
    },
    onError: (error: unknown) =>
      setFeedback({
        ok: false,
        message: errorMessage(error, "保存企业微信配置失败"),
        scope: "config",
      }),
  });

  const testConfig = useMutation({
    mutationFn: () =>
      fetchJSON<TestResult>("/api/wecom/config/test", { method: "POST" }),
    onSuccess: (result) => {
      qc.invalidateQueries({ queryKey: ["wecom-config"] });
      setFeedback({ ...result, scope: "config" });
    },
    onError: (error: unknown) =>
      setFeedback({
        ok: false,
        message: errorMessage(error, "测试企业微信配置失败"),
        scope: "config",
      }),
  });

  const deleteConfig = useMutation({
    mutationFn: () => fetchJSON("/api/wecom/config", { method: "DELETE" }),
    onSuccess: () => {
      qc.setQueryData(["wecom-config"], null);
      setCorpId("");
      setAgentId("");
      setSecret("");
      setConfigEnabled(true);
      setFeedback({ ok: true, message: "企业微信应用配置已删除", scope: "config" });
    },
  });

  const createGroup = useMutation({
    mutationFn: () =>
      fetchJSON<InternalGroup>("/api/wecom/groups", {
        method: "POST",
        body: JSON.stringify({
          name: groupName.trim(),
          provider: "webhook",
          webhook_url: webhookUrl.trim(),
          description: groupDescription.trim() || null,
          is_enabled: true,
        }),
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["wecom-groups"] });
      setGroupName("");
      setWebhookUrl("");
      setGroupDescription("");
      setFeedback({ ok: true, message: "内部面试群已添加", scope: "group" });
    },
    onError: (error: unknown) =>
      setFeedback({
        ok: false,
        message: errorMessage(error, "添加内部面试群失败"),
        scope: "group",
      }),
  });

  const updateGroup = useMutation({
    mutationFn: ({ id, isEnabled }: { id: string; isEnabled: boolean }) =>
      fetchJSON<InternalGroup>(`/api/wecom/groups/${id}`, {
        method: "PUT",
        body: JSON.stringify({ is_enabled: isEnabled }),
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["wecom-groups"] }),
    onError: (error: unknown) =>
      setFeedback({
        ok: false,
        message: errorMessage(error, "更新内部面试群失败"),
        scope: "group",
      }),
  });

  const testGroup = useMutation({
    mutationFn: (id: string) =>
      fetchJSON<TestResult>(`/api/wecom/groups/${id}/test`, { method: "POST" }),
    onSuccess: (result) => {
      qc.invalidateQueries({ queryKey: ["wecom-groups"] });
      setFeedback({ ...result, scope: "group" });
    },
    onError: (error: unknown) =>
      setFeedback({
        ok: false,
        message: errorMessage(error, "发送群测试消息失败"),
        scope: "group",
      }),
  });

  const deleteGroup = useMutation({
    mutationFn: (id: string) =>
      fetchJSON(`/api/wecom/groups/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["wecom-groups"] });
      setFeedback({ ok: true, message: "内部面试群已删除", scope: "group" });
    },
  });

  function submitConfig(event: FormEvent) {
    event.preventDefault();
    setFeedback(null);
    if (!corpId.trim() || !agentId.trim()) {
      setFeedback({ ok: false, message: "企业 ID 和应用 ID 不能为空", scope: "config" });
      return;
    }
    if (!config && !secret.trim()) {
      setFeedback({ ok: false, message: "首次创建必须填写应用 Secret", scope: "config" });
      return;
    }
    saveConfig.mutate();
  }

  function submitGroup(event: FormEvent) {
    event.preventDefault();
    setFeedback(null);
    if (!groupName.trim() || !webhookUrl.trim()) {
      setFeedback({ ok: false, message: "群名称和 Webhook 地址不能为空", scope: "group" });
      return;
    }
    createGroup.mutate();
  }

  const FeedbackLine = ({ scope }: { scope: Feedback["scope"] }) =>
    feedback?.scope === scope ? (
      <div
        className={`rounded-lg px-3 py-2 text-[13px] font-body ${
          feedback.ok
            ? "bg-[var(--color-success-soft)] text-[var(--color-success)]"
            : "bg-[var(--color-danger-soft)] text-[var(--color-danger)]"
        }`}
      >
        {feedback.message}
      </div>
    ) : null;

  return (
    <main className="mx-auto flex w-full max-w-[1200px] flex-col gap-6 p-8">
      <div className="flex flex-col gap-1.5">
        <h2 className="font-heading text-2xl font-semibold text-[var(--color-text-primary)]">
          企业微信协作
        </h2>
        <p className="font-body text-sm text-[var(--color-text-secondary)]">
          面向企业内部面试官的群消息、面试日程和 Offer 协作配置
        </p>
      </div>

      <div className="rounded-xl border border-[var(--color-border-subtle)] bg-[var(--color-bg-subtle)] px-4 py-3 text-[13px] text-[var(--color-text-secondary)]">
        候选人不会成为企业微信联系人、群成员或日程参与人。企微侧只通知内部面试官，并携带候选人摘要和关联简历。
      </div>

      <section className="rounded-2xl border border-[var(--color-border-subtle)] bg-white p-6">
        <div className="mb-4 flex items-start gap-3">
          <UserRoundCheck className="mt-0.5 h-5 w-5 text-[var(--color-accent)]" />
          <div>
            <h3 className="font-heading text-base font-semibold">我的企微成员绑定</h3>
            <p className="mt-1 text-[12px] text-[var(--color-text-tertiary)]">
              用于创建内部日程和在群消息中识别当前操作人。账号来自企业微信通讯录成员账号。
            </p>
          </div>
        </div>
        {bindingLoading ? (
          <p className="text-sm text-[var(--color-text-tertiary)]">加载中…</p>
        ) : (
          <div className="flex items-end gap-3">
            <Input
              label={`系统账号：${binding?.email || user?.email || "-"}`}
              value={wecomUserId}
              onChange={(event) => setWecomUserId(event.target.value)}
              placeholder="填写企业微信成员账号"
            />
            <Button
              type="button"
              onClick={() => {
                setFeedback(null);
                saveBinding.mutate();
              }}
              disabled={saveBinding.isPending}
              className="shrink-0"
            >
              {saveBinding.isPending && <Loader2 className="h-4 w-4 animate-spin" />}
              保存绑定
            </Button>
          </div>
        )}
        <div className="mt-3">
          <FeedbackLine scope="binding" />
        </div>
      </section>

      {canManage && (
        <section className="rounded-2xl border border-[var(--color-border-subtle)] bg-white p-6">
          <div className="mb-4 flex items-start gap-3">
            <Building2 className="mt-0.5 h-5 w-5 text-[var(--color-accent)]" />
            <div>
              <h3 className="font-heading text-base font-semibold">企业微信自建应用</h3>
              <p className="mt-1 text-[12px] text-[var(--color-text-tertiary)]">
                用于后续创建内部面试日程和发送企业微信邮箱 Offer。应用 Secret 加密保存且不会回显。
              </p>
            </div>
          </div>
          {configLoading ? (
            <p className="text-sm text-[var(--color-text-tertiary)]">加载中…</p>
          ) : (
            <form className="flex flex-col gap-4" onSubmit={submitConfig}>
              {config && (
                <StatusLine
                  status={config.last_status}
                  testedAt={config.last_tested_at}
                  error={config.last_error}
                />
              )}
              <div className="grid grid-cols-2 gap-3">
                <Input
                  label="企业 ID"
                  value={corpId}
                  onChange={(event) => setCorpId(event.target.value)}
                  placeholder="wwxxxxxxxxxxxxxxxx"
                  required
                />
                <Input
                  label="应用 ID"
                  value={agentId}
                  onChange={(event) => setAgentId(event.target.value)}
                  placeholder="企业微信应用 AgentId"
                  required
                />
              </div>
              <Input
                label={config ? "应用 Secret（留空则不变）" : "应用 Secret"}
                type="password"
                value={secret}
                onChange={(event) => setSecret(event.target.value)}
                placeholder={config?.secret_set ? "已配置，留空保持不变" : "企业微信自建应用 Secret"}
                autoComplete="new-password"
              />
              <label className="flex cursor-pointer items-center gap-2">
                <input
                  type="checkbox"
                  checked={configEnabled}
                  onChange={(event) => setConfigEnabled(event.target.checked)}
                  className="h-3.5 w-3.5 rounded border-[var(--color-border-subtle)]"
                />
                <span className="text-[13px] text-[var(--color-text-secondary)]">启用企业微信应用</span>
              </label>
              <FeedbackLine scope="config" />
              <div className="flex items-center justify-between border-t border-[var(--color-border-subtle)] pt-4">
                {config ? (
                  <button
                    type="button"
                    className="flex items-center gap-1.5 text-[12px] text-[var(--color-text-tertiary)] hover:text-[var(--color-danger)]"
                    onClick={async () => {
                      if (
                        await confirm({
                          title: "删除企业微信应用配置?",
                          description: "删除后将无法创建企微日程或通过企微邮箱发送 Offer，内部群 Webhook 配置不受影响。",
                          tone: "danger",
                          confirmLabel: "删除",
                        })
                      )
                        deleteConfig.mutate();
                    }}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    删除配置
                  </button>
                ) : (
                  <span />
                )}
                <div className="flex items-center gap-2">
                  {config && (
                    <Button
                      type="button"
                      variant="secondary"
                      onClick={() => {
                        setFeedback(null);
                        testConfig.mutate();
                      }}
                      disabled={testConfig.isPending}
                    >
                      {testConfig.isPending ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      ) : (
                        <Bot className="h-4 w-4" />
                      )}
                      测试连接
                    </Button>
                  )}
                  <Button type="submit" disabled={saveConfig.isPending}>
                    <CheckCircle2 className="h-4 w-4" />
                    {saveConfig.isPending ? "保存中…" : "保存配置"}
                  </Button>
                </div>
              </div>
            </form>
          )}
        </section>
      )}

      <section className="rounded-2xl border border-[var(--color-border-subtle)] bg-white p-6">
        <div className="mb-4 flex items-start gap-3">
          <MessageSquareText className="mt-0.5 h-5 w-5 text-[var(--color-accent)]" />
          <div>
            <h3 className="font-heading text-base font-semibold">内部面试群</h3>
            <p className="mt-1 text-[12px] text-[var(--color-text-tertiary)]">
              HR 发简历时从启用的内部群中选择。当前支持手工登记群机器人 Webhook。
            </p>
          </div>
        </div>

        {canManage && (
          <form
            onSubmit={submitGroup}
            className="mb-5 flex flex-col gap-3 rounded-xl bg-[var(--color-bg-subtle)] p-4"
          >
            <div className="grid grid-cols-2 gap-3">
              <Input
                label="群名称"
                value={groupName}
                onChange={(event) => setGroupName(event.target.value)}
                placeholder="例如：技术面试官群"
                required
              />
              <Input
                label="群机器人 Webhook"
                type="password"
                value={webhookUrl}
                onChange={(event) => setWebhookUrl(event.target.value)}
                placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."
                required
                autoComplete="new-password"
              />
            </div>
            <Input
              label="说明（可选）"
              value={groupDescription}
              onChange={(event) => setGroupDescription(event.target.value)}
              placeholder="适用岗位、面试轮次或面试官范围"
            />
            <div className="flex justify-end">
              <Button type="submit" disabled={createGroup.isPending}>
                {createGroup.isPending ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <Plus className="h-4 w-4" />
                )}
                添加内部群
              </Button>
            </div>
          </form>
        )}

        <FeedbackLine scope="group" />

        {groupsLoading ? (
          <p className="mt-4 text-sm text-[var(--color-text-tertiary)]">加载中…</p>
        ) : groups.length === 0 ? (
          <div className="mt-4 rounded-xl border border-dashed border-[var(--color-border-subtle)] py-8 text-center text-sm text-[var(--color-text-tertiary)]">
            尚未登记内部面试群
          </div>
        ) : (
          <div className="mt-4 flex flex-col divide-y divide-[var(--color-border-subtle)]">
            {groups.map((group) => (
              <div key={group.id} className="flex items-center gap-4 py-4 first:pt-0 last:pb-0">
                <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[var(--color-bg-subtle)]">
                  <MessageSquareText className="h-4 w-4" />
                </div>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-sm font-semibold text-[var(--color-text-primary)]">
                      {group.name}
                    </span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] ${
                        group.is_enabled
                          ? "bg-[var(--color-success-soft)] text-[var(--color-success)]"
                          : "bg-[var(--color-bg-subtle)] text-[var(--color-text-tertiary)]"
                      }`}
                    >
                      {group.is_enabled ? "已启用" : "已停用"}
                    </span>
                  </div>
                  <p className="mt-1 truncate text-[11px] text-[var(--color-text-tertiary)]">
                    {group.description || "未填写说明"} · {group.webhook_set ? "Webhook 已配置" : "Webhook 未配置"}
                  </p>
                  <div className="mt-1">
                    <StatusLine
                      status={group.last_status}
                      testedAt={group.last_tested_at}
                      error={group.last_error}
                    />
                  </div>
                </div>
                {canManage && (
                  <div className="flex shrink-0 items-center gap-2">
                    <Button
                      type="button"
                      variant="secondary"
                      onClick={() => updateGroup.mutate({ id: group.id, isEnabled: !group.is_enabled })}
                      disabled={updateGroup.isPending}
                    >
                      {group.is_enabled ? "停用" : "启用"}
                    </Button>
                    <Button
                      type="button"
                      variant="secondary"
                      onClick={() => testGroup.mutate(group.id)}
                      disabled={testGroup.isPending}
                    >
                      {testGroup.isPending ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      ) : (
                        <Send className="h-4 w-4" />
                      )}
                      测试群
                    </Button>
                    <button
                      type="button"
                      className="p-2 text-[var(--color-text-tertiary)] hover:text-[var(--color-danger)]"
                      aria-label={`删除${group.name}`}
                      onClick={async () => {
                        if (
                          await confirm({
                            title: `删除内部群“${group.name}”?`,
                            description: "删除后 HR 将不能再选择该群发送简历，历史发送记录会保留。",
                            tone: "danger",
                            confirmLabel: "删除",
                          })
                        )
                          deleteGroup.mutate(group.id);
                      }}
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </section>
    </main>
  );
}
