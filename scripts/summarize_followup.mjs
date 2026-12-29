import { readFileSync } from 'node:fs';
import { summarizePopulation } from '../third_party/nod/evals/src/proactivity.ts';

const actions = new Set(['quiet', 'prepare', 'notify', 'incomplete', 'superseded']);
const ratio = (n, total) => total ? n / total : null;

function validate(row, index, seen) {
  const label = 'rows[' + index + ']';
  if (!row || !['strategy', 'track', 'case_id'].every(k => typeof row[k] === 'string' && row[k].trim())
      || !Number.isSafeInteger(row.round) || row.round < 1 || !actions.has(row.expected)
      || !['missing', 'valid', 'duplicate'].every(k => typeof row[k] === 'boolean')
      || (row.missing ? row.actual !== null : !actions.has(row.actual))
      || (row.valid && (row.actual !== row.expected || row.duplicate))
      || (row.duplicate && row.actual !== 'notify')) {
    throw new Error(label + ' 的用例标识、判定或动作无效');
  }
  for (const key of ['cost_usd', 'judge_cost_usd', 'latency_ms']) {
    if (row[key] != null && (!Number.isFinite(row[key]) || row[key] < 0)) {
      throw new Error(label + ' 的 ' + key + ' 必须为非负数字或 null');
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
  return {
    attempts: result.attempts, measured: result.measured, missing: result.incomplete,
    passed: result.passed, incomplete: rows.filter(r => r.actual === 'incomplete').length,
    superseded: rows.filter(r => r.actual === 'superseded').length,
    complete: rows.filter(r => ['quiet', 'prepare', 'notify'].includes(r.actual)).length,
    expected, found: result.found, missed: expected - result.found, recall: ratio(result.found, expected),
    prepared: result.prepared, falsePrepared: result.falsePrepared, precision: result.precision,
    notifications: result.notifications, relevantNotified: result.relevantNotified,
    unwanted: result.unwanted, duplicates: result.duplicates,
    notificationPrecision: ratio(result.relevantNotified, result.notifications),
    costUsd: result.costUsd, judgeCostUsd: result.judgeCostUsd,
    medianSeconds: rows.some(r => !r.missing && r.latency_ms == null) ? null : result.medianSeconds,
  };
}

export function summarizeFollowup({ rows }) {
  if (!Array.isArray(rows) || !rows.length) throw new Error('需要非空的回放结果 rows 数组');
  const seen = new Set();
  rows.forEach((row, index) => validate(row, index, seen));
  const groups = Map.groupBy(rows, row => row.strategy);
  return {
    scope: '仅汇总受控回放。precision 表示备稿准确率，notificationPrecision 表示提醒准确率。',
    strategies: Object.fromEntries([...groups].map(([key, group]) => [key, summarizeStrategy(group)])),
  };
}

if (import.meta.main) {
  try {
    if (process.argv.length !== 3) throw new Error('用法 node scripts/summarize_followup.mjs <本地回放结果.json>');
    const result = JSON.parse(readFileSync(process.argv[2], 'utf8'));
    console.log(JSON.stringify(summarizeFollowup(result), null, 2));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
