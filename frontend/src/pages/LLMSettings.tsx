import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CheckCircle2,
  HelpCircle,
  Loader2,
  Plug,
  Plus,
  Trash2,
  Zap,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { Empty } from "@/components/ui/empty";
import { useConfirm } from "@/components/ui/confirm";
import { ApiError, fetchJSON } from "@/lib/api";
import { formatRelative } from "@/lib/format";

type Provider = {
  id: string;
  name: string;
  base_url: string | null;
  api_key_masked: string;
  model: string;
  is_active: boolean;
  created_at: string;
  updated_at: string;
};

// 常见厂商的快速填充模板;点了之后帮用户预填 base_url + model,纯 UI 助手,不入库。
// 用户也可以完全跳过,直接手填三个字段。
type Preset = {
  label: string;
  baseUrl: string;
  model: string;
};

const PRESETS: Preset[] = [
  { label: "OpenAI", baseUrl: "https://api.openai.com/v1", model: "openai/gpt-4o-mini" },
  {
    label: "DeepSeek",
    baseUrl: "https://api.deepseek.com",
    model: "deepseek/deepseek-chat",
  },
  {
    label: "通义千问",
    baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    model: "openai/qwen-plus",
  },
  {
    label: "Azure OpenAI",
    baseUrl: "https://<your-resource>.openai.azure.com",
    model: "azure/<deployment-name>",
  },
  {
    label: "本地 vLLM",
    baseUrl: "http://localhost:8000/v1",
    model: "openai/Qwen2.5-7B",
  },
];

