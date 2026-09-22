import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Ban,
  Briefcase,
  CheckCircle2,
  Trash2,
  Users,
  X,
} from "lucide-react";
import { Empty } from "@/components/ui/empty";
import { Pagination } from "@/components/ui/pagination";
import { SearchInput } from "@/components/ui/search-input";
import { Select } from "@/components/ui/select";
import { useConfirm } from "@/components/ui/confirm";
import { ApiError, fetchJSON } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cleanPersonName, formatRelative } from "@/lib/format";
import { PERM } from "@/lib/roles";
import {
  STAGE_LABEL,
  STAGE_OPTIONS,
  stageBadgeClass,
} from "@/lib/stage";
import { usePagedQuery, PAGE_SIZE, type Page } from "@/lib/usePagedQuery";

type TalentItem = {
  id: string;
  name: string;
  display_email: string | null;
  display_phone: string | null;
  // 最近一份简历的原始岗位文字及真实应聘岗位。
  job_title: string | null;
  applied_job_id: string | null;
  applied_job_title: string | null;
  city: string | null;
  salary: string | null;
  work_years: string | null;
  tags: string[];
  status: string;
  /** 招聘阶段（人工维护），取值见 lib/stage.ts */
  stage: string;
  is_blacklisted: boolean;
  blacklist_reason: string | null;
  last_active_at: string | null;
  created_at: string;
  delivery_at: string | null;
  source_email: string | null;
  resume_count: number;
  interview_count: number;
  last_interview_status: string | null;
  last_interview_at: string | null;
  top_match_job_title: string | null;
  top_match_score: number | null;
};

type JobOption = {
  id: string;
  title: string;
};

const STATUS_LABEL: Record<string, string> = {
  in_progress: "进行中",
  done: "已完成",
  abandoned: "已放弃",
};

