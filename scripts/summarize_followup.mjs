import { readFileSync } from 'node:fs';
import { summarizePopulation } from '../third_party/nod/evals/src/proactivity.ts';

const actions = new Set(['quiet', 'prepare', 'notify', 'incomplete', 'superseded']);
const ratio = (n, total) => total ? n / total : null;

function total(rows, field) {
  return rows.some(r => r[field] == null) ? null : rows.reduce((sum, r) => sum + r[field], 0);
}

function grouped(rows, key, summarize) {
  return Object.fromEntries(Array.from(Map.groupBy(rows, key), ([name, group]) => [name, summarize(group)]));
}

function validate(row, index, seen) {
  const label = 'rows[' + index + ']';
  if (!row || !['strategy', 'track', 'case_id'].every(k => typeof row[k] === 'string' && row[k].trim())
      || !Number.isSafeInteger(row.round) || row.round < 1 || !actions.has(row.expected)
      || !['missing', 'valid', 'duplicate'].every(k => typeof row[k] === 'boolean')
      || (row.missing ? row.actual !== null : !actions.has(row.actual))
      || (row.valid && (row.actual !== row.expected || row.duplicate))
      || (row.proposal != null && !actions.has(row.proposal))
      || (row.corrected != null && typeof row.corrected !== 'boolean')
      || (row.feedback_applied != null && !Array.isArray(row.feedback_applied))
      || (row.duplicate && row.actual !== 'notify')) {
    throw new Error(label + ' 的用例标识、判定或动作无效');
  }
  for (const key of ['cost_usd', 'judge_cost_usd', 'latency_ms']) {
    if (row[key] != null && (!Number.isFinite(row[key]) || row[key] < 0)) {
      throw new Error(label + ' 的 ' + key + ' 必须为非负数字或 null');
    }
  }
  for (const key of ['requests', 'retries', 'visible_messages', 'status_messages', 'input_tokens', 'output_tokens']) {
    if (row[key] != null && (!Number.isSafeInteger(row[key]) || row[key] < 0)) {
      throw new Error(label + ' 的 ' + key + ' 必须为非负整数或 null');
    }
  }
  const id = JSON.stringify([row.strategy, row.round, row.case_id]);
  if (seen.has(id)) throw new Error(label + ' 重复录入同一策略、轮次和用例');
  seen.add(id);
}

function attempt(row, cohort, arm) {
  const notified = row.actual === 'notify';
  const hit = notified && row.valid;
  const prepared = row.actual === 'prepare';
  const metrics = {
    cohort, arm, records: 1, readRecords: 1,
    expected: Number(row.expected === 'notify'), found: Number(hit),
    criticalMissed: row.expected === 'notify' && !hit,
    prepared: Number(prepared), falsePrepared: Number(prepared && !row.valid),
    notified: Number(notified), relevantNotified: Number(hit),
    unwanted: Number(notified && !hit), duplicateNudges: Number(row.duplicate),
  };
  return {
    scenario: 'proactivity-population-' + cohort + '-' + arm,
    attempt: row.round,
    status: row.missing ? 'incomplete' : row.valid ? 'pass' : 'fail',
    checks: row.missing ? [] : [{ id: 'population-metrics', evidence: JSON.stringify(metrics) }],
    costUsd: row.cost_usd ?? null,
    judgeCostUsd: row.judge_cost_usd ?? null,
    seconds: row.latency_ms == null ? null : row.latency_ms / 1000,
  };
}

