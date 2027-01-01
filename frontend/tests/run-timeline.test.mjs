import assert from "node:assert/strict";
import { test } from "node:test";
import { describe, latestGoals, mergePage } from "../src/components/workspace/run-timeline-data.ts";

function page(ids, next_after = null, pruned_through = 0) {
  return {
    items: ids.map((sequence) => ({ sequence, type: "running" })),
    last_event_id: 12,
    next_after,
    pruned_through,
  };
}

test("轨迹只显示预留、规划修正、压缩和已知用量，不展示任意说明", () => {
  assert.match(describe({ type: "retry_busy" }), /预留补试/);
  assert.match(describe({ type: "decided", action: "inspect" }), /检查资料/);
  assert.match(describe({ type: "tool_succeeded", elapsed_ms: 103, sources_count: 3 }), /耗时 103 毫秒.*来源 3/);
  assert.match(describe({ type: "expired", error_code: "queue_timeout" }), /排队超时/);
  assert.match(describe({ type: "observed", round: 2, compactions: 1 }), /第 2 轮.*累计压缩 1/);
  assert.equal(describe({ type: "decided", tool_calls: 0, compactions: 0 }), "确定下一步");
  assert.equal(describe({ type: "repair_repaired", reason: "invalid_json" }), "已修正工具计划 · 返回格式错误");
  assert.equal(describe({ type: "provider_usage", output_tokens: 0, input_tokens: null, reason: "私有" }),
    "本次请求用量 · 输出 Token 0");
  assert.equal(describe({ type: "私有", reason: "私有" }), "运行事件");
});

test("翻页跳过重复序号与已裁剪事件，刷新只保留新结果", () => {
  const first = page([1, 5], 6);
  const next = mergePage(first, page([5, 7, 9, 9], null, 2), 6);
  assert.deepEqual(next.items.map((item) => item.sequence), [5, 7, 9]);
  assert.deepEqual(mergePage(next, page([9, 11]), 0), page([9, 11]));
  assert.deepEqual(first, page([1, 5], 6));
});

test("空页必须前进或明确结束，禁止游标回退", () => {
  const first = page([], 6);
  assert.equal(mergePage(first, page([], 7), 6).next_after, 7);
  assert.equal(mergePage(first, page([]), 6).next_after, null);
  assert.throws(() => mergePage(first, page([], 6), 6));
});

test("按节点覆盖目标清单，最终证据可以退回未核验，终态成功不抹去缺项", () => {
  const observed = {
    sequence: 2, type: "observed", goal_steps_total: 2, goal_steps_verified: 2,
    goal_steps: [{ kind: "resource", status: "verified" }, { kind: "resource", status: "verified" }],
  };
  const final = {
    ...observed, sequence: 6, type: "final", goal_steps_verified: 1,
    goal_steps: [observed.goal_steps[0], { kind: "resource", status: "unverified" }],
  };
  const first = { ...page([], 4), items: [observed] };
  assert.equal(latestGoals(first.items).final, false);
  const next = mergePage(first, { ...page([]), items: [final, { sequence: 7, type: "succeeded" }] }, 4);
  assert.deepEqual(latestGoals(next.items), {
    sequence: 6, final: true, verified: 1, total: 2, missing: "资料读取",
    rows: [{ name: "资料读取", checked: true }, { name: "资料读取", checked: false }],
  });
  assert.equal(latestGoals([...next.items, { type: "requeued" }]), null);
  assert.equal(latestGoals([...next.items, { type: "resolved", goal_steps: [] }]), null);
  assert.equal(latestGoals(mergePage(first, page([7], null, 5), 4).items), null);
  assert.equal(latestGoals(page([1, 2]).items), null);
});

test("重新规划只解释已知原因，超长清单以完整计数为准", () => {
  const item = {
    type: "resolved", goal_steps_total: 26, goal_steps_verified: 24,
    goal_steps: Array(24).fill({ kind: "page_coverage", status: "verified" }),
  };
  assert.equal(latestGoals([item]).total, 26);
  assert.match(describe({ ...item, replan_reason: "duplicate" }), /已核验 24\/26.*重复调用/);
  for (const reason of ["missing_evidence", "no_evidence", "tool_failed"])
    assert.match(describe({ ...item, replan_reason: reason }), /重新规划/);
  assert.doesNotMatch(describe({ ...item, replan_reason: "私有" }), /私有/);
  assert.equal(latestGoals([{ ...item, goal_steps: [{ kind: "__proto__", status: "verified" }] }]), null);
});

test("协作轨迹分开显示成员执行与独立核查，不采信事件中的私有文本", () => {
  assert.match(describe({ type: "decided", action: "team" }), /协作分工/);
  assert.match(describe({ type: "decided", action: "context" }), /补查上下文/);
  const text = describe({ type: "team_board", team_total: 3, team_completed: 1,
    work_claimed: 2, work_checked: 0, reason: "私有", member: "私有", limit_reason: "私有" });
  assert.match(text, /子任务 3.*已完成 1.*已领取待查 2.*已独立核查 0/);
  assert.doesNotMatch(text, /私有|已核验/);
  assert.match(describe({ type: "failed", error_code: "agent_policy_denied" }), /执行策略/);
  assert.match(describe({ type: "observed", limit_reason: "stagnant_rounds" }), /未取得进展/);
});