// 飞书工作台直接使用 OpenAI 兼容协议，模型名按服务方配置原样传递。
const SHARED_PRESETS: Preset[] = [
  { label: "OpenAI", baseUrl: "https://api.openai.com/v1", model: "gpt-4o-mini" },
  { label: "DeepSeek", baseUrl: "https://api.deepseek.com/v1", model: "deepseek-chat" },
  { label: "通义千问", baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-plus" },
];

export function LLMSettings({ apiPrefix = "/api/llm", shared = false }: { apiPrefix?: string; shared?: boolean }) {
  const [editing, setEditing] = useState<Provider | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const providersPath = `${apiPrefix}/providers`;
  const { data, isLoading, isError, error, refetch, isFetching } = useQuery({
    // 旧站 Provider 按账号保存，飞书工作台使用独立的全站配置，两边不共用列表缓存。
    queryKey: ["llm-providers", providersPath],
    queryFn: ({ signal }) => fetchJSON<Provider[]>(providersPath, { signal }),
    retry: (count, error) => count === 0 && !(error instanceof ApiError && error.status < 500),
  });

  return (
    <main className="p-4 sm:p-8 flex flex-col gap-6 max-w-7xl mx-auto w-full">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex flex-col gap-1.5">
          <h2 className="font-heading font-semibold text-2xl text-[var(--color-text-primary)]">
            LLM 配置
          </h2>
          <p className="text-sm text-[var(--color-text-secondary)] font-body">
            {shared ? "配置保存在飞书多维表格，激活后供招聘工作台共用。" : "管理你的大模型 endpoint · API key · 每位登录用户独立生效"}
          </p>
        </div>
        <Button type="button" disabled={isLoading || isError} onClick={() => setShowCreate(true)}>
          <Plus className="w-4 h-4" />
          添加 Provider
        </Button>
      </div>

      {shared && data && data.length > 0 && !data.some((provider) => provider.is_active) && (
        <p role="status" className="rounded-lg bg-[var(--color-warning-soft)] px-4 py-3 text-sm text-[var(--color-warning-text)]">
          请选择一个 Provider 并激活，作为网站默认模型。
        </p>
      )}

      <div className="bg-white border border-[var(--color-border-subtle)] rounded-2xl overflow-hidden">
        {isLoading ? (
          <div className="p-12 text-center text-sm text-[var(--color-text-tertiary)] font-body">
            加载中…
          </div>
        ) : isError ? (
          <div className="space-y-3 p-6 text-sm">
            <p role="alert" className="text-red-800">
              {error instanceof ApiError ? error.message : "LLM 配置加载失败，请重试。"}
            </p>
            <Button type="button" variant="secondary" disabled={isFetching} onClick={() => void refetch()}>重试</Button>
          </div>
        ) : !data || data.length === 0 ? (
          <Empty
            icon={Plug}
            title="还没有 LLM Provider"
            description={shared ? "添加并激活一个 Provider 后，飞书招聘工作台的 AI 功能会使用该配置。" : "添加并激活个人 Provider 后，AI 功能会使用你的配置；未配置时会明确提示。"}
            action={
              <Button onClick={() => setShowCreate(true)}>
                添加 Provider
              </Button>
            }
          />
        ) : (
          data.map((p, i) => (
            <ProviderRow
              key={p.id}
              provider={p}
              providersPath={providersPath}
              isLast={i === data.length - 1}
              onEdit={() => setEditing(p)}
            />
          ))
        )}
      </div>

      <ProviderModal
        open={showCreate || !!editing}
        provider={editing}
        providersPath={providersPath}
        shared={shared}
        onClose={() => {
          setShowCreate(false);
          setEditing(null);
        }}
      />
    </main>
  );
}

function ProviderRow({
  provider,
  providersPath,
  isLast,
  onEdit,
}: {
  provider: Provider;
  providersPath: string;
  isLast: boolean;
  onEdit: () => void;
}) {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const providerPath = `${providersPath}/${encodeURIComponent(provider.id)}`;
  const [actionError, setActionError] = useState<string | null>(null);
  const [testing, setTesting] = useState<{
    ok: boolean;
    message: string;
  } | null>(null);

  const test = useMutation({
    mutationFn: () =>
      fetchJSON<{ ok: boolean; message: string; sample: string | null }>(
        `${providerPath}/test`,
        { method: "POST" },
      ),
    onSuccess: (res) => setTesting({ ok: res.ok, message: res.message }),
    onError: (e: unknown) =>
      setTesting({
        ok: false,
        message: e instanceof ApiError ? e.message : "测试失败",
      }),
  });
  const activate = useMutation({
    mutationFn: () =>
      fetchJSON(`${providerPath}/activate`, {
        method: "POST",
      }),
    onMutate: () => setActionError(null),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["llm-providers", providersPath] }),
    onError: (e) => setActionError(e instanceof ApiError ? e.message : "未能确认激活，请刷新后核对。"),
  });
  const del = useMutation({
    mutationFn: () => fetchJSON(providerPath, { method: "DELETE" }),
    onMutate: () => setActionError(null),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["llm-providers", providersPath] }),
    onError: (e) => setActionError(e instanceof ApiError ? e.message : "未能确认删除，请刷新后核对。"),
  });

  return (
    <div
      className={`flex flex-wrap items-center gap-4 px-4 py-4 sm:px-6 ${
        isLast ? "" : "border-b border-[var(--color-border-row)]"
      }`}
    >
      <div className="w-9 h-9 rounded-full bg-[var(--color-bg-subtle)] flex items-center justify-center shrink-0">
        <Zap
          className={`w-4 h-4 ${
            provider.is_active
              ? "text-[var(--color-success)]"
              : "text-[var(--color-text-tertiary)]"
          }`}
        />
      </div>
      <div className="flex flex-col gap-1 flex-1 min-w-0">
        <div className="flex items-center gap-2.5">
          <span className="font-medium text-sm text-[var(--color-text-primary)] font-body truncate">
            {provider.name}
          </span>
          {provider.is_active && (
            <span className="px-2 py-0.5 rounded-md bg-[var(--color-success-soft)] text-[var(--color-success)] text-[12px] font-medium font-body">
              已激活
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 text-[12px] text-[var(--color-text-secondary)] font-mono">
          <span>{provider.model}</span>
          <span>·</span>
          <span>{provider.api_key_masked}</span>
          {provider.base_url && (
            <>
              <span>·</span>
              <span className="truncate max-w-[260px]">
                {provider.base_url}
              </span>
            </>
          )}
        </div>
        {testing && (
          <div
            className={`text-[12px] font-body mt-1 ${
              testing.ok
                ? "text-[var(--color-success)]"
                : "text-[var(--color-danger)]"
            }`}
          >
            {testing.ok ? "✓ " : "✗ "}
            {testing.message}
          </div>
        )}
        {actionError && <div role="alert" className="mt-1 text-xs text-red-800">{actionError}</div>}
      </div>
      <div className="flex items-center gap-2 shrink-0">
        <button
          onClick={() => {
            setTesting(null);
            test.mutate();
          }}
          disabled={test.isPending}
          className="px-3 py-1.5 rounded-md text-[12px] font-medium font-body text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-muted)] transition-colors disabled:opacity-50"
        >
          {test.isPending ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin inline" />
          ) : (
            "测试"
          )}
        </button>
        {!provider.is_active && (
          <button
            onClick={() => activate.mutate()}
            disabled={activate.isPending || del.isPending}
            className="px-3 py-1.5 rounded-md text-[12px] font-medium font-body text-[var(--color-text-primary)] bg-[var(--color-bg-subtle)] hover:bg-[var(--color-border-subtle)] transition-colors"
          >
            激活
          </button>
        )}
        <button
          onClick={onEdit}
          disabled={activate.isPending || del.isPending}
          className="px-3 py-1.5 rounded-md text-[12px] font-medium font-body text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-muted)] transition-colors"
        >
          编辑
        </button>
        {!provider.is_active && (
          <button
            onClick={async () => {
              if (
                await confirm({
                  title: "删除 LLM Provider?",
                  description: `将永久删除「${provider.name}」配置,API key 一并清除。激活中的 provider 不能删,需先激活其他 provider。`,
                  tone: "danger",
                  confirmLabel: "删除",
                })
              )
                del.mutate();
            }}
            className="text-[var(--color-text-tertiary)] hover:text-[var(--color-danger)] p-1 transition-colors"
            aria-label="删除"
            disabled={activate.isPending || del.isPending}
          >
            <Trash2 className="w-4 h-4" />
          </button>
        )}
      </div>
      <span className="text-xs text-[var(--color-text-tertiary)] font-mono shrink-0 w-20 text-right">
        {formatRelative(provider.updated_at)}
      </span>
    </div>
  );
}

