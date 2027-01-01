const labels: Record<string, string> = {
  queued: "进入队列",
  running: "开始执行",
  waiting_tool: "等待工具结果",
  resumed: "等待结束，重新排队",
  requeued: "中断后重新排队",
  background: "转入后台",
  cancel_requested: "收到停止请求",
  cancelled: "已停止",
  interrupted: "运行中断",
  expired: "运行超时",
  failed: "运行失败",
  succeeded: "运行完成",
  generate: "开始生成回答",
  review: "开始复核回答",
  decided: "确定下一步",
  team_board: "协作进度",
  observed: "核对工具结果",
  resolved: "核对等待结果",
  final: "核对最终保留的证据",
  repair_scheduled: "准备修正工具计划",
  repair_repaired: "已修正工具计划",
  repair_exhausted: "工具计划修正未成功",
  tool_call_start: "开始调用工具",
  tool_succeeded: "工具调用成功",
  tool_call_error: "工具调用失败",
  tool_call_timeout: "工具调用超时",
  tool_result_reused: "复用已保存的工具结果",
  retry_empty: "模型未输出，已预留补试",
  retry_busy: "模型服务繁忙，已预留补试",
  provider_usage: "本次请求用量",
};

const checks: Record<string, string> = {
  resource: "资料读取",
  preview: "修改预览",
  approval: "获批写入",
  artifact: "成果文件",
  date_coverage: "日期覆盖",
  page_coverage: "分页覆盖",
  group_count: "分组数量",
  group_evidence: "分组证据",
  tool: "工具结果",
};

const replans: Record<string, string> = {
  tool_failed: "工具调用失败",
  duplicate: "重复调用",
  no_evidence: "没有可用证据",
  missing_evidence: "必要证据仍有缺项",
};

const reasons: Record<string, string> = {
  invalid_arguments: "参数不符合要求",
  invalid_json: "返回格式错误",
  invalid_plan: "计划无效",
  output_limit: "达到输出上限",
  native_unsupported: "模型不支持原生工具调用",
};

const actions: Record<string, string> = {
  call: "调用工具",
  team: "安排协作分工",
  context: "补查上下文",
  inspect: "检查资料",
  discover: "查找工具",
  finish: "结束规划",
  clarify: "需要澄清",
};

const interruptions: Record<string, string> = {
  worker_lease_expired: "执行租约失效",
  run_total_timeout: "超过总时限",
  queue_timeout: "排队超时",
  agent_policy_denied: "执行策略未允许本次操作",
};

const limits: Record<string, string> = {
  stagnant_rounds: "连续多轮未取得进展",
  no_progress_at_target: "达到常规目标后未取得新进展",
  duplicate_calls: "重复调用且没有新进展",
  insufficient_round_time: "剩余时间不足以继续一轮",
  tool_wall_clock_budget_exhausted: "工具执行时间已用完",
  tool_round_budget_exhausted: "工具轮数已用完",
  tool_call_budget_exhausted: "工具调用次数已用完",
  tool_replan_budget_exhausted: "重新规划次数已用完",
};

const counts = {
  team_total: "子任务",
  team_completed: "已完成",
  team_running: "执行中",
  team_issues: "失败或阻断",
  team_cancelled: "已取消",
  work_claimed: "已领取待查",
  work_checked: "已独立核查",
  pending_verify_count: "待复核线索",
  recheck_read_count: "独立补查",
  elapsed_ms: "耗时",
  sources_count: "来源",
  tool_calls: "累计调用",
  observed_sources: "来源",
  compactions: "累计压缩",
  input_tokens: "输入 Token",
  output_tokens: "输出 Token",
  cached_input_tokens: "缓存命中 Token",
  cache_creation_input_tokens: "缓存写入 Token",
};

type Item = {
  sequence: number;
  created_at: string;
  type: string;
  reason?: string;
  action?: string;
  error_code?: string;
  round?: number;
  replan_reason?: string;
  limit_reason?: string;
  goal_steps?: { kind: string; status: "verified" | "unverified" }[];
  goal_steps_total?: number;
  goal_steps_verified?: number;
} & Partial<Record<keyof typeof counts, number>>;

export type TimelinePage = {
  items: Item[];
  next_after: number | null;
  pruned_through: number;
  last_event_id: number;
};

export function describe(item: Item) {
  const parts = [Object.hasOwn(labels, item.type) ? labels[item.type] : "运行事件"];
  if (Number.isInteger(item.round)) parts.unshift(`第 ${item.round} 轮`);
  if (item.action && Object.hasOwn(actions, item.action))
    parts.push(actions[item.action]);
  if (item.error_code && Object.hasOwn(interruptions, item.error_code))
    parts.push(interruptions[item.error_code]);
  if (item.reason && Object.hasOwn(reasons, item.reason))
    parts.push(reasons[item.reason]);
  for (const key of Object.keys(counts) as (keyof typeof counts)[]) {
    if ((key === "tool_calls" || key === "compactions") && item[key] === 0) continue;
    if (Number.isInteger(item[key]))
      parts.push(`${counts[key]} ${item[key]}${key === "elapsed_ms" ? " 毫秒" : ""}`);
  }
  if (item.goal_steps_total && Number.isInteger(item.goal_steps_verified))
    parts.push(`已核验 ${item.goal_steps_verified}/${item.goal_steps_total}`);
  if (item.replan_reason && Object.hasOwn(replans, item.replan_reason))
    parts.push(`重新规划（${replans[item.replan_reason]}）`);
  if (item.limit_reason && Object.hasOwn(limits, item.limit_reason))
    parts.push(limits[item.limit_reason]);
  return parts.join(" · ");
}

export function latestGoals(items: Item[]) {
  // 每个节点独立判断。裁剪或接管后不能继承之前已核验的状态。
  const snapshot = items.findLast((item) => item.goal_steps !== undefined || item.type === "requeued");
  if (!snapshot?.goal_steps?.length) return null;
  const { goal_steps: steps, goal_steps_total: total, goal_steps_verified: verified } = snapshot;
  if (!total || verified === undefined || !steps.every((step) => Object.hasOwn(checks, step.kind)))
    return null;
  const rows = steps.map((step) => ({
    name: checks[step.kind],
    checked: step.status === "verified",
  }));
  const missing = rows.filter((item) => !item.checked).map((item) => item.name);
  const names = Array.from(new Set(missing));
  const omitted = total - verified > missing.length || names.length > 3;
  return {
    sequence: snapshot.sequence,
    final: snapshot.type === "final",
    rows,
    total,
    verified,
    missing: names.slice(0, 3).join("、") + (names.length && omitted ? "等" : ""),
  };
}

export function mergePage(previous: TimelinePage | undefined, page: TimelinePage, after: number): TimelinePage {
  if (page.next_after !== null && !(page.next_after > after && page.next_after <= page.last_event_id))
    throw Error("无效的轨迹游标");
  const items = after && previous
    ? previous.items.filter((item) => item.sequence > page.pruned_through)
    : [];
  let cursor = Math.max(after, page.pruned_through);
  for (const item of page.items) {
    if (item.sequence > cursor && item.sequence <= page.last_event_id) {
      items.push(item);
      cursor = item.sequence;
    }
  }
  return { ...page, items };
}
