import type { ContextGovernanceInfo } from "./types";

type Stats = Record<string, string>;
const count = (value?: string) =>
  value != null && /^\d+$/.test(value) ? value : undefined;
export function contextReport(
  context?: ContextGovernanceInfo,
  error?: string | null,
) {
  const s: Stats = context?.stats ?? {};
  const budget = context?.details?.context_budget;
  const lines: string[] = [];
  const warnings: string[] = [];
  const turns = count(s.history_complete_turns);
  const first = count(s.history_first_sequence),
    last = count(s.history_last_sequence);
  const boundary = count(s.summary_through_sequence);
  const droppedFrom = count(s.planner_dropped_from_sequence),
    droppedTo = count(s.planner_dropped_through_sequence);
  if (error === "context_summary_rebuilding")
    warnings.push("历史摘要正在恢复，本轮没有使用完整历史。");
  else if (error === "context_summary_rebuild_failed")
    warnings.push("历史摘要恢复失败，早期记录存在缺口。");
  else if (error === "context_budget_exceeded")
    warnings.push("输入超过窗口限制，本轮未完成。");
  else if (
    s.history_gap === "current_turn_only" ||
    s.history_coverage === "current_turn_only"
  )
    warnings.push("仅使用本轮问题，未纳入此前对话。");
  else if (s.history_gap === "unknown" || s.history_coverage === "unknown")
    warnings.push("历史覆盖范围未知。");
  if (error === "tool_runtime_changed")
    warnings.push("工具版本已变化，执行已中断。请先核对现有成果再重新发起。");
  if (error === "memory_scope_changed")
    warnings.push("记忆权限已变化，已停止使用原有内容。");
  if (Number(s.memory_revoked_count) > 0)
    warnings.push("已排除 " + s.memory_revoked_count + " 条失效记忆。");
  if (turns) lines.push("保留 " + turns + " 个完整历史轮次");
  if (first && last)
    lines.push("保留原文序号 " + first + "–" + last + "（含本轮问题）");
  if (boundary)
    lines.push(
      boundary === "0" ? "未使用历史摘要" : "摘要覆盖至序号 " + boundary,
    );
  else if (s.summary_through_sequence != null) lines.push("摘要覆盖边界未知");
  if (Number(s.truncated_history_messages) > 0)
    lines.push("回答时裁剪 " + s.truncated_history_messages + " 条历史消息");
  if (count(s.planner_history_kept) && count(s.planner_history_dropped)) {
    const range =
      droppedFrom && droppedTo && droppedFrom !== "0" && droppedTo !== "0"
        ? "，序号范围 " + droppedFrom + "–" + droppedTo
        : "，序号范围未知";
    lines.push(
      "最近一次规划保留 " +
        s.planner_history_kept +
        " 条历史消息，裁剪 " +
        s.planner_history_dropped +
        " 条" +
        (s.planner_history_dropped === "0" ? "" : range),
    );
  }
  if (
    count(s.planner_window) &&
    count(s.planner_input_tokens) &&
    count(s.planner_output_reserved)
  )
    lines.push(
      "规划窗口 " +
        s.planner_window +
        " Token · 输入 " +
        s.planner_input_tokens +
        " · 预留输出 " +
        s.planner_output_reserved,
    );
  if (budget)
    lines.push(
      "回答窗口 " +
        budget.window +
        " Token · 输入 " +
        budget.input_used +
        " · 预留输出 " +
        budget.output_reserved,
    );
  if (count(s.memory_count)) lines.push("本轮记忆 " + s.memory_count + " 条");
  return { warnings, lines };
}
