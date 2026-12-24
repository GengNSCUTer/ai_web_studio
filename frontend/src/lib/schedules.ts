export const frequencies = {
  manual: "手动",
  once: "单次",
  daily: "每天",
  weekdays: "周一至周五",
  weekly: "每周",
};
export const days = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
export type Frequency = keyof typeof frequencies;
export type Plan = {
  id: string;
  title: string;
  goal: string;
  status: "draft" | "active" | "paused" | "cancelled";
  project_id: string | null;
  source_conversation_id: string | null;
  conversation_id: string | null;
  schedule: Frequency;
  file_ids: string[];
  timezone: string;
  at: string | null;
  weekday: number | null;
  once_at: string | null;
  next_run_at: string | null;
  progress: string;
  recent_runs?: {
    run_id: string;
    status: string;
    created_at: string;
    scheduled_at: string | null;
  }[];
};
export function calendar(plan: Pick<Plan, "schedule" | "at" | "weekday">) {
  const label =
    plan.schedule === "weekly" && plan.weekday !== null
      ? "每" + days[plan.weekday]
      : frequencies[plan.schedule];
  return [label, plan.at].filter(Boolean).join(" ");
}
export function nextTime(plan: Plan) {
  if (plan.status === "cancelled") return "已停止触发";
  if (plan.status === "paused") return "已暂停自动触发";
  if (plan.schedule === "manual") return "仅手动触发";
  if (!plan.next_run_at) return "暂无下次触发";
  return (
    "下次 " +
    new Date(plan.next_run_at).toLocaleString("zh-CN", {
      timeZone: plan.timezone,
      dateStyle: "medium",
      timeStyle: "short",
    }) +
    " · " +
    (plan.timezone === "Asia/Shanghai" ? "北京时间" : plan.timezone)
  );
}
export function inFlight(plan: Plan) {
  return !!plan.recent_runs?.some((run) =>
    [
      "queued",
      "running",
      "waiting_tool",
      "waiting_approval",
      "cancel_requested",
    ].includes(run.status),
  );
}
