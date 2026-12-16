import assert from 'node:assert/strict';
import { test } from 'node:test';
import { shouldReplan, toolRunCards, traceReason } from '../src/lib/tool-run-diagnostics.ts';

function values(budget, language = 'zh-CN') {
  return Object.fromEntries(toolRunCards({ tool_run_budget: budget }, language).map(card => [card.key, card.value]));
}

test('legacy usage preserves zero and omits missing counters and limits', () => {
  assert.deepEqual(values({ planning_rounds_used: 0, max_planning_rounds: 15 }), { rounds: '0' });
  assert.deepEqual(values({ tool_calls_used: 3, max_total_tool_calls: 12 }), { calls: '3' });
  assert.deepEqual(toolRunCards(null, 'en-US'), []);
  assert.equal(toolRunCards({ tool_run_policy: { mode: 'quick_chat' } }, 'en-US')[0].value, 'Quick chat');
});

test('only actual usage beyond either target indicates continuation', () => {
  const budget = { planning_rounds_used: 2, target_planning_rounds: 2, tool_calls_used: 3, target_tool_calls: 3 };
  assert.equal(values(budget).extended, undefined);
  assert.match(values({ ...budget, planning_rounds_used: 3 }).extended, /补证/);
  assert.match(values({ ...budget, tool_calls_used: 4 }, 'en-US').extended, /evidence/);
});

for (const language of ['zh-CN', 'en-US']) {
  test(`distinct localized reasons and actions in ${language}`, () => {
    const reasons = ['completed', 'no_tool_needed', 'action_scope_denied', 'agent_no_progress', 'task_evidence_incomplete',
      ...['call', 'round', 'replan', 'wall_clock'].map(kind => `tool_${kind}_budget_exhausted`)];
    const labels = reasons.map(terminal_reason => values({ terminal_reason }, language).reason);
    assert.equal(new Set(labels).size, reasons.length);
    for (const label of labels) assert.match(label, language === 'zh-CN' ? /[一-龥]/ : /^[A-Za-z ]+$/);
    for (const next_action of ['replan', 'wait', 'clarify', 'finalize', 'finalize_partial', 'stop']) {
      const { action } = values({ next_action }, language);
      assert.ok(action && action !== next_action);
    }
    assert.doesNotMatch(JSON.stringify(values({ terminal_reason: 'future_code', next_action: 'future_step' }, language)), /future/);
    assert.equal(traceReason('Existing explanation', language), 'Existing explanation');
  });
}

test('tool phase ending does not imply final approval and respects previous calls', () => {
  for (const [language, ended, unused, done] of [
    ['zh-CN', '工具阶段已结束', '无需调用工具', '无需继续调用工具'],
    ['en-US', 'Tool phase ended', 'No tools needed', 'No further tool calls needed'],
  ]) {
    assert.equal(values({ terminal_reason: 'completed' }, language).reason, ended);
    for (const tool_calls_used of [undefined, 0, 1, 11]) {
      const expected = tool_calls_used ? done : unused;
      assert.equal(values({ terminal_reason: 'no_tool_needed', tool_calls_used }, language).reason, expected);
      assert.equal(traceReason('no_tool_needed', language, tool_calls_used), expected);
    }
  }
});

test('round end uses the actual decision and falls back only for legacy events', () => {
  for (const next_action of ['stop', 'finalize_partial', 'finalize', 'clarify', 'wait', 'unknown']) {
    assert.equal(shouldReplan({ next_action, need_more_rounds: true }), false);
  }
  assert.equal(shouldReplan({ next_action: 'replan', need_more_rounds: false }), true);
  assert.equal(shouldReplan({ need_more_rounds: true }), true);
  assert.equal(shouldReplan({ need_more_rounds: false }), false);
  assert.equal(shouldReplan({}), false);
});

test('tool workflow outcomes are localized in both trace and context', () => {
  for (const [reason, zh, en] of [
    ['partial_result_available', '仅部分工具结果可用', 'Only some tool results are usable'],
    ['all_tool_branches_failed', '所有工具分支均执行失败', 'All tool branches failed'],
    ['no_evidence_or_error', '未获得新证据，也未收到错误信息', 'No new evidence or errors reported'],
  ]) {
    for (const [language, expected] of [['zh-CN', zh], ['en-US', en]]) {
      assert.equal(values({ terminal_reason: reason }, language).reason, expected);
      assert.equal(traceReason(reason, language), expected);
    }
  }
});