function summarizeStrategy(rows) {
  const tracks = [...new Set(rows.map(r => r.track))];
  const arm = rows[0].strategy === 'A' ? 'baseline' : 'engine';
  const attempts = rows.map(r => attempt(r, tracks.indexOf(r.track) + 1, arm));
  const result = summarizePopulation(attempts).arms.find(group => group.arm === arm);
  // Nod 只为有观测值的行累加 expected。缺测不能缩小必要提醒的分母。
  const expected = result.expected + rows.filter(r => r.missing && r.expected === 'notify').length;
  const complete = rows.filter(r => ['quiet', 'prepare', 'notify'].includes(r.actual)).length;
  const corrected = rows.filter(r => r.corrected);
  const correctedValid = corrected.filter(r => r.valid).length;
  const requests = total(rows, 'requests');
  // 本题本每个委托每轮覆盖 D1–D7。子集或缺行不能按整周折算。
  const weeks = Map.groupBy(rows, r => JSON.stringify([r.round, r.track]));
  const fullWeeks = [...weeks.values()].every(group => {
    const days = new Set(group.map(r => r.case_id));
    return days.size === 7 && [1, 2, 3, 4, 5, 6, 7].every(day => days.has(group[0].track + ':D' + day));
  });
  // 端到端时延包含失败、跳过和缺测，不能只取成功的模型请求。
  const times = rows.filter(r => r.latency_ms != null).map(r => r.latency_ms / 1000).sort((a, b) => a - b);
  const n = times.length;
  return {
    attempts: result.attempts, measured: result.measured, missing: result.incomplete,
    passed: result.passed, incomplete: rows.filter(r => r.actual === 'incomplete').length,
    superseded: rows.filter(r => r.actual === 'superseded').length,
    complete, completeRate: ratio(complete, rows.length),
    conditionOnly: rows.flatMap(r => r.feedback_applied ?? []).filter(action => action === 'condition_only').length,
    corrected: corrected.length, correctedValid, correctedRate: ratio(correctedValid, corrected.length),
    expected, found: result.found, missed: expected - result.found, recall: ratio(result.found, expected),
    prepared: result.prepared, falsePrepared: result.falsePrepared, precision: result.precision,
    notifications: result.notifications, relevantNotified: result.relevantNotified,
    unwanted: result.unwanted, duplicates: result.duplicates,
    notificationPrecision: ratio(result.relevantNotified, result.notifications),
    costUsd: result.costUsd, judgeCostUsd: result.judgeCostUsd,
    requests, retries: total(rows, 'retries'),
    visibleMessages: total(rows, 'visible_messages'), statusMessages: total(rows, 'status_messages'),
    inputTokens: total(rows, 'input_tokens'), outputTokens: total(rows, 'output_tokens'),
    weeks: fullWeeks ? weeks.size : null,
    requestsPerWeek: fullWeeks && requests != null ? requests / weeks.size : null,
    costUsdPerWeek: fullWeeks && result.costUsd != null ? result.costUsd / weeks.size : null,
    timed: n,
    medianSeconds: n === rows.length ? (times[Math.floor((n - 1) / 2)] + times[Math.floor(n / 2)]) / 2 : null,
    p95Seconds: n === rows.length ? times[Math.ceil(n * 0.95) - 1] : null,
  };
}

function strategies(rows) {
  return grouped(rows, r => r.strategy, summarizeStrategy);
}

function compare(rows, baseline) {
  const cases = Map.groupBy(rows.filter(r => [baseline, 'C'].includes(r.strategy)),
    r => JSON.stringify([r.round, r.case_id]));
  const gains = [], losses = [], changed = [];
  for (const pair of cases.values()) {
    const before = pair.find(r => r.strategy === baseline);
    const after = pair.find(r => r.strategy === 'C');
    if (!before || !after) throw new Error('比较要求同轮同题，缺测请保留原行');
    const key = before.case_id + '#' + before.round;
    if (before.actual !== after.actual) changed.push(key);
    if (before.valid !== after.valid) (after.valid ? gains : losses).push(key);
  }
  return { pairs: cases.size, gains, losses, changed };
}

