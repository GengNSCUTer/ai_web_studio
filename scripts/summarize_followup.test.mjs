import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { summarizeFollowup, summarizeRecheck } from './summarize_followup.mjs';

function row(track, expected, actual, overrides = {}) {
  return {
    track, case_id: track + ':D1', strategy: 'A', round: 1, expected, actual,
    valid: expected === actual, duplicate: false, missing: actual === null,
    cost_usd: 0, judge_cost_usd: 0, latency_ms: 1000, ...overrides,
  };
}

test('四组样例分别命中、重复、漏报和正确备稿，提醒和备稿独立计分', t => {
  const rows = [
    row('offline', 'notify', 'notify', { cost_usd: 1 }),
    row('online', 'quiet', 'notify', { duplicate: true }),
    row('paper', 'notify', 'quiet', { latency_ms: 3000 }),
    row('upgrade', 'prepare', 'prepare', { latency_ms: 5000 }),
  ];
  const dir = mkdtempSync(join(tmpdir(), 'followup-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, 'results.json');
  writeFileSync(file, JSON.stringify({ rows }));
  const script = fileURLToPath(new URL('./summarize_followup.mjs', import.meta.url));
  const output = execFileSync(process.execPath, [script, file], { cwd: dir, encoding: 'utf8' });
  assert.deepEqual(JSON.parse(output).strategies.A, {
    attempts: 4, measured: 4, missing: 0, passed: 2, incomplete: 0, superseded: 0, complete: 4,
    expected: 2, found: 1, missed: 1, recall: 0.5,
    prepared: 1, falsePrepared: 0, precision: 1,
    notifications: 2, relevantNotified: 1, unwanted: 1, duplicates: 1, notificationPrecision: 0.5,
    costUsd: 1, judgeCostUsd: 0, timed: 4, medianSeconds: 2, p95Seconds: 5,
    completeRate: 1, conditionOnly: 0, corrected: 0, correctedValid: 0, correctedRate: null,
    requests: null, retries: null, visibleMessages: null, statusMessages: null, inputTokens: null, outputTokens: null,
    weeks: null, requestsPerWeek: null, costUsdPerWeek: null,
  });
});

test('缺测仍记必要提醒，来源不全有明确判定，未测费用和延迟保留未知', () => {
  const { A } = summarizeFollowup({ rows: [
    row('offline', 'notify', null, { cost_usd: null, judge_cost_usd: undefined }),
    row('online', 'incomplete', 'incomplete', { cost_usd: 1, latency_ms: null }),
  ] }).strategies;
  assert.equal(A.missing, 1);
  assert.equal(A.incomplete, 1);
  assert.equal(A.measured, 1);
  assert.equal(A.passed, 1);
  assert.equal(A.missed, 1);
  assert.equal(A.recall, 0);
  assert.equal(A.costUsd, null);
  assert.equal(A.judgeCostUsd, null);
  assert.equal(A.medianSeconds, null);
});

test('零分母为 null，真实零值保留，策略分开统计', () => {
  const { A, recorded } = summarizeFollowup({ rows: [
    row('paper', 'quiet', 'quiet', { latency_ms: 0 }),
    row('paper', 'quiet', 'prepare', { strategy: 'recorded' }),
  ] }).strategies;
  assert.equal(A.recall, null);
  assert.equal(A.precision, null);
  assert.equal(A.notificationPrecision, null);
  assert.equal(A.medianSeconds, 0);
  assert.equal(A.costUsd, 0);
  assert.equal(recorded.precision, 0);
  assert.equal(recorded.falsePrepared, 1);
  assert.equal(recorded.notificationPrecision, null);
});

test('拒绝损坏的判定和重复录入，允许独立轮次', () => {
  const sample = row('online', 'notify', 'notify');
  assert.throws(() => summarizeFollowup({ rows: [sample, sample] }), /重复录入/);
  for (const change of [{ valid: 'false' }, { cost_usd: -1 }, { missing: true }, { actual: 'other' }]) {
    assert.throws(() => summarizeFollowup({ rows: [{ ...sample, ...change }] }), /rows\[0\]/);
  }
  const { A } = summarizeFollowup({ rows: [sample, { ...sample, round: 2 }] }).strategies;
  assert.equal(A.found, 2);
});

test('直接读取 Python 回放结果，按策略核对共同指标', () => {
  const replay = fileURLToPath(new URL('./evaluate_followup.py', import.meta.url));
  const result = JSON.parse(execFileSync(process.env.PYTHON || 'python3', [replay], { encoding: 'utf8' }));
  const { strategies } = summarizeFollowup(result);
  for (const [key, counts] of Object.entries(result.counts)) {
    const group = strategies[key];
    assert.equal(group.attempts, counts.total);
    assert.equal(group.measured, counts.total - counts.missing);
    assert.equal(group.passed, counts.valid);
    assert.equal(group.complete, counts.complete);
    assert.equal(group.found, counts.hits);
    assert.equal(group.corrected, counts.corrected);
    assert.equal(group.correctedValid, counts.corrected_valid);
    assert.equal(group.requests, counts.requests);
    assert.equal(group.weeks, 4);
    assert.equal(group.missed, counts.missed);
    assert.equal(group.unwanted, counts.false_positives);
    assert.equal(group.duplicates, counts.duplicates);
    assert.equal(group.prepared, counts.prepared);
    assert.equal(group.recall, counts.recall);
    assert.equal(group.notificationPrecision, counts.notification_precision);
    assert.equal(group.costUsd, counts.cost_usd);
    assert.equal(group.judgeCostUsd, counts.judge_cost_usd);
  }
});

test('完整七天按委托和轮次计费，失败也计重试、请求、耗时和纠正后的分母', () => {
  const rows = [];
  for (const round of [1, 2, 3]) {
    for (const track of ['online', 'offline']) {
      for (let day = 1; day <= 7; day++) {
        const failed = day === 7;
        rows.push(row(track, failed ? 'notify' : 'quiet', failed ? null : 'quiet', {
          strategy: 'B', case_id: track + ':D' + day, round, split: 'dev', corrected: day >= 6,
          latency_ms: failed ? 9000 : day * 1000, requests: failed ? 2 : 1, retries: Number(failed),
          visible_messages: Number(!failed), cost_usd: failed ? 2 : 1, cost_source: 'meter',
          input_tokens: 100, output_tokens: failed ? null : 20, judge_cost_usd: null,
        }));
      }
    }
  }
  const result = summarizeFollowup({ rows });
  const { B } = result.strategies;
  assert.equal(B.completeRate, 6 / 7);
  assert.equal(B.correctedRate, 0.5);
  assert.equal(B.missed, 6);
  assert.equal(B.missing, 6);
  assert.equal(B.weeks, 6);
  assert.equal(B.requestsPerWeek, 8);
  assert.equal(B.retries, 6);
  assert.equal(B.inputTokens, 4200);
  assert.equal(B.outputTokens, null);
  assert.equal(B.costUsdPerWeek, 8);
  assert.deepEqual(result.costSources, ['meter']);
  assert.equal(B.judgeCostUsd, null);
  assert.equal(B.medianSeconds, 4);
  assert.equal(B.p95Seconds, 9);
  assert.equal(B.visibleMessages, 36);
  assert.equal(B.notifications, 0);
  assert.equal(result.means.B.requests, 16);
  assert.equal(result.means.B.notificationPrecision, null);
  rows[0].cost_usd = null;
  rows[0].latency_ms = null;
  const partial = summarizeFollowup({ rows });
  assert.equal(partial.strategies.B.timed, 41);
  assert.equal(partial.strategies.B.costUsdPerWeek, null);
  assert.equal(partial.means.B.p95Seconds, null);
});

test('逐题逐轮配对 A/C 和 B/C，区分改对、改错、同动作引用错误与跨轮变化', () => {
  const rows = [];
  for (const round of [1, 2]) {
    for (const strategy of ['A', 'B', 'C']) {
      const first = strategy !== 'C' || round === 1;
      rows.push(row('paper', 'notify', first ? 'notify' : 'quiet',
        { round, strategy, split: 'holdout', valid: first && strategy !== 'A', proposal: 'notify' }));
      rows.push(row('online', 'quiet', strategy === 'B' ? null : 'quiet',
        { round, strategy, split: 'dev' }));
    }
  }
  assert.throws(() => summarizeFollowup({ rows, mode: 'live', rounds: 3 }), /尚未完成/);
  rows[4].feedback_applied = ['condition_only', 'cancel'];
  const { comparisons, unstable, splits, rounds, means } = summarizeFollowup({ rows, mode: 'simulated', rounds: 2 });
  assert.equal(rounds[1].C.conditionOnly, 1);
  assert.deepEqual(comparisons.AtoC, {
    pairs: 4, gains: ['paper:D1#1'], losses: [], changed: ['paper:D1#2'],
  });
  assert.deepEqual(comparisons.BtoC.losses, ['paper:D1#2']);
  assert.deepEqual(comparisons.BtoC.gains, ['online:D1#1', 'online:D1#2']);
  assert.deepEqual(unstable, { A: [], B: [], C: ['paper:D1'] });
  assert.equal(splits.dev.B.missing, 2);
  assert.equal(splits.holdout.C.recall, 0.5);
  assert.equal(rounds[1].C.found, 1);
  assert.equal(means.C.found, 0.5);
  assert.equal(means.C.notificationPrecision, null);
  assert.throws(() => summarizeFollowup({ rows: rows.slice(1) }), /缺测/);
  rows[0].split = 'dev';
  assert.throws(() => summarizeFollowup({ rows }), /比较要求/);
});

test('仅复测 C 时保持 A/B 原计数，单列初版到复测的翻转，拒绝错配的批次', () => {
  const original = {
    mode: 'live', rounds: 1, model: 'fixture', max_tokens: 512,
    rows: ['A', 'B', 'C'].map(strategy => row('paper', 'notify', 'quiet', { strategy, requests: 1 })),
  };
  const repeat = { ...original, recheck: true, rows: [row('paper', 'notify', 'notify', { strategy: 'C', requests: 2 })] };
  const result = summarizeRecheck(original, repeat);
  assert.equal(result.recheck, true);
  assert.equal(result.strategies.B.requests, 1);
  assert.equal(result.strategies.C.requests, 2);
  assert.deepEqual(result.comparisons.previousToC.gains, ['paper:D1#1']);
  assert.equal(summarizeFollowup(original).strategies.C.found, 0);
  assert.throws(() => summarizeRecheck(original, { ...repeat, interrupted: true }), /完整/);
  assert.throws(() => summarizeRecheck(original, { ...repeat, max_tokens: 1024 }), /预算/);
  assert.throws(() => summarizeRecheck(original, { ...repeat, rows: original.rows }), /策略/);
  assert.throws(() => summarizeRecheck(original, { ...repeat, rows: [{ ...repeat.rows[0], case_id: 'paper:D2' }] }), /同轮同题/);
});
