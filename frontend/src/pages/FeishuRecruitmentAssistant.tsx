import { useEffect, useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Send, Sparkles } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Empty } from "@/components/ui/empty";
import { ApiError, fetchJSON } from "@/lib/api";

const API = "/api/feishu-recruitment/assistant";
const ERROR_STYLE = "rounded-lg bg-[var(--color-danger-soft)] px-4 py-3 text-sm text-red-800";

type AssistantStatus = { llm_configured: boolean; bot_connected: boolean };
type Draft = { id: string; chat_name: string; text: string; kind: string };
type ChatInput = { message: string; conversation_id?: string };
type ChatReply = { text: string; conversation_id: string; confirmation?: Draft };
type Turn = { message: string; reply: ChatReply };

export function FeishuRecruitmentAssistant() {
  const [input, setInput] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const transcript = useRef<HTMLDivElement>(null);
  const status = useQuery({
    queryKey: ["feishu-recruitment", "assistant", "status"],
    queryFn: ({ signal }) => fetchJSON<AssistantStatus>(`${API}/status`, { signal }),
    retry: false,
    staleTime: 0,
  });
  const chat = useMutation({
    mutationFn: (body: ChatInput) => fetchJSON<ChatReply>(`${API}/chat`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
    networkMode: "always",
    retry: false,
    onSuccess: (reply, { message }) => {
      setTurns((previous) => [...previous, { message, reply }]);
      setInput("");
    },
  });

  const denied = status.error instanceof ApiError && status.error.status === 403;
  const canChat = status.isSuccess && status.data.llm_configured;

  useEffect(() => {
    if (transcript.current) transcript.current.scrollTop = transcript.current.scrollHeight;
  }, [turns.length, chat.isPending]);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const message = input.trim();
    if (!canChat || !message || chat.isPending) return;
    // 使用服务端返回的会话标识继续对话，首轮由服务端创建会话。
    chat.mutate({ message, conversation_id: turns.at(-1)?.reply.conversation_id });
  }

  return (
    <main className="mx-auto flex w-full max-w-5xl flex-col gap-5 px-4 py-6 sm:px-8 sm:py-8">
      <h1 className="font-heading text-2xl font-semibold">AI 助手</h1>
      {status.isPending ? (
        <p role="status" className="text-sm text-[var(--color-text-secondary)]">正在检查助手状态…</p>
      ) : denied ? (
        <p role="alert" className={ERROR_STYLE}>当前飞书账号无权使用 AI 助手。</p>
      ) : (status.isError || !status.data?.llm_configured || !status.data.bot_connected) && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--color-border-subtle)] bg-white px-4 py-3">
          {status.isError ? (
            <p role="alert" className="text-sm text-red-800">获取助手状态失败，请重试。</p>
          ) : !status.data?.llm_configured ? (
            <p role="status" className="text-sm text-[var(--color-text-secondary)]">共用模型尚未启用。请联系有权限的同事启用模型，然后刷新状态。</p>
          ) : (
            <p role="status" className="text-sm text-[var(--color-text-secondary)]">飞书群机器人未连接，群消息的处理结果以确认回执为准。</p>
          )}
          <Button type="button" variant="secondary" disabled={status.isFetching} onClick={() => void status.refetch()}>
            刷新状态
          </Button>
        </div>
      )}

      {!denied && (canChat || turns.length > 0) && (
        <section className="overflow-hidden rounded-2xl border border-[var(--color-border-subtle)] bg-white">
          <div ref={transcript} role="log" aria-label="对话记录" className="max-h-[min(60vh,600px)] min-h-64 space-y-5 overflow-y-auto px-4 py-5 sm:px-6">
            {turns.length === 0 && !chat.isPending && (
              <Empty icon={Sparkles} title="开始对话" description="你可以向助手询问招聘事项，或请它起草飞书群消息。" />
            )}
            {turns.map(({ message, reply }, index) => (
              <div key={index} className="space-y-3">
                <Message fromUser text={message} />
                <Message text={reply.text} />
                {reply.confirmation && <DraftReview draft={reply.confirmation} />}
              </div>
            ))}
            {chat.isPending && (
              <div className="space-y-3">
                <Message fromUser text={chat.variables.message} />
                <Message text="正在回复…" />
              </div>
            )}
          </div>

          {canChat && (
            <form onSubmit={submit} className="space-y-2 border-t border-[var(--color-border-subtle)] px-4 py-4 sm:px-6">
              {chat.isError && (
                <p role="alert" className={ERROR_STYLE}>
                  {chat.error instanceof ApiError ? chat.error.message : "消息提交失败，请重试。"}
                </p>
              )}
              <label htmlFor="recruitment-assistant-input" className="block text-sm font-medium">你的消息</label>
              <div className="flex flex-wrap items-end gap-3 sm:flex-nowrap">
                <textarea
                  id="recruitment-assistant-input"
                  rows={3}
                  placeholder="输入招聘问题或想起草的群消息"
                  value={input}
                  disabled={chat.isPending}
                  onChange={(event) => setInput(event.target.value)}
                  className="min-w-0 grow basis-full resize-y rounded-lg border border-[var(--color-border-subtle)] px-3 py-2 text-sm focus:outline-none focus:border-[var(--color-text-primary)] sm:basis-auto"
                />
                <Button type="submit" disabled={!input.trim() || chat.isPending}>
                  <Send aria-hidden="true" className="size-4" />
                  {chat.isPending ? "提交中…" : "发送给助手"}
                </Button>
              </div>
            </form>
          )}
        </section>
      )}
    </main>
  );
}

