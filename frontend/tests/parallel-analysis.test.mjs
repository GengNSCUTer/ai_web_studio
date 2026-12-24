import { test } from "node:test";
import assert from "node:assert/strict";
import {
  canReviewChat,
  canReviewPlan,
  parallelAvailable,
} from "../src/lib/parallel-analysis.ts";
import { updateProgress } from "../src/lib/chat-run-events.ts";

test("仅当前授权本人且明确开放并行审阅时可用", () => {
  for (const status of [
    undefined,
    null,
    { enabled: true },
    { enabled: false, parallel_analysis: true },
    { enabled: true, parallel_analysis: false },
  ])
    assert.equal(parallelAvailable(status), false);
  assert.equal(
    parallelAvailable({ enabled: true, parallel_analysis: true }),
    true,
  );
});
test("聊天限工作区自动模式，保持原联网选项", () => {
  assert.equal(canReviewChat(true, "a", "auto"), true);
  assert.equal(canReviewChat(false, "a", "auto"), false);
  assert.equal(canReviewChat(true, null, "auto"), false);
  for (const mode of [
    "quick_chat",
    "workspace_review",
    "guided_research",
    "edit_proposal",
  ])
    assert.equal(canReviewChat(true, "a", mode), false);
});
test("试跑仅限已启用研究计划且至少两份不同文件", () => {
  const plan = {
    status: "active",
    project_id: "A",
    file_ids: ["a", "b"],
    delivery: "conversation",
    public_query: null,
  };
  assert.equal(canReviewPlan(true, plan), false);
  for (const scope of [
    { delivery: "report" },
    { delivery: "attachment" },
    { public_query: "天气" },
  ]) {
    const sample = { ...plan, ...scope };
    assert.equal(canReviewPlan(true, sample), true);
    assert.equal(canReviewPlan(false, sample), false);
    for (const update of [
      { project_id: null },
      { file_ids: ["a", "a"] },
      { file_ids: [] },
      { status: "draft" },
      { status: "paused" },
      { status: "cancelled" },
    ])
      assert.equal(canReviewPlan(true, { ...sample, ...update }), false);
  }
});
test("SSE 进度在父任务等待期间保留并行审阅开关，跨运行事件无效", () => {
  const parent = {
    id: "a",
    last_event_id: 2,
    status: "running",
    parallel_analysis: true,
  };
  assert.equal(
    updateProgress(parent, {
      run_id: "a",
      event_id: 3,
      type: "run_status",
      status: "waiting_tool",
    }).parallel_analysis,
    true,
  );
  assert.equal(
    updateProgress(parent, {
      run_id: "b",
      event_id: 3,
      type: "run_snapshot",
      run: { parallel_analysis: false },
    }),
    parent,
  );
});
