import assert from "node:assert/strict";
import { test } from "node:test";
import {
  reportState,
  verifySegment,
  receiptStatus,
} from "../src/lib/deliveries.ts";
import { contextReport } from "../src/lib/run-context.ts";
const item = {
  status: "available",
  kind: "analysis",
  artifact_id: "a",
  run_id: "r",
  total_chars: 6,
};
const page = {
  ...item,
  artifact_type: "chat_large_read",
  offset: 0,
  truncated: true,
  next_offset: 3,
  content: "第🎉页",
};
test("按 Unicode 字符核对首段和末段，不把偏移当作 JavaScript 字符串下标", () => {
  assert.equal(verifySegment(item, page, 0), 3);
  assert.equal(
    verifySegment(
      item,
      { ...page, offset: 3, content: "结束。", next_offset: null },
      3,
    ),
    6,
  );
});
test("失效、大结果归属不一致或游标无法接续时停止展示", () => {
  for (const change of [
    { offset: 2 },
    { artifact_id: "x" },
    { run_id: "q" },
    { artifact_type: "rendered_file" },
    { total_chars: 5 },
    { truncated: false },
    { next_offset: 6 },
    { content: "" },
  ]) {
    assert.throws(
      () => verifySegment(item, { ...page, ...change }, 0),
      /范围无法核对/,
    );
  }
  assert.throws(() =>
    verifySegment({ ...item, status: "unverified" }, page, 0),
  );
});
test("写回以实际回读和修订为准，冲突、待审批、拒绝不会变成已保存", () => {
  const result = {
    mode: "replace",
    file_id: "f",
    revision_id: "r",
    approval_id: "a",
    base_revision_id: "b",
    status: "verified",
  };
  assert.equal(receiptStatus(result), "verified");
  for (const k of ["file_id", "revision_id", "approval_id", "base_revision_id"])
    assert.equal(receiptStatus({ ...result, [k]: null }), "unverified");
  for (const status of [
    "pending",
    "conflict",
    "unverified",
    "expired",
    "rejected",
  ])
    assert.equal(receiptStatus({ ...result, status }), status);
  assert.equal(
    receiptStatus({ ...result, mode: "create", base_revision_id: null }),
    "verified",
  );
});
test("原文轮次和规划裁剪分别展示，缺少序号时不从消息条数推算", () => {
  const { lines, warnings } = contextReport({
    stats: {
      history_complete_turns: "6",
      history_first_sequence: "197",
      history_last_sequence: "209",
      summary_through_sequence: "196",
      planner_history_kept: "8",
      planner_history_dropped: "4",
      planner_dropped_from_sequence: "197",
      planner_dropped_through_sequence: "200",
      memory_revoked_count: "1",
    },
  });
  assert.match(lines.join(" "), /保留 6.*197–209.*196.*裁剪 4.*197–200/);
  assert.match(warnings.join(" "), /失效记忆/);
  const missing = contextReport({
    stats: { history_gap: "unknown", summary_through_sequence: "-1" },
  });
  assert.match(missing.warnings[0], /未知/);
  assert.ok(!missing.lines.join("").includes("-1"));
});
test("快照没有诊断字段时仍展示真实摘要缺口或权限变化", () => {
  for (const code of [
    "context_summary_rebuilding",
    "context_summary_rebuild_failed",
    "context_budget_exceeded",
    "memory_scope_changed",
  ]) {
    assert.ok(contextReport({}, code).warnings.length);
  }
  assert.match(
    contextReport({ stats: { history_gap: "current_turn_only" } }).warnings[0],
    /仅使用本轮/,
  );
});

test("运行结束时按实际回执区分交付缺口、等待确认和已核验写回", () => {
  const row = {
    report_file_id: "target",
    status: "available",
    deliveries: [{ mode: "replace", file_id: "target", status: "pending" }],
  };
  assert.equal(reportState(row), "等待确认写回");
  Object.assign(row.deliveries[0], {
    status: "verified",
    approval_id: "a",
    revision_id: "r",
    base_revision_id: "old",
  });
  assert.equal(reportState(row), "报告写回已核验");
  assert.equal(reportState({ ...row, gaps: ["来源未读完"] }), "交付不完整");
  assert.equal(
    reportState({ ...row, report_file_id: "different" }),
    "写回尚未核验",
  );
});
