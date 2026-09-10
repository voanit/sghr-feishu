/** 日期格式化:仅 M0/M1 用,简单本地化即可。后期换 dayjs/date-fns。 */
export function formatRelative(iso: string): string {
  const t = new Date(iso).getTime();
  const now = Date.now();
  const diff = now - t;
  if (diff < 0) return "刚刚";
  if (diff < 60_000) return "刚刚";
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`;
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)} 小时前`;
  if (diff < 7 * 86_400_000) return `${Math.floor(diff / 86_400_000)} 天前`;
  return new Date(iso).toLocaleDateString("zh-CN", {
    year: "2-digit",
    month: "2-digit",
    day: "2-digit",
  });
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

const LEVEL_LABEL: Record<string, string> = {
  entry: "入门",
  intermediate: "精通",
  advanced: "高级",
};

export function levelLabel(lv: string): string {
  return LEVEL_LABEL[lv] ?? lv;
}

/**
 * 候选人姓名清洗:原始 name 形如「【python高级开发工程师 北京 30 50K】张卓 5年」,
 * 其中【…】是简历解析时按文件名写入的岗位/城市/薪资前缀(用于自动分组),
 * 末尾「N年 / 一年以内」是工作年限。展示层只取真人姓名「张卓」。
 * 非破坏式:不改数据库,只用于前端展示,自动分组功能仍依赖原始字段。
 */
export function cleanPersonName(raw: string | null | undefined): string {
  if (!raw) return "";
  let s = raw.trim();
  // 去掉开头的【岗位 城市 薪资】前缀(允许前缀前/后有空格)
  s = s.replace(/^\s*【[^】]*】\s*/, "");
  // 去掉末尾的工作年限(4年 / 22年 / 一年以内 等)
  s = s.replace(/\s*(一年以[内]*|\d+\s*年.*)$/u, "");
  s = s.trim();
  // 极端情况下清洗后为空,回退到原始值,避免界面显示空白
  return s || raw.trim();
}
