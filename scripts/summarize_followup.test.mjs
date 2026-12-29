import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { summarizeFollowup } from './summarize_followup.mjs';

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
    costUsd: 1, judgeCostUsd: 0, medianSeconds: 2,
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