function ProviderModal({
  open,
  provider,
  providersPath,
  shared,
  onClose,
}: {
  open: boolean;
  provider: Provider | null;
  providersPath: string;
  shared: boolean;
  onClose: () => void;
}) {
  const qc = useQueryClient();
  const isEdit = provider !== null;

  const [name, setName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [showModelHelp, setShowModelHelp] = useState(false);

  useEffect(() => {
    if (open) {
      if (provider) {
        setName(provider.name);
        setBaseUrl(provider.base_url ?? "");
        setApiKey("");
        setModel(provider.model);
      } else {
        setName("");
        setBaseUrl("");
        setApiKey("");
        setModel("");
      }
      setError(null);
      setShowModelHelp(false);
    }
  }, [open, provider]);

  function applyPreset(p: Preset) {
    setBaseUrl(p.baseUrl);
    setModel(p.model);
  }

  const save = useMutation({
    mutationFn: () => {
      const body = {
        name: name.trim(),
        base_url: baseUrl.trim() || null,
        api_key: apiKey.trim() || null,
        model: model.trim(),
      };
      const url = provider ? `${providersPath}/${encodeURIComponent(provider.id)}` : providersPath;
      return fetchJSON<Provider>(url, {
        method: isEdit ? "PUT" : "POST",
        body: JSON.stringify(body),
      });
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["llm-providers", providersPath] });
      onClose();
    },
    onError: (e: unknown) =>
      setError(e instanceof ApiError ? e.message : "保存失败"),
  });

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (save.isPending) return;
    if (!name.trim() || !model.trim() || !baseUrl.trim()) {
      setError("名称、Base URL、模型均不能为空");
      return;
    }
    if (!isEdit && !apiKey.trim()) {
      setError("首次创建必须提供 API key");
      return;
    }
    setError(null);
    save.mutate();
  }

  return (
    <Modal
      open={open}
      onClose={() => { if (!save.isPending) onClose(); }}
      title={isEdit ? "编辑 Provider" : "添加 LLM Provider"}
      description={
        isEdit
          ? "API key 留空表示保留原值;非空则覆盖"
          : shared ? "配置工作台共用的模型服务。" : "配置原生模型或任意 OpenAI 兼容 endpoint"
      }
      width={580}
      footer={
        <>
          <Button type="button" variant="secondary" onClick={onClose} disabled={save.isPending}>
            取消
          </Button>
          <Button type="submit" form="llm-provider-form" disabled={save.isPending}>
            <CheckCircle2 className="w-4 h-4" />
            {save.isPending ? "保存中…" : "保存"}
          </Button>
        </>
      }
    >
      <form id="llm-provider-form" onSubmit={onSubmit} className="flex flex-col gap-4 py-2">
        {!isEdit && (
          <div className="flex flex-col gap-1.5">
            <span className="text-[12px] text-[var(--color-text-tertiary)] font-body">
              快速填充(可选,点了帮你预填 Base URL + 模型)
            </span>
            <div className="flex flex-wrap gap-1.5">
            {(shared ? SHARED_PRESETS : PRESETS).map((p) => (
                <button
                  key={p.label}
                  type="button"
                  onClick={() => applyPreset(p)}
                  className="px-2.5 py-1 rounded-md text-[12px] font-body text-[var(--color-text-secondary)] bg-[var(--color-bg-subtle)] hover:bg-[var(--color-border-subtle)] transition-colors"
                >
                  {p.label}
                </button>
              ))}
            </div>
          </div>
        )}
        <Input
          label="显示名称"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="例:DeepSeek 生产"
          required
        />
        <Input
          label="Base URL"
          value={baseUrl}
          onChange={(e) => setBaseUrl(e.target.value)}
          placeholder="https://api.deepseek.com"
          required
        />
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center gap-1.5">
            <span className="text-[13px] font-medium text-[#374151] font-body">
              模型名称
            </span>
            <button
              type="button"
              onClick={() => setShowModelHelp((v) => !v)}
              className="text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] transition-colors"
              aria-label="模型字段说明"
              aria-expanded={showModelHelp}
            >
              <HelpCircle className="w-3.5 h-3.5" />
            </button>
          </div>
          <Input
            value={model}
            onChange={(e) => setModel(e.target.value)}
            placeholder={shared ? "gpt-4o-mini" : "openai/gpt-4o-mini"}
            required
          />
          {showModelHelp && (
            shared ? (
              <p className="rounded-md bg-[var(--color-bg-subtle)] px-3 py-2 text-xs text-[var(--color-text-secondary)]">
                填写兼容接口使用的模型名称，例如 deepseek-chat。自建网关和 vLLM 模型请使用服务端公布的完整名称。
              </p>
            ) : <ModelHelp />
          )}
        </div>
        <Input
          label={isEdit ? "API key (留空则不变)" : "API key"}
          type="password"
          value={apiKey}
          onChange={(e) => setApiKey(e.target.value)}
          placeholder={isEdit ? provider?.api_key_masked ?? "" : "sk-..."}
          autoComplete="off"
        />
        <div className="flex gap-2 items-start text-[12px] bg-[var(--color-warning-soft)] border border-[var(--color-warning-stroke)] text-[var(--color-warning-text)] rounded-md px-3 py-2 font-body">
          <span aria-hidden>⚠️</span>
          <span>{shared
            ? "AI 助手会把对话内容交给此模型服务处理。请使用公司批准的服务地址。"
            : "Base URL 决定数据流向。指向公网服务时，简历内容和面试问答会发送给该供应商。如需数据完全不出公司，请填写公司内网部署的模型服务地址。"}</span>
        </div>
        {error && (
          <div className="text-[13px] text-[var(--color-danger)] bg-[var(--color-danger-soft)] px-3 py-2 rounded-md font-body">
            {error}
          </div>
        )}
      </form>
    </Modal>
  );
}