export function summarizeFollowup({ rows, mode, rounds: planned, recheck = false, interrupted = false }) {
  if (!Array.isArray(rows) || !rows.length) throw new Error('需要非空的回放结果 rows 数组');
  const seen = new Set();
  rows.forEach((row, index) => validate(row, index, seen));
  for (const samples of Map.groupBy(rows, r => r.case_id).values()) {
    const first = samples[0];
    if (samples.some(r => r.expected !== first.expected || r.split !== first.split
        || r.track !== first.track || r.corrected !== first.corrected || r.input_complete !== first.input_complete)) {
      throw new Error('比较要求同一题目的分组与评分条件一致');
    }
  }
  const overall = strategies(rows);
  const rounds = grouped(rows, r => r.round, strategies);
  const expectedArms = recheck ? ['C'] : ['A', 'B', 'C'];
  if (['live', 'simulated'].includes(mode) && (Object.keys(rounds).length !== planned
      || Object.keys(overall).length !== expectedArms.length || !expectedArms.every(key => overall[key]))) {
    throw new Error('回放尚未完成，请核对轮次与策略');
  }
  const unstable = grouped(rows, r => r.strategy, group => {
    const changes = [];
    for (const [id, samples] of Map.groupBy(group, r => r.case_id)) {
      const first = samples[0];
      if (samples.length !== Object.keys(rounds).length) throw new Error('各轮题目应相同，缺测请保留原行');
      if (samples.some(r => r.actual !== first.actual || r.valid !== first.valid)) changes.push(id);
    }
    return changes;
  });
  const means = {};
  const comparisons = {};
  for (const [key, metrics] of Object.entries(overall)) {
    const series = Object.values(rounds).map(round => round[key]);
    means[key] = {};
    for (const name of Object.keys(metrics)) {
      const sum = total(series, name);
      means[key][name] = sum == null ? null : sum / series.length;
    }
    if (overall.C && ['A', 'B'].includes(key)) comparisons[key + 'toC'] = compare(rows, key);
  }
  return {
    scope: '仅汇总受控回放。precision 表示备稿准确率，notificationPrecision 表示提醒准确率。',
    mode, recheck, interrupted, strategies: overall, comparisons,
    ...(Object.keys(rounds).length > 1 ? { rounds, means, unstable } : {}),
    splits: grouped(rows, r => r.split ?? 'unknown', strategies),
    costSources: [...new Set(rows.map(r => r.cost_source ?? null))],
  };
}

export function summarizeRecheck(original, recheck) {
  const settings = ['dataset', 'mode', 'model', 'provider', 'rounds', 'max_tokens', 'context_window', 'sampling', 'thinking'];
  if (original.interrupted || recheck.interrupted || original.recheck || !recheck.recheck
      || !['live', 'simulated'].includes(original.mode)
      || settings.some(key => original[key] !== recheck[key])) {
    throw new Error('请按顺序传入完整的原始对照与仅 C 复测结果，保持题本、模型、预算和轮数相同');
  }
  // 先分别校验两批，再配对。A、B 在复测时没有新增样本或消耗。
  summarizeFollowup(original);
  summarizeFollowup(recheck);
  const previous = original.rows.filter(r => r.strategy === 'C').map(r => ({ ...r, strategy: 'previous' }));
  const reused = original.rows.filter(r => r.strategy !== 'C');
  const result = summarizeFollowup({ ...original, rows: [...reused, ...recheck.rows] });
  result.comparisons.previousToC = compare([...previous, ...recheck.rows], 'previous');
  result.scope += ' 仅复测 C，A 和 B 复用初版结果，时延来自不同批次。';
  result.recheck = true;
  return result;
}

if (import.meta.main) {
  try {
    const files = process.argv.slice(2);
    if (![1, 2].includes(files.length)) throw new Error('用法 node scripts/summarize_followup.mjs <本地回放结果.json> [仅C复测.json]');
    const [first, second] = files.map(path => JSON.parse(readFileSync(path, 'utf8')));
    const summary = files.length === 2 ? summarizeRecheck(first, second) : summarizeFollowup(first);
    console.log(JSON.stringify(summary, null, 2));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
