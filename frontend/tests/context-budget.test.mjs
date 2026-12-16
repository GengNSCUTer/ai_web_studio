import assert from "node:assert/strict";
import { test } from "node:test";
import { referenceRows, showOverviewStat } from "../src/lib/context-budget.ts";

const budget = {
  requested_reference_tokens: {
    conversation_summary: 30, long_term_memory: 20, memory_behavior: 4,
    attachment_context: 100, external_context: 22, knowledge_context: 40,
  },
  retained_reference_tokens: {
    conversation_summary: 30, memory_behavior: 3, long_term_memory: 11,
    external_context: 20, knowledge_context: 12,
  },
};

test("中英文按来源汇总记忆，未保留的附件显示为零", () => {
  assert.deepEqual(referenceRows(budget, false), [
    { label: "摘要", requested: 30, retained: 30 },
    { label: "记忆", requested: 24, retained: 14 },
    { label: "附件", requested: 100, retained: 0 },
    { label: "工具与 MCP", requested: 22, retained: 20 },
    { label: "知识库", requested: 40, retained: 12 },
  ]);
  assert.deepEqual(referenceRows(budget, true).map(row => row.label),
    ["Summary", "Memory", "Attachments", "Tools & MCP", "Knowledge base"]);
});

test("不展示未知来源、原文、无效计数或空行", () => {
  assert.deepEqual(referenceRows({
    requested_reference_tokens: { private: 50, attachment_context: "原文", memory_behavior: -1 },
    retained_reference_tokens: { knowledge_context: 0, external_context: 2.5 },
  }, false), []);
});

test("历史统计保留，新预算移除重复项并保留其他诊断", () => {
  for (const key of ["model_context_window", "total_tokens_estimate", "attachment_context_tokens", "budget_max_total_tokens"]) {
    assert.equal(showOverviewStat(key), true);
    assert.equal(showOverviewStat(key, budget), false);
  }
  assert.equal(showOverviewStat("attachment_chunks_selected", budget), true);
});
