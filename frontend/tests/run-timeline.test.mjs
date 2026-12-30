import assert from "node:assert/strict";
import { test } from "node:test";
import { describe, mergePage } from "../src/components/workspace/run-timeline-data.ts";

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
