export const frequencies = {
  manual: "手动",
  once: "单次",
  daily: "每天",
  weekdays: "周一至周五",
  weekly: "每周",
};
export const days = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
export type Frequency = keyof typeof frequencies;
export type FollowupSpec = {
  criteria: string;
  prior_decision: string;
  calendar_review?: boolean;
};
export type Plan = {
  handoff?: boolean;
  id: string;
  title: string;
  goal: string;
  status: "draft" | "active" | "paused" | "cancelled";
  project_id: string | null;
  source_conversation_id: string | null;
  conversation_id: string | null;
  schedule: Frequency;
  file_ids: string[];
  network: boolean;
  public_query: string | null;
  urls: string[];
  delivery: Delivery;
  followup_spec?: FollowupSpec;
  followup_enabled?: boolean;
  report_file_id: string | null;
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
  if (plan.delivery === "followup" && plan.status === "paused")
    return "已暂停跟进";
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
export function planTiming(plan: Plan) {
  if (
    plan.delivery === "followup" &&
    plan.schedule === "manual" &&
    plan.status === "active"
  )
    return nextTime(plan);
  return calendar(plan) + " · " + nextTime(plan);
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
export const deliveries = {
  conversation: "专属会话答复",
  attachment: "私有附件",
  report: "替换项目报告",
  followup: "持续跟进",
};
export type Delivery = keyof typeof deliveries;
export function researchInput(data: FormData, fileIds: FormDataEntryValue[]) {
  const delivery = String(data.get("delivery")) as Delivery;
  const network = data.has("network");
  let followup_spec: FollowupSpec | undefined;
  if (delivery === "followup") {
    const criteria = String(data.get("criteria") || "").trim();
    const prior_decision = String(data.get("prior_decision") || "").trim();
    if (!criteria) throw Error("请填写什么变化值得提醒。");
    if (!fileIds.length && !network)
      throw Error("请选择工作区资料或指定公开主题。");
    followup_spec = { criteria, prior_decision };
    if (data.has("calendar_review")) followup_spec.calendar_review = true;
  }
  const report_file_id =
    delivery === "report" ? String(data.get("target") || "") : null;
  if (delivery === "report" && !report_file_id)
    throw Error("请选择要替换的 Markdown 报告。");
  if (report_file_id && fileIds.includes(report_file_id))
    throw Error("报告目标不能同时作为输入文件。");
  const public_query = network
    ? String(data.get("public_query") || "").trim()
    : null;
  const urls = network
    ? String(data.get("urls") || "")
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean)
    : [];
  if (network && !public_query) throw Error("请填写允许发送的公开主题。");
  if (urls.length > 8) throw Error("最多允许 8 个公开来源。");
  for (const value of urls) {
    let url: URL;
    try {
      url = new URL(value);
    } catch {
      throw Error("请输入完整的 HTTPS 地址，每行一个。");
    }
    if (
      url.protocol !== "https:" ||
      url.username ||
      url.password ||
      url.search ||
      url.hash
    )
      throw Error("请提供不含凭据、查询参数和片段的公开 HTTPS 地址。");
  }
  return {
    delivery,
    report_file_id,
    network,
    public_query,
    urls,
    ...(followup_spec && { followup_spec }),
  };
}
export type Grant = {
  id: string;
  task_id: string;
  action: string;
  resource_id: string;
  max_uses: number;
  used: number;
  expires_at: string;
  recipient: string;
  revoked_at: string | null;
};
export function grantState(grant: Grant, now: number) {
  if (grant.revoked_at) return "已撤销";
  if (!(Date.parse(grant.expires_at) > now)) return "已过期";
  if (grant.used >= grant.max_uses) return "已用完";
  return "有效";
}
