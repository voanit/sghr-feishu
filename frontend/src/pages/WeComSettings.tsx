import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Bot,
  Copy,
  Eye,
  EyeOff,
  KeyRound,
  Loader2,
  MessageSquareText,
  Plus,
  Send,
  Trash2,
  UserRoundCheck,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useConfirm } from "@/components/ui/confirm";
import { ApiError, fetchJSON } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { formatRelative } from "@/lib/format";
import { PERM } from "@/lib/roles";

type McpToken = {
  id: string;
  name: string;
  last_used_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
  created_at: string;
};

type McpTokenCreated = McpToken & { token: string };
type McpTokenSecret = { token: string };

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

type Feedback = TestResult & { scope: "token" | "binding" | "group" };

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
  const mcpEndpoint = `${window.location.origin}/api/mcp/`;

  const { data: binding, isLoading: bindingLoading } = useQuery({
    queryKey: ["wecom-my-binding"],
    queryFn: () => fetchJSON<MyBinding>("/api/wecom/me-binding"),
  });
  const { data: mcpTokens = [], isLoading: mcpTokensLoading } = useQuery({
    queryKey: ["mcp-tokens"],
    queryFn: () => fetchJSON<McpToken[]>("/api/mcp-tokens"),
  });
  const { data: groups = [], isLoading: groupsLoading } = useQuery({
    queryKey: ["wecom-groups"],
    queryFn: () => fetchJSON<InternalGroup[]>("/api/wecom/groups"),
  });

  const [wecomUserId, setWecomUserId] = useState("");
  const [tokenName, setTokenName] = useState("WorkBuddy");
  const [createdToken, setCreatedToken] = useState<string | null>(null);
  const [visibleToken, setVisibleToken] = useState<{ id: string; token: string } | null>(null);
  const [revealingTokenId, setRevealingTokenId] = useState<string | null>(null);
  const [tokenCopied, setTokenCopied] = useState(false);
  const [mcpEndpointCopied, setMcpEndpointCopied] = useState(false);
  const [groupName, setGroupName] = useState("");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [groupDescription, setGroupDescription] = useState("");
  const [feedback, setFeedback] = useState<Feedback | null>(null);

  useEffect(() => {
    if (binding) setWecomUserId(binding.wecom_userid || "");
  }, [binding]);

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

  const createMcpToken = useMutation({
    mutationFn: () =>
      fetchJSON<McpTokenCreated>("/api/mcp-tokens", {
        method: "POST",
        body: JSON.stringify({
          name: tokenName.trim(),
          expires_at: null,
        }),
      }),
    onSuccess: (result) => {
      setCreatedToken(result.token);
      setTokenCopied(false);
      qc.invalidateQueries({ queryKey: ["mcp-tokens"] });
      setFeedback({ ok: true, message: "个人令牌已生成，请立即复制", scope: "token" });
    },
    onError: (error: unknown) =>
      setFeedback({
        ok: false,
        message: errorMessage(error, "生成个人令牌失败"),
        scope: "token",
      }),
  });

  const deleteMcpToken = useMutation({
    mutationFn: (id: string) =>
      fetchJSON(`/api/mcp-tokens/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      setVisibleToken(null);
      qc.invalidateQueries({ queryKey: ["mcp-tokens"] });
      setFeedback({ ok: true, message: "个人令牌已删除", scope: "token" });
    },
    onError: (error: unknown) =>
      setFeedback({
        ok: false,
        message: errorMessage(error, "删除个人令牌失败"),
        scope: "token",
      }),
  });

  async function revealMcpToken(id: string) {
    setRevealingTokenId(id);
    try {
      // 明文只留在当前组件，不进入 React Query 的 mutation 缓存。
      const result = await fetchJSON<McpTokenSecret>(
        `/api/mcp-tokens/${id}/secret`,
        { cache: "no-store" },
      );
      setVisibleToken({ id, token: result.token });
      setTokenCopied(false);
      setFeedback(null);
    } catch (error) {
      setFeedback({
        ok: false,
        message: errorMessage(error, "查看个人令牌失败"),
        scope: "token",
      });
    } finally {
      setRevealingTokenId(null);
    }
  }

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

  async function copyValue(
    value: string,
    successMessage: string,
    failureMessage: string,
    onCopied?: () => void,
  ) {
    try {
      let copied = true;
      if (window.isSecureContext && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
      } else {
        const textarea = document.createElement("textarea");
        textarea.value = value;
        textarea.style.position = "fixed";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        try {
          copied = document.execCommand("copy");
        } finally {
          textarea.remove();
        }
      }
      if (!copied) throw new Error("clipboard unavailable");
      onCopied?.();
      setFeedback({ ok: true, message: successMessage, scope: "token" });
    } catch {
      setFeedback({ ok: false, message: failureMessage, scope: "token" });
    }
  }

  return (
    <main className="mx-auto flex w-full max-w-[1200px] flex-col gap-6 p-8">
      <div className="flex flex-col gap-1.5">
        <h2 className="font-heading text-2xl font-semibold text-[var(--color-text-primary)]">
          企业微信协作
        </h2>
        <p className="font-body text-sm text-[var(--color-text-secondary)]">
          通过 WorkBuddy 创建个人面试日程，并保留内部群通知协作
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

      <section className="rounded-2xl border border-[var(--color-border-subtle)] bg-white p-6">
        <div className="mb-4 flex items-start gap-3">
          <Bot className="mt-0.5 h-5 w-5 text-[var(--color-accent)]" />
          <div>
            <h3 className="font-heading text-base font-semibold">WorkBuddy 个人接入</h3>
          </div>
        </div>

        <div className="mb-5 space-y-2 border-l-2 border-[var(--color-accent)] pl-3 text-[12px] text-[var(--color-text-secondary)]">
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
            <p className="min-w-0">
              MCP 地址：
              <code className="ml-1 break-all text-[var(--color-text-primary)]">{mcpEndpoint}</code>
            </p>
            <Button
              type="button"
              variant="secondary"
              className="shrink-0 self-start px-3 py-1.5 text-xs sm:self-auto"
              onClick={() =>
                void copyValue(
                  mcpEndpoint,
                  "MCP 地址已复制",
                  "复制失败，请手动复制 MCP 地址",
                  () => setMcpEndpointCopied(true),
                )
              }
              title="复制 MCP 地址"
            >
              <Copy className="h-3.5 w-3.5" />
              {mcpEndpointCopied ? "已复制地址" : "复制地址"}
            </Button>
          </div>
          <p>
            认证请求头：
            <code className="mx-1 text-[var(--color-text-primary)]">
              Authorization: Bearer &lt;个人令牌&gt;
            </code>
            ，Bearer 后必须保留一个空格。
          </p>
          <p>WorkBuddy 调用无需登录拾光 HR。</p>
          <p>生成、查看和删除令牌仍需登录本设置页。</p>
          {window.location.protocol === "http:" && (
            <p className="font-medium text-[var(--color-warning-text)]">
              HTTP 仅用于临时联调，正式使用请配置 HTTPS。
            </p>
          )}
        </div>

        <ol className="mb-5 space-y-3 border-l-2 border-[var(--color-border-subtle)] pl-4 text-[13px] text-[var(--color-text-secondary)]">
          <li>
            <span className="font-medium text-[var(--color-text-primary)]">1. 在 WorkBuddy 连接 MCP</span>
            <p className="mt-1">打开 WorkBuddy 的“设置 → MCP/工具连接”，新建连接后粘贴上面的 MCP 地址。</p>
          </li>
          <li>
            <span className="font-medium text-[var(--color-text-primary)]">2. 填写个人令牌</span>
            <p className="mt-1">
              使用 Bearer 令牌输入框时粘贴原始令牌；手写 headers 时，Authorization 的值必须填写为
              <code className="mx-1 text-[var(--color-text-primary)]">Bearer &lt;个人令牌&gt;</code>
              。
            </p>
          </li>
          <li>
            <span className="font-medium text-[var(--color-text-primary)]">3. 打开工作台</span>
            <p className="mt-1">
              在 WorkBuddy 专家中心搜索并启用“拾光HR个人工作台”，然后发送“打开拾光HR工作台”。
            </p>
          </li>
        </ol>

        <div className="flex items-end gap-3">
          <Input
            label="令牌名称"
            value={tokenName}
            onChange={(event) => setTokenName(event.target.value)}
            placeholder="例如：我的 WorkBuddy"
            maxLength={64}
          />
          <Button
            type="button"
            onClick={() => {
              setFeedback(null);
              setCreatedToken(null);
              setVisibleToken(null);
              setTokenCopied(false);
              createMcpToken.mutate();
            }}
            disabled={!tokenName.trim() || createMcpToken.isPending}
            className="shrink-0"
          >
            {createMcpToken.isPending ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <KeyRound className="h-4 w-4" />
            )}
            生成令牌
          </Button>
        </div>

        {createdToken && (
          <div className="mt-4 border-y border-[var(--color-border-subtle)] py-4">
            <div className="mb-2 flex items-center justify-between gap-3">
              <span className="text-[12px] font-medium text-[var(--color-warning-text)]">
                可立即复制到 WorkBuddy，也可稍后在下方重新查看
              </span>
              <button
                type="button"
                onClick={() => setCreatedToken(null)}
                className="p-1 text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)]"
                aria-label="关闭令牌明文"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex items-center gap-2">
              <code className="min-w-0 flex-1 select-all overflow-x-auto rounded-md bg-[var(--color-bg-subtle)] px-3 py-2 text-[12px] text-[var(--color-text-primary)]">
                {createdToken}
              </code>
              <Button
                type="button"
                variant="secondary"
                onClick={() =>
                  void copyValue(
                    createdToken,
                    "个人令牌已复制",
                    "复制失败，请手动复制令牌",
                    () => setTokenCopied(true),
                  )
                }
                title="复制个人令牌"
              >
                <Copy className="h-4 w-4" />
                {tokenCopied ? "已复制" : "复制"}
              </Button>
            </div>
          </div>
        )}

        <div className="mt-3">
          <FeedbackLine scope="token" />
        </div>

        {mcpTokensLoading ? (
          <p className="mt-4 text-sm text-[var(--color-text-tertiary)]">加载中…</p>
        ) : mcpTokens.length === 0 ? (
          <p className="mt-4 text-sm text-[var(--color-text-tertiary)]">尚未生成个人令牌</p>
        ) : (
          <div className="mt-4 flex flex-col divide-y divide-[var(--color-border-subtle)]">
            {mcpTokens.map((token) => {
              const isVisible = visibleToken?.id === token.id;
              const isRevealing = revealingTokenId === token.id;
              return (
                <div key={token.id} className="py-3 first:pt-0 last:pb-0">
                  <div className="flex items-center gap-4">
                    <KeyRound className="h-4 w-4 shrink-0 text-[var(--color-text-tertiary)]" />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="truncate text-sm font-medium text-[var(--color-text-primary)]">
                          {token.name}
                        </span>
                        <span className={`rounded px-1.5 py-0.5 text-[10px] ${token.revoked_at ? "bg-[var(--color-bg-subtle)] text-[var(--color-text-tertiary)]" : "bg-[var(--color-success-soft)] text-[var(--color-success)]"}`}>
                          {token.revoked_at ? "已撤销" : "有效"}
                        </span>
                      </div>
                      <p className="mt-1 text-[12px] text-[var(--color-text-tertiary)]">
                        创建于 {formatRelative(token.created_at)} · {token.last_used_at ? `最近使用 ${formatRelative(token.last_used_at)}` : "尚未使用"}
                      </p>
                    </div>
                    {!token.revoked_at && (
                      <button
                        type="button"
                        className="p-2 text-[var(--color-text-tertiary)] hover:text-[var(--color-accent)]"
                        aria-label={`${isVisible ? "收起" : "查看"}${token.name}`}
                        title={isVisible ? "收起个人令牌" : "查看个人令牌"}
                        onClick={() => {
                          setFeedback(null);
                          if (isVisible) setVisibleToken(null);
                          else void revealMcpToken(token.id);
                        }}
                        disabled={revealingTokenId !== null || deleteMcpToken.isPending}
                      >
                        {isRevealing ? (
                          <Loader2 className="h-4 w-4 animate-spin" />
                        ) : isVisible ? (
                          <EyeOff className="h-4 w-4" />
                        ) : (
                          <Eye className="h-4 w-4" />
                        )}
                      </button>
                    )}
                    <button
                      type="button"
                      className="p-2 text-[var(--color-text-tertiary)] hover:text-[var(--color-danger)]"
                      aria-label={`删除${token.name}`}
                      title="删除个人令牌"
                      disabled={revealingTokenId !== null || deleteMcpToken.isPending}
                      onClick={async () => {
                        if (
                          await confirm({
                            title: `删除个人令牌“${token.name}”?`,
                            description: "删除后 WorkBuddy 将立即无法使用该令牌，且记录无法恢复。",
                            tone: "danger",
                            confirmLabel: "删除",
                          })
                        )
                          deleteMcpToken.mutate(token.id);
                      }}
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  </div>
                  {isVisible && (
                    <div className="ml-8 mt-3 flex flex-col items-stretch gap-2 sm:flex-row sm:items-center">
                      <code className="min-w-0 flex-1 select-all overflow-x-auto rounded-md bg-[var(--color-bg-subtle)] px-3 py-2 text-[12px] text-[var(--color-text-primary)]">
                        {visibleToken.token}
                      </code>
                      <Button
                        type="button"
                        variant="secondary"
                        onClick={() =>
                          void copyValue(
                            visibleToken.token,
                            "个人令牌已复制",
                            "复制失败，请手动复制令牌",
                            () => setTokenCopied(true),
                          )
                        }
                        title="复制个人令牌"
                      >
                        <Copy className="h-4 w-4" />
                        {tokenCopied ? "已复制" : "复制"}
                      </Button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>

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
            <p className="text-[12px] text-[var(--color-text-tertiary)]">
              只填写群内机器人生成的 Webhook API 地址，例如
              <code className="mx-1 text-[var(--color-text-primary)]">
                https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...
              </code>
              ，不要填写企业微信管理后台的机器人配置链接。
            </p>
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
                  <p className="mt-1 truncate text-[12px] text-[var(--color-text-tertiary)]">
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
