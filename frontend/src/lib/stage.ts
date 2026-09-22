/**
 * 候选人招聘阶段（人工维护的面试/录用进度）。
 *
 * 取值必须与后端 `app/api/talents.py` 的 ``STAGES`` 保持一致；
 * 该字段与候选人档案状态（active/archived）、单场面试状态互相独立。
 */
export type StageValue =
  | "pending_contact"
  | "contacted"
  | "scheduled"
  | "interviewing"
  | "passed"
  | "rejected"
  | "offer_pending"
  | "onboarded";

export type StageTone = "neutral" | "info" | "warning" | "success" | "danger";

/** 下拉选项（顺序即招聘推进顺序）。 */
export const STAGE_OPTIONS: { value: StageValue; label: string }[] = [
  { value: "pending_contact", label: "待沟通" },
  { value: "contacted", label: "已沟通" },
  { value: "scheduled", label: "已约面" },
  { value: "interviewing", label: "面试中" },
  { value: "passed", label: "已通过" },
  { value: "rejected", label: "已淘汰" },
  { value: "offer_pending", label: "待入职" },
  { value: "onboarded", label: "已入职" },
];

export const STAGE_LABEL: Record<string, string> = Object.fromEntries(
  STAGE_OPTIONS.map((o) => [o.value, o.label]),
);

/** 阶段对应的展示色调，用于列表和详情页的徽标。 */
export const STAGE_TONE: Record<string, StageTone> = {
  pending_contact: "neutral",
  contacted: "info",
  scheduled: "info",
  interviewing: "warning",
  passed: "success",
  rejected: "danger",
  offer_pending: "warning",
  onboarded: "success",
};

/** 徽标 class：不同色调映射到既有设计 token。 */
export function stageBadgeClass(stage: string): string {
  switch (STAGE_TONE[stage]) {
    case "success":
      return "bg-[var(--color-success-soft)] text-[var(--color-success)]";
    case "danger":
      return "bg-[var(--color-danger-soft)] text-[var(--color-danger)]";
    case "warning":
      return "bg-[var(--color-warning-soft)] text-[var(--color-warning-text)]";
    case "info":
      return "bg-[var(--color-info-soft)] text-[var(--color-info)]";
    default:
      return "bg-[var(--color-bg-subtle)] text-[var(--color-text-secondary)]";
  }
}

/** 状态下拉中的圆点使用实色，避免浅色背景在白色控件中辨识度不足。 */
export function stageDotClass(stage: string): string {
  switch (STAGE_TONE[stage]) {
    case "success":
      return "bg-[var(--color-success)]";
    case "danger":
      return "bg-[var(--color-danger)]";
    case "warning":
      return "bg-[var(--color-warning)]";
    case "info":
      return "bg-[var(--color-info)]";
    default:
      return "bg-[var(--color-text-secondary)]";
  }
}
