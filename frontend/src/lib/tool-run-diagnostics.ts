import type { ContextDiagnosticDetails, ToolRunMode, ToolTraceEvent } from './types';

type Language = 'zh-CN' | 'en-US';
type Labels = Record<string, [string, string]>;

const modes: Record<ToolRunMode, [string, string]> = {
  auto: ['自动选择', 'Auto'],
  quick_chat: ['快速对话', 'Quick chat'],
  guided_research: ['研究模式', 'Guided research'],
  workspace_review: ['工作区审阅', 'Workspace review'],
  edit_proposal: ['编辑提案', 'Edit proposal'],
};

const reasons: Labels = {
  dependency_blocked: ['前置条件未满足', 'Prerequisites not met'],
  waiting_approval: ['等待用户审批', 'Awaiting approval'],
  tool_cancelled: ['工具执行已取消', 'Tool run cancelled'],
  agent_clarify: ['任务要求需要澄清', 'Task needs clarification'],
  agent_planning_tokens_exhausted: ['已达到规划用量上限', 'Planning token limit reached'],
  agent_required_context_exhausted: ['规划所需内容超出上下文限制', 'Required context exceeds the planning limit'],
  agent_evidence_stale: ['证据已过期', 'Evidence is out of date'],
  partial_result_available: ['仅部分工具结果可用', 'Only some tool results are usable'],
  all_tool_branches_failed: ['所有工具分支均执行失败', 'All tool branches failed'],
  no_evidence_or_error: ['未获得新证据，也未收到错误信息', 'No new evidence or errors reported'],
  completed: ['工具阶段已结束', 'Tool phase ended'],
  no_tool_needed: ['无需调用工具', 'No tools needed'],
  agent_no_progress: ['未取得新进展，已停止补证', 'Stopped because no new evidence was found'],
  task_evidence_incomplete: ['证据不足，部分要求未能核实', 'Insufficient evidence to verify all requirements'],
  action_scope_denied: ['操作超出授权范围', 'Action outside the authorized scope'],
  tool_round_budget_exhausted: ['已达到规划轮数上限', 'Planning round limit reached'],
  tool_call_budget_exhausted: ['已达到工具调用上限', 'Tool call limit reached'],
  tool_replan_budget_exhausted: ['已达到重新规划上限', 'Replanning limit reached'],
  tool_wall_clock_budget_exhausted: ['工具运行超时', 'Tool run timed out'],
  tool_planning_unavailable: ['工具规划暂不可用', 'Tool planning unavailable'],
  agent_invalid_plan: ['工具计划无效', 'Invalid tool plan'],
  tool_confirmation_resolved: ['工具确认已处理', 'Tool confirmation resolved'],
};

const actions: Labels = {
  finalize_partial: ['基于现有证据给出部分答复', 'Partial answer based on available evidence'],
  finalize: ['汇总结果并回答', 'Answer using the collected results'],
  clarify: ['需要补充信息', 'More information needed'],
  wait: ['等待工具结果或确认', 'Waiting for tool results or confirmation'],
  replan: ['根据进展调整计划，继续补证', 'Adjust the plan and gather more evidence'],
  stop: ['工具运行已结束', 'Tool run ended'],
};

function translate(labels: Labels, key: string | undefined, language: Language) {
  if (key && Object.hasOwn(labels, key)) return labels[key][language === 'zh-CN' ? 0 : 1];
}

export function shouldReplan(event: Pick<ToolTraceEvent, 'next_action' | 'need_more_rounds'>) {
  // 规划器的意愿可能与实际决策不同，仅旧记录缺少决策时参考它。
  return event.next_action == null ? event.need_more_rounds === true : event.next_action === 'replan';
}

function endReason(reason: string, language: Language, calls?: number) {
  if (reason === 'no_tool_needed' && calls != null && calls > 0) {
    return language === 'zh-CN' ? '无需继续调用工具' : 'No further tool calls needed';
  }
  return translate(reasons, reason, language);
}

export function traceReason(reason: string, language: Language, calls?: number) {
  return endReason(reason, language, calls) ?? (/^[\w.-]+_[\w.-]+$/.test(reason)
    ? (language === 'zh-CN' ? '其他原因' : 'Other reason') : reason);
}

export function toolRunCards(details: ContextDiagnosticDetails | null | undefined, language: Language) {
  const budget = details?.tool_run_budget;
  const zh = language === 'zh-CN';
  const cards: { key: string; label: string; value: string }[] = [];
  function add(key: string, label: string, value?: string | number) {
    if (value != null && value !== '') cards.push({ key, label, value: String(value) });
  }
  add('mode', zh ? '工具运行模式' : 'Tool run mode', translate(modes, budget?.mode ?? details?.tool_run_policy?.mode, language));
  if (!budget) return cards;
  const { planning_rounds_used: rounds, tool_calls_used: calls, target_planning_rounds: roundTarget,
    target_tool_calls: callTarget, terminal_reason: reason, next_action: action } = budget;
  add('rounds', zh ? '已规划轮数' : 'Planning rounds used', rounds);
  add('calls', zh ? '已调用工具次数' : 'Tool calls made', calls);
  // 仅达到目标不能证明工具已继续补证。
  const extended = (roundTarget != null && rounds != null && rounds > roundTarget)
    || (callTarget != null && calls != null && calls > callTarget);
  if (extended) add('extended', zh ? '补证记录' : 'Evidence gathering',
    zh ? '已根据进展继续补证' : 'Continued checking for evidence');
  if (reason) add('reason', zh ? '结束原因' : 'End reason', endReason(reason, language, calls)
    ?? (zh ? '其他原因' : 'Other reason'));
  if (action !== 'stop' || !reason) add('action', zh ? '处理方式' : 'Next step', translate(actions, action, language));
  return cards;
}
