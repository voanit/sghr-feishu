import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Select } from "@/components/ui/select";
import { SearchInput } from "@/components/ui/search-input";
import { fetchJSON } from "@/lib/api";

type Job = { id: string; title: string };

/** 简历人工归类共用服务端岗位检索，避免只能关联最早加载的部分岗位。 */
export function JobSelect({
  value,
  selectedTitle,
  onChange,
  disabled,
  standardOnly = false,
}: {
  value: string;
  selectedTitle: string | null;
  onChange: (jobId: string) => void;
  disabled?: boolean;
  standardOnly?: boolean;
}) {
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  useEffect(() => {
    const timer = window.setTimeout(() => setQuery(search.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [search]);
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["jobs", "association-search", query, standardOnly],
    queryFn: () => {
      const params = new URLSearchParams({ limit: "50", q: query });
      if (standardOnly) params.set("standard_only", "true");
      return fetchJSON<{ items: Job[]; total: number }>(`/api/jobs/?${params}`);
    },
  });
  const jobs = data?.items ?? [];
  // 搜索结果可能不包含已关联岗位，按真实 ID 补取名称，不能用简历原始职位冒充。
  const { data: selectedJob } = useQuery({
    queryKey: ["jobs", "association-selected", value],
    queryFn: () => fetchJSON<Job>(`/api/jobs/${value}`),
    enabled: Boolean(value) && !jobs.some((job) => job.id === value) && !selectedTitle,
  });

  return (
    <div className="flex flex-col gap-1.5">
      <SearchInput
        value={search}
        onChange={setSearch}
        placeholder="输入岗位名称，快速查找"
        ariaLabel="搜索可关联岗位"
      />
      <Select
        value={value}
        onChange={onChange}
        options={[
          { value: "", label: "未关联岗位" },
          ...jobs.map((job) => ({ value: job.id, label: job.title })),
          ...(value && !jobs.some((job) => job.id === value)
            ? [{ value, label: selectedJob?.title ?? selectedTitle ?? "已关联岗位" }]
            : []),
        ]}
        placeholder={isLoading ? "岗位加载中…" : "选择真实岗位"}
        disabled={disabled || isLoading || Boolean(error) || search.trim() !== query}
        className="[&>button]:h-8 [&>button]:rounded-md [&>button]:px-2.5 [&>button]:text-[12px]"
      />
      {error ? (
        <span role="alert" className="text-[12px] text-red-600">
          {error instanceof Error ? error.message : "岗位加载失败"}
          <button type="button" onClick={() => void refetch()} className="ml-2 underline">重试</button>
        </span>
      ) : data && data.total > jobs.length ? (
        <span className="text-[12px] text-[var(--color-text-tertiary)]">
          共 {data.total} 个匹配岗位，当前显示前 {jobs.length} 个，请输入更完整的名称缩小范围
        </span>
      ) : query && jobs.length === 0 ? (
        <span className="text-[12px] text-[var(--color-text-tertiary)]">没有匹配的岗位，请更换关键词</span>
      ) : null}
    </div>
  );
}