function Message({ fromUser = false, text }: { fromUser?: boolean; text: string }) {
  return (
    <div className={`flex ${fromUser ? "justify-end" : "justify-start"}`}>
      <div className="max-w-[90%] space-y-1 sm:max-w-[80%]">
        <p className={`text-xs text-[var(--color-text-secondary)] ${fromUser ? "text-right" : ""}`}>
          {fromUser ? "你" : "AI 助手"}
        </p>
        <p className={`wrap-anywhere whitespace-pre-wrap rounded-xl px-4 py-3 text-sm ${fromUser ? "bg-[var(--color-accent)] text-white" : "bg-[var(--color-bg-subtle)]"}`}>
          {text}
        </p>
      </div>
    </div>
  );
}

function DraftReview({ draft }: { draft: Draft }) {
  const confirm = useMutation({
    mutationFn: () => fetchJSON<{ text: string }>(`${API}/confirm`, {
      method: "POST",
      // 每次重试都提交原草稿标识，由服务端核对并防止重复执行。
      body: JSON.stringify({ confirmation_id: draft.id }),
    }),
    // 网络恢复后仍由用户手动重试确认，避免离线请求延后自动提交。
    networkMode: "always",
    retry: false,
  });

  return (
    <div className="space-y-3 rounded-xl border border-[var(--color-border-subtle)] p-4 sm:max-w-[80%]">
      <p className="font-medium">飞书群消息草稿</p>
      <p className="wrap-anywhere text-sm text-[var(--color-text-secondary)]">发送至 {draft.chat_name}</p>
      <p className="wrap-anywhere whitespace-pre-wrap rounded-lg bg-[var(--color-bg-muted)] px-3 py-2.5 text-sm">{draft.text}</p>
      {confirm.isSuccess ? (
        // 回执可能只确认受理或入队，照实展示服务端返回的文本。
        <p role="status" className="wrap-anywhere whitespace-pre-wrap text-sm text-[var(--color-text-secondary)]">{confirm.data.text}</p>
      ) : (
        <>
          {confirm.isError && (
            <p role="alert" className={ERROR_STYLE}>
              {confirm.error instanceof ApiError ? confirm.error.message : "未收到确认回执，请重试本条草稿。"}
            </p>
          )}
          <Button type="button" disabled={confirm.isPending} onClick={() => confirm.mutate()}>
            {confirm.isPending ? "正在确认…" : confirm.isError ? "重试确认" : "确认发送"}
          </Button>
        </>
      )}
    </div>
  );
}
