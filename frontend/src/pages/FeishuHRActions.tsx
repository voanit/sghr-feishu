import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Modal } from "@/components/ui/modal";
import { ApiError, fetchJSON } from "@/lib/api";
import { FeishuCandidateEmail } from "@/pages/FeishuCandidateEmail";

const API = "/api/feishu-recruitment";
const SELECT_STYLE = "h-10 rounded-lg border border-[var(--color-border-subtle)] bg-white px-3 text-sm";
const ERROR_STYLE = "rounded-lg bg-[var(--color-danger-soft)] px-4 py-3 text-sm text-red-800";
const SECONDARY = "text-[var(--color-text-secondary)]";
const DATE_TIME = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short", timeZone: "Asia/Shanghai" });

export type HRApplicationTarget = {
  applicationId: string;
  candidateName: string;
  expectedStage?: string;
  interviewId?: string;
};
type Notice = { text: string; error?: boolean };
type Interview = {
  id: string;
  start_at: number | null;
  end_at: number | null;
  method: string;
  location: string;
  status: string;
  result: string;
  confirmation: string;
  interviewers: { id: string; name: string }[];
};
type HRContext = {
  id: string;
  stage: string;
  phase: string;
  can_manage: boolean;
  candidate: { name: string; email: string; phone: string };
  interviews: Interview[];
  stage_options: string[];
  confirmation_options: string[];
  interviewer_options: { id: string; name: string }[];
  interview_method_options: string[];
  pending_interview_schedule: ScheduleRequest | null;
  notification_channels: { channel: "feishu_group" | "email"; available: boolean; reason?: string }[];
  training_camp?: TrainingCamp;
};
type TrainingCamp = { available: false; reason: string } | {
  available: true;
  candidate_id: string;
  attendance: string;
  starts_at: number | null;
  decline_reason: string;
  options: string[];
  record_url: string;
};
type CampDraft = {
  candidateId: string;
  expectedAttendance: string;
  expectedStartsAt: number | null;
  expectedDeclineReason: string;
  attendance: string;
  startsAt: string;
  declineReason: string;
};
type StatusAction = { stage: string } | { interview: Interview; confirmation: string };
type StatusResult = { stage: string; phase: string } | { confirmation: string };
type NotificationKind = "interview" | "onboarding";
type NotificationPreview = {
  confirmation_id: string;
  expires_in: number;
  kind: NotificationKind;
  channel: "feishu_group";
  recipient: { chat_id: string; mentions: { id: string; name: string }[] };
  subject: string;
  body: string;
  attachments: { name: string }[];
};
type PreviewState = { draft: NotificationPreview; expiresAt: number };
type ScheduleRequest = {
  request_id: string;
  expected_stage: string;
  round_name: string;
  start_at: number;
  end_at: number;
  method: string;
  location: string;
  interviewer_ids: string[];
};