function ModelHelp() {
  return (
    <div className="text-[12px] bg-[var(--color-bg-subtle)] border border-[var(--color-border-subtle)] rounded-md px-3 py-2.5 font-body text-[var(--color-text-secondary)] flex flex-col gap-1.5">
      <div>
        模型名称会原样保存。已知前缀走原生 Provider；无法识别的前缀会自动按 OpenAI 兼容协议调用。
      </div>
      <div className="font-mono text-[11.5px] text-[var(--color-text-primary)] flex flex-col gap-0.5">
        <div>
          OpenAI: <code>openai/gpt-4o-mini</code> (Base URL 留空)
        </div>
        <div>
          DeepSeek: <code>deepseek/deepseek-chat</code> (Base URL ={" "}
          <code>https://api.deepseek.com</code>)
        </div>
        <div>
          通义千问: <code>openai/qwen-plus</code> (Base URL = DashScope 兼容地址)
        </div>
        <div>
          Azure: <code>azure/&lt;deployment&gt;</code> (Base URL = Azure 实例地址)
        </div>
        <div>
          本地 vLLM / 任意 OpenAI 兼容: <code>openai/&lt;model&gt;</code>
        </div>
        <div>
          自定义网关: <code>codeplan/gpt-5.6-sol</code>、<code>xpai/&lt;model&gt;</code>
        </div>
      </div>
      <div>
        完整列表:{" "}
        <a
          href="https://docs.litellm.ai/docs/providers"
          target="_blank"
          rel="noreferrer"
          className="underline text-[var(--color-text-primary)]"
        >
          LiteLLM Providers 文档
        </a>
      </div>
    </div>
  );
}