export function TalentPool() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [blacklistOnly, setBlacklistOnly] = useState<string>("");
  const [jobFilter, setJobFilter] = useState<string>("");
  const [deliveryFrom, setDeliveryFrom] = useState<string>("");
  const [deliveryTo, setDeliveryTo] = useState<string>("");
  const stageFilter = searchParams.get("stage") ?? "";
  const setStageFilter = (stage: string) => {
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      if (stage) next.set("stage", stage);
      else next.delete("stage");
      next.delete("page");
      return next;
    }, { replace: true });
  };
  const [stageError, setStageError] = useState<Record<string, string>>({});
  const { hasPermission } = useAuth();
  const canSetStage = hasPermission(PERM.WRITE_RESUMES);
  const qc = useQueryClient();
  const confirm = useConfirm();

  const setTalentStage = useMutation({
    mutationFn: ({ id, stage }: { id: string; stage: string }) =>
      fetchJSON<{ stage: string }>(`/api/talents/${id}/stage`, {
        method: "PUT",
        body: JSON.stringify({ stage }),
      }),
    onMutate: async ({ id, stage }) => {
      setStageError((prev) => {
        const next = { ...prev };
        delete next[id];
        return next;
      });
      await qc.cancelQueries({ queryKey: ["talents"] });
      const snapshots = qc.getQueriesData<Page<TalentItem>>({
        queryKey: ["talents"],
      });
      // 列表内立即反馈选择结果；失败时按缓存快照恢复。
      qc.setQueriesData<Page<TalentItem>>({ queryKey: ["talents"] }, (old) =>
        old
          ? {
              ...old,
              items: old.items.map((item) =>
                item.id === id ? { ...item, stage } : item,
              ),
            }
          : old,
      );
      return { snapshots };
    },
    onError: (error: unknown, { id }, context) => {
      context?.snapshots.forEach(([key, value]) => qc.setQueryData(key, value));
      setStageError((prev) => ({
        ...prev,
        [id]: error instanceof ApiError ? error.message : "状态更新失败",
      }));
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["talents"] });
      qc.invalidateQueries({ queryKey: ["recruitment", "dashboard"] });
    },
  });

  const deleteTalent = useMutation({
    mutationFn: (id: string) =>
      fetchJSON(`/api/talents/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["talents"] });
    },
  });

  const handleDelete = async (t: TalentItem) => {
    await confirm({
      title: "删除候选人?",
      description: `将删除「${t.name}」及其名下 ${t.resume_count} 份简历、面试与备注,此操作不可恢复。`,
      confirmLabel: "删除",
      tone: "danger",
    });
    deleteTalent.mutate(t.id);
  };

  const params = {
    blacklisted: blacklistOnly || undefined,
    job_id: jobFilter || undefined,
    stage: stageFilter || undefined,
    delivery_from: deliveryFrom || undefined,
    delivery_to: deliveryTo || undefined,
  };

  const { data, isLoading, page, pageCount, total, goto, reset, q, setQ } =
    usePagedQuery<TalentItem>({
      key: ["talents"],
      url: "/api/talents",
      params,
    });

  const [inputQ, setInputQ] = useState(q);
  useEffect(() => {
    setInputQ(q);
  }, [q]);

  useEffect(() => {
    reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [blacklistOnly, jobFilter, stageFilter, deliveryFrom, deliveryTo]);

  const { data: jobPage } = useQuery({
    queryKey: ["jobs", "talent-filter"],
    queryFn: () => fetchJSON<Page<JobOption>>("/api/jobs/?limit=200&offset=0"),
  });

  const items = data?.items ?? [];

  return (
    <main className="p-8 flex flex-col gap-6 max-w-[1200px] mx-auto w-full">
      <div className="flex items-start justify-between gap-4">
        <div className="flex flex-col gap-1.5">
          <h2 className="font-heading font-semibold text-2xl text-[var(--color-text-primary)]">
            人才库
          </h2>
          <p className="text-sm text-[var(--color-text-secondary)] font-body">
            按应聘岗位管理候选人，聚合简历版本、面试历史、岗位匹配、标签、黑名单与备注。
          </p>
        </div>
      </div>

      <section className="bg-white border border-[var(--color-border-subtle)] rounded-2xl overflow-visible">
        <div className="px-6 py-4 border-b border-[var(--color-border-subtle)] flex flex-wrap items-center gap-3">
          <SearchInput
            value={inputQ}
            onChange={(v) => {
              setInputQ(v);
              setQ(v);
            }}
            placeholder="搜索姓名 / 邮箱 / 手机"
            className="w-[280px]"
          />
          <Select
            value={blacklistOnly}
            onChange={setBlacklistOnly}
            placeholder="是否黑名单"
            className="w-[140px]"
            options={[
              { value: "", label: "全部候选人" },
              { value: "true", label: "仅黑名单" },
              { value: "false", label: "排除黑名单" },
            ]}
          />
          <Select
            value={jobFilter}
            onChange={setJobFilter}
            placeholder="应聘岗位"
            className="w-[220px]"
            options={[
              { value: "", label: "全部岗位" },
              ...(jobPage?.items ?? []).map((job) => ({
                value: job.id,
                label: job.title,
              })),
            ]}
          />
          <Select
            value={stageFilter}
            onChange={setStageFilter}
            placeholder="面试状态"
            className="w-[150px]"
            options={[
              { value: "", label: "全部面试状态" },
              ...STAGE_OPTIONS,
            ]}
          />
          <label className="inline-flex items-center gap-1.5 text-[12px] text-[var(--color-text-secondary)]">
            投递从
            <input
              type="date"
              value={deliveryFrom}
              onChange={(e) => setDeliveryFrom(e.target.value)}
              className="h-9 rounded-md border border-[var(--color-border-subtle)] px-2 text-[12px] bg-white"
            />
          </label>
          <label className="inline-flex items-center gap-1.5 text-[12px] text-[var(--color-text-secondary)]">
            至
            <input
              type="date"
              value={deliveryTo}
              onChange={(e) => setDeliveryTo(e.target.value)}
              className="h-9 rounded-md border border-[var(--color-border-subtle)] px-2 text-[12px] bg-white"
            />
          </label>
          {(blacklistOnly || jobFilter || stageFilter || deliveryFrom || deliveryTo || q) && (
            <button
              type="button"
              onClick={() => {
                setBlacklistOnly("");
                setJobFilter("");
                setStageFilter("");
                setDeliveryFrom("");
                setDeliveryTo("");
                setQ("");
                setInputQ("");
              }}
              className="inline-flex items-center gap-1 text-[12px] text-[var(--color-text-secondary)] font-body hover:text-[var(--color-text-primary)]"
            >
              <X className="w-3.5 h-3.5" />
              清空筛选
            </button>
          )}
          <span className="ml-auto text-[12px] text-[var(--color-text-tertiary)] font-body">
            共 {total} 人
          </span>
        </div>

        {isLoading ? (
          <div className="p-12 text-center text-sm text-[var(--color-text-tertiary)] font-body">
            加载中…
          </div>
        ) : items.length === 0 ? (
          <Empty
            icon={Users}
            title="还没有候选人"
            description="先在简历库上传简历,候选人会自动沉淀到这里。"
          />
        ) : (
          <>
            <table className="w-full text-[13px] font-body">
              <thead className="text-[12px] uppercase tracking-wider text-[var(--color-text-tertiary)] bg-[var(--color-bg-canvas)]">
                <tr>
                  <th className="text-left px-6 py-2.5 font-medium">候选人</th>
                  <th className="text-left px-4 py-2.5 font-medium">应聘岗位</th>
                  <th className="text-left px-4 py-2.5 font-medium">标签</th>
                  <th className="text-left px-4 py-2.5 font-medium">最近活动</th>
                  <th className="text-left px-4 py-2.5 font-medium">投递时间</th>
                  <th className="text-left px-4 py-2.5 font-medium">简历 / 面试</th>
                  <th className="text-left px-4 py-2.5 font-medium">最高匹配</th>
                  <th className="text-left px-4 py-2.5 font-medium">面试状态</th>
                  <th className="text-left px-4 py-2.5 font-medium">档案状态</th>
                  <th className="text-right px-6 py-2.5 font-medium">操作</th>
                </tr>
              </thead>
              <tbody>
                {items.map((t) => (
                  <tr
                    key={t.id}
                    className="border-t border-[var(--color-border-row)] hover:bg-[var(--color-bg-muted)]"
                  >
                    <td className="px-6 py-3">
                      <Link
                        to={`/talents/${t.id}`}
                        className="flex items-center gap-3 min-w-0"
                      >
                        <div className="w-9 h-9 rounded-full bg-[var(--color-bg-subtle)] flex items-center justify-center shrink-0 text-[12px] font-heading font-semibold text-[var(--color-text-primary)]">
                          {cleanPersonName(t.name).slice(0, 2)}
                        </div>
                        <div className="flex flex-col gap-0.5 min-w-0">
                          <span className="font-medium text-[var(--color-text-primary)] truncate">
                            {cleanPersonName(t.name)}
                          </span>
                          <span className="text-[12px] text-[var(--color-text-tertiary)] truncate">
                            {t.display_email ?? "—"}
                            {t.display_phone ? ` · ${t.display_phone}` : ""}
                          </span>
                        </div>
                      </Link>
                    </td>
                    <td className="px-4 py-3 text-[var(--color-text-secondary)]">
                      {t.applied_job_title || t.job_title || t.city || t.salary || t.work_years ? (
                        <div className="flex flex-col gap-0.5 min-w-0">
                          {t.applied_job_id ? (
                            <Link
                              to={`/jobs/${t.applied_job_id}`}
                              className="inline-flex items-center gap-1 text-[13px] font-medium text-[var(--color-text-primary)] hover:underline truncate"
                            >
                              <Briefcase className="w-3.5 h-3.5 shrink-0" />
                              {t.applied_job_title ?? t.job_title ?? "未命名岗位"}
                            </Link>
                          ) : (
                            <span className="text-[13px] text-[var(--color-text-primary)] truncate">
                              {t.job_title ?? "—"}
                            </span>
                          )}
                          <span className="text-[12px] text-[var(--color-text-tertiary)] truncate">
                            {[t.city, t.salary, t.work_years].filter(Boolean).join(" · ") || "岗位信息待完善"}
                          </span>
                        </div>
                      ) : (
                        <span className="text-[12px] text-[var(--color-text-tertiary)]">—</span>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex flex-wrap gap-1">
                        {t.tags.length === 0 && (
                          <span className="text-[12px] text-[var(--color-text-tertiary)]">
                            —
                          </span>
                        )}
                        {t.tags.slice(0, 3).map((tag) => (
                          <span
                            key={tag}
                            className="px-1.5 py-0.5 rounded text-[12px] bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]"
                          >
                            {tag}
                          </span>
                        ))}
                        {t.tags.length > 3 && (
                          <span className="text-[12px] text-[var(--color-text-tertiary)]">
                            +{t.tags.length - 3}
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="px-4 py-3 text-[var(--color-text-secondary)] whitespace-nowrap">
                      {t.last_active_at ? formatRelative(t.last_active_at) : "—"}
                    </td>
                    <td className="px-4 py-3 text-[var(--color-text-secondary)] whitespace-nowrap">
                      <div className="flex flex-col gap-0.5">
                        <span>{t.delivery_at ? formatRelative(t.delivery_at) : "—"}</span>
                        <span className="text-[12px] text-[var(--color-text-tertiary)] truncate max-w-[180px]">
                          {t.source_email ?? "来源邮箱 —"}
                        </span>
                      </div>
                    </td>
                    <td className="px-4 py-3 text-[var(--color-text-secondary)] whitespace-nowrap">
                      {t.resume_count} 份简历 / {t.interview_count} 次面试
                      {t.last_interview_status && (
                        <span className="ml-1 text-[12px] text-[var(--color-text-tertiary)]">
                          (最近{STATUS_LABEL[t.last_interview_status] ?? t.last_interview_status})
                        </span>
                      )}
                    </td>
                    <td className="px-4 py-3 text-[var(--color-text-secondary)]">
                      {t.top_match_job_title ? (
                        <>
                          <span className="font-mono text-[var(--color-text-primary)]">
                            {t.top_match_score}
                          </span>
                          <span className="ml-1 text-[12px] text-[var(--color-text-tertiary)]">
                            · {t.top_match_job_title}
                          </span>
                        </>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="px-4 py-3 min-w-[150px]">
                      {canSetStage ? (
                        <div className="flex flex-col gap-1">
                          <Select
                            value={t.stage}
                            onChange={(stage) =>
                              setTalentStage.mutate({ id: t.id, stage })
                            }
                            options={STAGE_OPTIONS}
                            disabled={
                              setTalentStage.isPending &&
                              setTalentStage.variables?.id === t.id
                            }
                            className="w-[140px]"
                            trailing={
                              <span
                                className={`w-2 h-2 rounded-full shrink-0 ${stageBadgeClass(t.stage)}`}
                                aria-hidden="true"
                              />
                            }
                          />
                          {stageError[t.id] && (
                            <span className="text-[12px] text-[var(--color-danger)] max-w-[140px]">
                              {stageError[t.id]}
                            </span>
                          )}
                        </div>
                      ) : (
                        <span
                          className={`inline-flex px-2 py-1 rounded text-[12px] font-medium ${stageBadgeClass(t.stage)}`}
                        >
                          {STAGE_LABEL[t.stage] ?? t.stage}
                        </span>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      {t.is_blacklisted ? (
                        <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[12px] font-medium bg-[var(--color-danger-soft)] text-[var(--color-danger)]">
                          <Ban className="w-3 h-3" />
                          黑名单
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[12px] font-medium bg-[var(--color-success-soft)] text-[var(--color-success)]">
                          <CheckCircle2 className="w-3 h-3" />
                          活跃
                        </span>
                      )}
                    </td>
                    <td className="px-6 py-3 text-right">
                      <button
                        type="button"
                        onClick={() => handleDelete(t)}
                        disabled={deleteTalent.isPending}
                        title="删除候选人"
                        className="inline-flex items-center gap-1 text-[12px] text-[var(--color-text-tertiary)] hover:text-[var(--color-danger)] transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                        删除
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <div className="border-t border-[var(--color-border-subtle)]">
              <Pagination
                page={page}
                pageCount={pageCount}
                total={total}
                pageSize={PAGE_SIZE}
                onChange={goto}
              />
            </div>
          </>
        )}
      </section>
    </main>
  );
}
