import type { ContextBudget } from "./types";

const layers = [
  { keys: ["conversation_summary"], zh: "摘要", en: "Summary" },
  { keys: ["long_term_memory", "memory_behavior"], zh: "记忆", en: "Memory" },
  { keys: ["attachment_context"], zh: "附件", en: "Attachments" },
  { keys: ["external_context"], zh: "工具与 MCP", en: "Tools & MCP" },
  { keys: ["knowledge_context"], zh: "知识库", en: "Knowledge base" },
];

export function referenceRows(budget: ContextBudget, english: boolean) {
  return layers.map(({ keys, zh, en }) => {
    const sum = (counts: Record<string, number>) => keys.reduce((total, key) => {
      const count = counts?.[key];
      return Number.isSafeInteger(count) && count >= 0 ? total + count : total;
    }, 0);
    return {
      label: english ? en : zh,
      requested: sum(budget.requested_reference_tokens),
      retained: sum(budget.retained_reference_tokens),
    };
  }).filter(({ requested, retained }) => requested || retained);
}

const replacedStats = new Set([
  "model_context_window", "total_chars_estimate", "total_tokens_estimate",
  "budget_max_total_chars", "budget_max_total_tokens", "summary_chars", "summary_tokens",
  "memory_chars", "attachment_context_chars", "attachment_context_tokens",
  "knowledge_context_chars", "knowledge_context_tokens",
]);

export function showOverviewStat(key: string, budget?: ContextBudget) {
  return !budget || !replacedStats.has(key);
}