export function FeishuHRActions({ target, onClose, onResult }: {
  target: HRApplicationTarget;
  onClose: () => void;
  onResult: (notice: Notice) => void;
}) {
  const client = useQueryClient();
  const [expectedStage, setExpectedStage] = useState(target.expectedStage);
  const [selectedStage, setSelectedStage] = useState("");
  const [interviewId, setInterviewId] = useState(target.interviewId ?? "");
  const [scheduling, setScheduling] = useState(false);
  const [scheduleRequestId, setScheduleRequestId] = useState<string>(() => crypto.randomUUID());
  const [scheduleRequest, setScheduleRequest] = useState<ScheduleRequest | null>(null);
  const [roundName, setRoundName] = useState("初试");
  const [interviewStart, setInterviewStart] = useState("");
  const [interviewEnd, setInterviewEnd] = useState("");
  const [interviewMethod, setInterviewMethod] = useState("");
  const [interviewLocation, setInterviewLocation] = useState("");
  const [interviewerIds, setInterviewerIds] = useState<string[]>([]);
  const [localNotice, setLocalNotice] = useState("");
  const [restoredSchedule, setRestoredSchedule] = useState("");
  const [notificationKind, setNotificationKind] = useState<NotificationKind>("interview");
  const [startAt, setStartAt] = useState("");
  const [location, setLocation] = useState("");
  const [contactName, setContactName] = useState("");
  const [contactPhone, setContactPhone] = useState("");
  const [previewState, setPreviewState] = useState<PreviewState | null>(null);
  const [emailPending, setEmailPending] = useState(false);
  const [emailPreviewOpen, setEmailPreviewOpen] = useState(false);
  const [campDraft, setCampDraft] = useState<CampDraft | null>(null);
  const freshRead = useRef(false);
  const context = useQuery({
    queryKey: ["feishu-recruitment", "hr-context", target.applicationId],
    queryFn: ({ signal }) => {
      // 出错后的本人重新读取绕过服务端快照，正常打开与后台刷新保持默认策略。
      const query = freshRead.current ? "?fresh=true" : "";
      freshRead.current = false;
      return fetchJSON<HRContext>(`${API}/applications/${encodeURIComponent(target.applicationId)}/hr-context${query}`, { signal });
    },
    retry: false,
    // 同一候选人再次打开先显示内存快照，后台重读与提交阶段校验继续执行。
    gcTime: 5 * 60 * 1000,
    staleTime: 0,
  });
  // 单记录权限或可见性失效时，弹窗标题和操作区一起停止使用旧快照。
  const data = context.isError ? undefined : context.data;
  const candidateName = context.isError ? "" : data?.candidate.name || target.candidateName;
  useEffect(() => {
    // 群链接只携带应聘 ID，首次读回后冻结阶段快照，后续刷新仍能发现并发变更。
    if (expectedStage === undefined && data?.id === target.applicationId) setExpectedStage(data.stage);
  }, [data?.id, data?.stage, expectedStage, target.applicationId]);
  useEffect(() => {
    const saved = data?.pending_interview_schedule;
    if (!saved || restoredSchedule === saved.request_id) return;
    setRestoredSchedule(saved.request_id);
    setScheduleRequest(saved);
    setScheduleRequestId(saved.request_id);
    setExpectedStage(saved.expected_stage);
    setRoundName(saved.round_name);
    setInterviewStart(new Date(saved.start_at + 8 * 60 * 60 * 1000).toISOString().slice(0, 16));
    setInterviewEnd(new Date(saved.end_at + 8 * 60 * 60 * 1000).toISOString().slice(0, 16));
    setInterviewMethod(saved.method);
    setInterviewLocation(saved.location);
    setInterviewerIds(saved.interviewer_ids);
    setScheduling(true);
    setLocalNotice("已恢复上次未确认完成的面试安排，请重试本次安排核对结果。");
  }, [data?.pending_interview_schedule, restoredSchedule]);
  const interview = data?.interviews.find((item) => item.id === interviewId)
    ?? (data?.interviews.length === 1 ? data.interviews[0] : undefined);
  const stale = data !== undefined && (data.id !== target.applicationId
    || (expectedStage !== undefined && data.stage !== expectedStage));
  const writable = expectedStage !== undefined && data?.can_manage === true && !stale;
  const canSchedule = writable && data?.phase !== "已结束"
    && ["待联系", "已联系", "待面试", "面试中", "待决策"].includes(data?.stage ?? "");
  const groupChannel = data?.notification_channels.find((channel) => channel.channel === "feishu_group");
  const startAtMillis = new Date(`${startAt}+08:00`).getTime();
  const onboardingComplete = Number.isFinite(startAtMillis) && location.trim() !== "" && contactName.trim() !== "";
  const interviewStartMillis = new Date(`${interviewStart}+08:00`).getTime();
  const interviewEndMillis = new Date(`${interviewEnd}+08:00`).getTime();
  const selectedMethod = interviewMethod || data?.interview_method_options[0] || "";
  const scheduleComplete = Number.isFinite(interviewStartMillis) && Number.isFinite(interviewEndMillis)
    && interviewEndMillis > interviewStartMillis && roundName.trim() !== "" && selectedMethod !== ""
    && interviewLocation.trim() !== "" && interviewerIds.length > 0;
  const camp = data?.training_camp?.available ? data.training_camp : undefined;
  const campValues = campDraft ?? {
    candidateId: camp?.candidate_id ?? "",
    expectedAttendance: camp?.attendance ?? "待确认",
    expectedStartsAt: camp?.starts_at ?? null,
    expectedDeclineReason: camp?.decline_reason ?? "",
    attendance: camp?.attendance ?? "待确认",
    startsAt: camp?.starts_at ? new Date(camp.starts_at + 8 * 60 * 60 * 1000).toISOString().slice(0, 10) : "",
    declineReason: camp?.decline_reason ?? "",
  };
  const campStartsAt = campValues.attendance === "参加" && campValues.startsAt
    ? new Date(`${campValues.startsAt}T00:00:00+08:00`).getTime() : null;
  const campDeclineReason = campValues.attendance === "不参加" ? campValues.declineReason.trim() : "";
  const campChanged = camp && (campValues.attendance !== camp.attendance || campStartsAt !== camp.starts_at
    || campDeclineReason !== camp.decline_reason);
  const campStale = camp && (campValues.candidateId !== camp.candidate_id
    || campValues.expectedAttendance !== camp.attendance || campValues.expectedStartsAt !== camp.starts_at
    || campValues.expectedDeclineReason !== camp.decline_reason);
  const saveCamp = useMutation({
    mutationFn: () => {
      if (!camp) throw new Error("请先读取候选人的集训营设置。");
      // 记录标识与原值来自后端精确映射，保存时可发现飞书内同时进行的修改。
      return fetchJSON<TrainingCamp>(`${API}/applications/${encodeURIComponent(target.applicationId)}/training-camp`, {
        method: "PATCH", body: JSON.stringify({ candidate_id: campValues.candidateId,
          attendance: campValues.attendance, expected_attendance: campValues.expectedAttendance,
          starts_at: campStartsAt, expected_starts_at: campValues.expectedStartsAt,
          decline_reason: campDeclineReason, expected_decline_reason: campValues.expectedDeclineReason }),
      });
    },
    onSuccess: async (result) => {
      client.setQueryData<HRContext>(["feishu-recruitment", "hr-context", target.applicationId],
        (previous) => previous ? { ...previous, training_camp: result } : previous);
      setCampDraft(null);
      setLocalNotice("集训营设置已保存到飞书候选人管理，名单视图已同步更新。");
    },
  });
  const status = useMutation<StatusResult, Error, StatusAction>({
    mutationFn: (action: StatusAction) => {
      if (expectedStage === undefined) throw new Error("应聘阶段尚未读取，请稍后重试。");
      // 写入绑定弹窗打开时的应聘阶段，面试确认还核对所选轮次的原确认值。
      if ("stage" in action) {
        return fetchJSON<{ stage: string; phase: string }>(`${API}/applications/${encodeURIComponent(target.applicationId)}/stage`, {
          method: "PATCH", body: JSON.stringify({ stage: action.stage, expected_stage: expectedStage }),
        });
      }
      return fetchJSON<{ confirmation: string }>(`${API}/interviews/${encodeURIComponent(action.interview.id)}/confirmation`, {
        method: "PATCH", body: JSON.stringify({ application_id: target.applicationId,
          confirmation: action.confirmation, expected_confirmation: action.interview.confirmation,
          expected_stage: expectedStage }),
      });
    },
    onSuccess: (_result, action) => finish({ text: "stage" in action
      ? `已将${candidateName || "该候选人"}标记为「${action.stage === "已联系" ? "已沟通" : action.stage}」。`
      : `面试参加状态已记录为「${action.confirmation}」。` }),
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) {
        return finish({ text: error.message, error: true });
      }
    },
  });
  const schedule = useMutation({
    mutationFn: (request: ScheduleRequest) => fetchJSON<{ interview: Interview; stage: string; phase: string }>(
      `${API}/applications/${encodeURIComponent(target.applicationId)}/interviews`, {
        method: "POST", body: JSON.stringify(request),
      }),
    onSuccess: async (result) => {
      setExpectedStage(result.stage);
      setInterviewId(result.interview.id);
      setScheduling(false);
      setScheduleRequest(null);
      setScheduleRequestId(crypto.randomUUID());
      setLocalNotice("面试已安排，可继续记录参加答复并预览面试通知。");
      await Promise.all([
        client.invalidateQueries({ queryKey: ["feishu-recruitment", "resumes"] }),
        client.invalidateQueries({ queryKey: ["feishu-recruitment", "applications"] }),
        client.invalidateQueries({ queryKey: ["feishu-recruitment", "interviews"] }),
        context.refetch(),
      ]);
    },
    onError: async (error) => {
      // 只有服务端确认本次尚未创建时才可换号；普通冲突、网络错误和恢复请求继续沿用原编号。
      if (error instanceof ApiError && typeof error.detail === "object" && error.detail !== null
        && "schedule_request_state" in error.detail && error.detail.schedule_request_state === "not_started") {
        const latest = await context.refetch();
        if (!latest.data || latest.isError || latest.data.pending_interview_schedule) return;
        setExpectedStage(latest.data.stage);
        setScheduleRequest(null);
        setScheduleRequestId(crypto.randomUUID());
        setLocalNotice(`${error.message}。已重新读取最新应聘信息，请核对后保存安排。`);
      }
    },
  });
  const preview = useMutation({
    mutationFn: () => {
      if (expectedStage === undefined) throw new Error("应聘阶段尚未读取，请稍后重试。");
      return fetchJSON<NotificationPreview>(`${API}/applications/${encodeURIComponent(target.applicationId)}/notifications/preview`, {
        method: "POST",
        body: JSON.stringify({ kind: notificationKind, expected_stage: expectedStage,
          ...(notificationKind === "interview" ? { interview_id: interview?.id } : {
            start_at: startAtMillis, location: location.trim(), contact_name: contactName.trim(), contact_phone: contactPhone.trim(),
          }),
        }),
      });
    },
    onSuccess: (draft) => setPreviewState({ draft, expiresAt: Date.now() + draft.expires_in * 1000 }),
  });
  const send = useMutation({
    mutationFn: async () => {
      if (!previewState || Date.now() >= previewState.expiresAt) {
        throw new Error("通知预览已过期，请返回重新预览。");
      }
      // 确认仅提交服务端冻结的预览编号，收件人与内容始终使用本次预览的快照。
      return fetchJSON<{ status: "sent" | "unknown"; message_id?: string }>(
        `${API}/applications/${encodeURIComponent(target.applicationId)}/notifications/send`, {
          method: "POST", body: JSON.stringify({ confirmation_id: previewState.draft.confirmation_id }),
        });
    },
    onSuccess: (result) => finish(result.status === "sent"
      ? { text: "内部飞书群通知已发送。" }
      : { text: "通知发送结果待核实，请在飞书群核对本条消息后再处理。", error: true }),
    onError: () => {
      void client.invalidateQueries({ queryKey: ["feishu-recruitment", "hr-context", target.applicationId] });
    },
  });
  const pending = status.isPending || schedule.isPending || preview.isPending || send.isPending || emailPending || saveCamp.isPending;
  const actionsBlocked = pending || scheduleRequest !== null || emailPreviewOpen;

  function saveSchedule() {
    if (expectedStage === undefined) return;
    // 首次提交冻结内容和请求编号，网络失败后的按钮仅恢复这一笔安排。
    const request = scheduleRequest ?? { request_id: scheduleRequestId, expected_stage: expectedStage,
      round_name: roundName.trim(), start_at: interviewStartMillis, end_at: interviewEndMillis,
      method: selectedMethod, location: interviewLocation.trim(), interviewer_ids: interviewerIds };
    setScheduleRequest(request);
    schedule.mutate(request);
  }

  async function finish(notice: Notice) {
    onResult(notice);
    onClose();
    await Promise.all([
      client.invalidateQueries({ queryKey: ["feishu-recruitment", "resumes"] }),
      client.invalidateQueries({ queryKey: ["feishu-recruitment", "applications"] }),
      client.invalidateQueries({ queryKey: ["feishu-recruitment", "interviews"] }),
      client.invalidateQueries({ queryKey: ["feishu-recruitment", "hr-context", target.applicationId] }),
    ]);
  }

  return (
    <Modal open width={680} title={previewState ? "确认发送内部群通知" : "候选人跟进"} description={candidateName || "姓名待核对"}
      onClose={() => { if (!pending) onClose(); }}
      footer={previewState ? (
        <>
          <Button type="button" variant="secondary" disabled={pending} onClick={() => { setPreviewState(null); send.reset(); }}>返回修改</Button>
          <Button type="button" disabled={pending || send.isError} onClick={() => send.mutate()}>
            {send.isPending ? "正在发送…" : "确认发送到飞书群"}
          </Button>
        </>
      ) : <Button type="button" variant="secondary" disabled={pending} onClick={onClose}>关闭</Button>}>
      {previewState ? (
        <div className="space-y-4 pb-4 text-sm">
          <p className={SECONDARY}>内部招聘协作提醒，收件目标为下列飞书群。</p>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2">
            <dt className={SECONDARY}>收件群</dt>
            <dd className="wrap-anywhere"><a className="underline underline-offset-2" target="_blank" rel="noopener noreferrer"
              href={`https://applink.feishu.cn/client/chat/open?openChatId=${encodeURIComponent(previewState.draft.recipient.chat_id)}`}>
              打开收件群</a><span className={`ml-2 ${SECONDARY}`}>{previewState.draft.recipient.chat_id}</span></dd>
            <dt className={SECONDARY}>提醒人员</dt>
            <dd className="wrap-anywhere">{previewState.draft.recipient.mentions.map((person) => person.name || person.id).join("、") || "未指定"}</dd>
            <dt className={SECONDARY}>标题</dt><dd className="wrap-anywhere">{previewState.draft.subject}</dd>
          </dl>
          <div className="rounded-xl border border-[var(--color-border-subtle)] bg-[var(--color-bg-muted)] p-4">
            <p className="whitespace-pre-wrap wrap-anywhere leading-6">{previewState.draft.body}</p>
          </div>
          {previewState.draft.attachments.length > 0 && <div>
            <p className={`mb-1 ${SECONDARY}`}>附件</p>
            <ul className="list-inside list-disc">{previewState.draft.attachments.map((file, index) => <li key={index} className="wrap-anywhere">{file.name}</li>)}</ul>
          </div>}
          <p className={`text-xs ${SECONDARY}`}>本次预览在 {DATE_TIME.format(previewState.expiresAt)} 前有效。</p>
          {send.isError && <p role="alert" className={ERROR_STYLE}>{send.error instanceof ApiError
            ? send.error.message : Date.now() >= previewState.expiresAt
              ? "通知预览已过期，请返回重新预览。" : "未能确认发送结果，请先到飞书群核对。"}</p>}
        </div>
      ) : context.isError ? (
        <div className="space-y-3 pb-3">
          <p role="alert" className={ERROR_STYLE}>{context.error instanceof ApiError ? context.error.message : "暂时无法读取应聘信息。"}</p>
          <Button type="button" variant="secondary" disabled={context.isFetching} onClick={() => { freshRead.current = true; void context.refetch(); }}>重新读取</Button>
        </div>
      ) : !data ? <p role="status" className={`pb-5 text-sm ${SECONDARY}`}>正在读取应聘与面试信息…</p> : (
        <div className="space-y-6 pb-4">
          <div className={`text-sm ${SECONDARY}`}>
            当前阶段 {data.stage || "未设置"}{data.phase && ` · ${data.phase}`}
          </div>
          {stale && <p role="alert" className={ERROR_STYLE}>应聘阶段已变化，请关闭后刷新列表，再重新操作。</p>}
          {!data.can_manage && <p role="alert" className={ERROR_STYLE}>当前飞书账号无权操作这条应聘记录。</p>}
          {localNotice && <p role="status" className="rounded-lg bg-[var(--color-success-soft)] px-4 py-3 text-sm text-emerald-900">{localNotice}</p>}
          <section className="space-y-3" aria-label="快速标记">
            <h4 className="text-sm font-semibold">快速标记</h4>
            <div className="flex flex-wrap gap-2">
              <Button type="button" variant="secondary" disabled={!writable || actionsBlocked || data.stage !== "待联系" || !data.stage_options.includes("已联系")}
                onClick={() => status.mutate({ stage: "已联系" })}>{data.stage === "已联系" ? "已沟通" : "标记已沟通"}</Button>
              <Button type="button" variant="secondary" disabled={!writable || actionsBlocked || data.stage === "不合适" || !data.stage_options.includes("不合适")}
                onClick={() => status.mutate({ stage: "不合适" })}>标记不合适</Button>
              <Button type="button" variant="secondary" disabled={!writable || actionsBlocked || data.stage === "候选人放弃" || !data.stage_options.includes("候选人放弃")}
                onClick={() => status.mutate({ stage: "候选人放弃" })}>候选人放弃</Button>
            </div>
            <div className="flex flex-wrap items-end gap-3">
              <label className="flex min-w-44 flex-col gap-1.5 text-sm">应聘阶段
                <select className={SELECT_STYLE} value={selectedStage || data.stage} disabled={!writable || actionsBlocked}
                  onChange={(event) => setSelectedStage(event.target.value)}>
                  {!data.stage && <option value="" disabled>请选择阶段</option>}
                  {data.stage_options.map((stage) => <option key={stage} value={stage}>{stage}</option>)}
                </select>
              </label>
              <Button type="button" variant="secondary" disabled={!writable || actionsBlocked || !selectedStage
                || selectedStage === data.stage || !data.stage_options.includes(selectedStage)}
                onClick={() => status.mutate({ stage: selectedStage })}>保存阶段</Button>
            </div>
          </section>
          {data.training_camp && <section className="space-y-3" aria-label="集训营设置">
            <div className="flex items-center justify-between gap-3">
              <h4 className="text-sm font-semibold">集训营</h4>
              {camp && <a className="text-sm underline underline-offset-2" href={camp.record_url}
                target="_blank" rel="noopener noreferrer">飞书候选人记录</a>}
            </div>
            {camp ? <>
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="flex flex-col gap-1.5 text-sm">是否参加集训营
                  <select className={SELECT_STYLE} value={campValues.attendance} disabled={!writable || actionsBlocked}
                    onChange={(event) => { setCampDraft({ ...campValues, attendance: event.target.value }); saveCamp.reset(); }}>
                    {camp.options.map((option) => <option key={option} value={option}>{option}</option>)}
                  </select>
                </label>
                {campValues.attendance === "参加" && <Input label="参加时间（选填）" type="date" name="hr-camp-start"
                  value={campValues.startsAt} disabled={!writable || actionsBlocked}
                  onChange={(event) => { setCampDraft({ ...campValues, startsAt: event.target.value }); saveCamp.reset(); }} />}
                {campValues.attendance === "不参加" && <Input label="不参加原因（选填）" name="hr-camp-decline-reason"
                  value={campValues.declineReason} maxLength={1000} disabled={!writable || actionsBlocked}
                  onChange={(event) => { setCampDraft({ ...campValues, declineReason: event.target.value }); saveCamp.reset(); }} />}
              </div>
              {campStale && <p role="alert" className={ERROR_STYLE}>候选人或集训营设置已变化，请关闭后重新打开跟进。</p>}
              <Button type="button" variant="secondary" disabled={!writable || actionsBlocked || !campChanged || campStale}
                onClick={() => saveCamp.mutate()}>{saveCamp.isPending ? "正在保存…" : "保存集训营设置"}</Button>
              {saveCamp.isError && <p role="alert" className={ERROR_STYLE}>{saveCamp.error instanceof ApiError
                ? saveCamp.error.message : "未能确认保存结果，请在飞书核对后重新打开跟进。"}</p>}
            </> : <p className={`text-sm ${SECONDARY}`}>{data.training_camp.available ? "" : data.training_camp.reason}</p>}
          </section>}
          <section className="space-y-3" aria-label="面试参加确认">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h4 className="text-sm font-semibold">面试安排与参加确认</h4>
              <Button type="button" variant="secondary" className="px-3 py-1.5 text-xs" disabled={pending || emailPreviewOpen || (!canSchedule && !scheduleRequest)}
                onClick={() => setScheduling(!scheduling)}>{scheduling ? "收起安排表单" : "安排面试"}</Button>
            </div>
            {!canSchedule && !scheduleRequest && <p className={`text-sm ${SECONDARY}`}>当前应聘阶段不支持新增面试安排。</p>}
            {scheduling && <div className="space-y-3 rounded-xl border border-[var(--color-border-subtle)] p-4">
              <fieldset disabled={actionsBlocked} className="grid gap-3 sm:grid-cols-2">
                <Input label="面试轮次" name="hr-interview-round" value={roundName} maxLength={100} onChange={(event) => setRoundName(event.target.value)} />
                <label className="flex flex-col gap-1.5 text-sm">面试方式
                  <select className={SELECT_STYLE} value={selectedMethod} onChange={(event) => setInterviewMethod(event.target.value)}>
                    {data.interview_method_options.map((method) => <option key={method} value={method}>{method}</option>)}
                  </select>
                </label>
                <Input label="开始时间（北京时间）" name="hr-interview-start" type="datetime-local" value={interviewStart} onChange={(event) => setInterviewStart(event.target.value)} />
                <Input label="结束时间（北京时间）" name="hr-interview-end" type="datetime-local" value={interviewEnd} onChange={(event) => setInterviewEnd(event.target.value)} />
                <div className="sm:col-span-2"><Input label="地点或会议链接" name="hr-interview-location" value={interviewLocation} maxLength={1000} onChange={(event) => setInterviewLocation(event.target.value)} /></div>
                <fieldset className="space-y-2 sm:col-span-2">
                  <legend className="mb-2 text-sm">面试官</legend>
                  {data.interviewer_options.length === 0 ? <p className={`text-sm ${SECONDARY}`}>暂无启用成员，请先在飞书招聘成员表中配置。</p>
                    : <div className="flex flex-wrap gap-x-4 gap-y-2">{data.interviewer_options.map((person) => (
                      <label key={person.id} className="inline-flex items-center gap-2 text-sm">
                        <input type="checkbox" checked={interviewerIds.includes(person.id)} onChange={(event) => setInterviewerIds(
                          event.target.checked ? [...interviewerIds, person.id] : interviewerIds.filter((id) => id !== person.id),
                        )} />{person.name}
                      </label>
                    ))}</div>}
                </fieldset>
              </fieldset>
              {interviewStart && interviewEnd && interviewEndMillis <= interviewStartMillis && <p role="alert" className="text-sm text-red-800">结束时间须晚于开始时间。</p>}
              <Button type="button" disabled={pending || emailPreviewOpen || (!scheduleRequest && (!canSchedule || !scheduleComplete))} onClick={saveSchedule}>
                {schedule.isPending ? "正在保存安排…" : scheduleRequest ? "重试本次安排" : "保存面试安排"}
              </Button>
              {scheduleRequest && <p className={`text-xs ${SECONDARY}`}>本次提交内容已保留，重试将核对原安排及应聘阶段。</p>}
              {schedule.isError && <p role="alert" className={ERROR_STYLE}>{schedule.error instanceof ApiError
                ? schedule.error.message : "未能确认安排结果，请保留本次表单并重试核对。"}</p>}
            </div>}
            {data.interviews.length === 0 ? <p className={`text-sm ${SECONDARY}`}>暂无面试安排，点击“安排面试”录入后可记录参加答复。</p> : (
              <>
                <label className="flex flex-col gap-2 text-sm">
                  面试安排
                  <select className={SELECT_STYLE} value={interview?.id ?? ""} disabled={pending || emailPreviewOpen}
                    onChange={(event) => setInterviewId(event.target.value)}>
                    <option value="" disabled>请选择具体面试安排</option>
                    {data.interviews.map((item) => <option key={item.id} value={item.id}>
                      {item.start_at === null ? "时间待设置" : DATE_TIME.format(item.start_at)} · {item.method || "方式待设置"} · {item.status || "状态待设置"}
                    </option>)}
                  </select>
                </label>
                {interview && <div className={`space-y-1 text-sm ${SECONDARY}`}>
                  <p>当前答复 {interview.confirmation || "未确认"}</p>
                  {interview.location && <p className="whitespace-pre-wrap wrap-anywhere">{interview.location}</p>}
                </div>}
                <div className="flex flex-wrap gap-2">
                  {["确认参加", "不参加"].map((confirmation) => (
                    <Button key={confirmation} type="button" variant="secondary"
                      disabled={!canSchedule || actionsBlocked || !interview || interview.status !== "已安排" || interview.confirmation === confirmation
                        || !data.confirmation_options.includes(confirmation)}
                      onClick={() => { if (interview) status.mutate({ interview, confirmation }); }}>{confirmation}</Button>
                  ))}
                </div>
              </>
            )}
          </section>
          <FeishuCandidateEmail applicationId={target.applicationId} expectedStage={expectedStage}
            interviewId={canSchedule && interview?.status === "已安排" && interview.confirmation !== "不参加" ? interview.id : undefined}
            disabled={!writable || pending || scheduleRequest !== null}
            onPendingChange={setEmailPending} onPreviewChange={setEmailPreviewOpen} onSent={finish} />
          <section className="space-y-3" aria-label="发送通知">
            <h4 className="text-sm font-semibold">发送内部群通知</h4>
            <p className={`text-sm ${SECONDARY}`}>发送给招聘负责人、面试官等内部协作人员，发送前可核对实际收件目标与内容。</p>
            <label className="flex flex-col gap-2 text-sm">
              通知类型
              <select className={SELECT_STYLE} value={notificationKind} disabled={pending}
                onChange={(event) => { setNotificationKind(event.target.value as NotificationKind); preview.reset(); }}>
                <option value="interview">面试通知</option>
                <option value="onboarding">入职通知</option>
              </select>
            </label>
            {notificationKind === "interview" ? (
              <p className={`text-sm ${SECONDARY}`}>{interview
                ? "将使用上方所选面试的时间、地点和面试官生成通知。"
                : "请先在上方选择一条面试安排。"}</p>
            ) : (
              <fieldset disabled={pending} className="grid gap-3 sm:grid-cols-2">
                <Input label="入职时间（北京时间）" name="hr-onboarding-start" type="datetime-local" value={startAt} onChange={(event) => setStartAt(event.target.value)} />
                <Input label="入职地点" name="hr-onboarding-location" value={location} onChange={(event) => setLocation(event.target.value)} maxLength={500} />
                <Input label="入职联系人" name="hr-onboarding-contact" value={contactName} onChange={(event) => setContactName(event.target.value)} maxLength={100} />
                <Input label="联系人电话（选填）" name="hr-onboarding-phone" type="tel" value={contactPhone} onChange={(event) => setContactPhone(event.target.value)} maxLength={100} />
              </fieldset>
            )}
            {!groupChannel?.available && <p className={`text-sm ${SECONDARY}`}>{groupChannel?.reason || "内部群通知尚未配置。"}</p>}
            <Button type="button" variant="secondary" disabled={!writable || actionsBlocked || !groupChannel?.available
              || (notificationKind === "interview" ? !canSchedule || !interview || interview.status !== "已安排" || interview.confirmation === "不参加" : !onboardingComplete)}
              onClick={() => { preview.reset(); send.reset(); preview.mutate(); }}>{preview.isPending ? "正在生成预览…" : "预览通知"}</Button>
            {preview.isError && <p role="alert" className={ERROR_STYLE}>{preview.error instanceof ApiError
              ? preview.error.message : "未能生成通知预览，请重试。"}</p>}
          </section>
          {status.isPending && <p role="status" className={`text-sm ${SECONDARY}`}>正在保存到飞书…</p>}
          {status.isError && <p role="alert" className={ERROR_STYLE}>{status.error instanceof ApiError
            ? status.error.message : "未能确认保存结果，请刷新后核对。"}</p>}
        </div>
      )}
    </Modal>
  );
}
