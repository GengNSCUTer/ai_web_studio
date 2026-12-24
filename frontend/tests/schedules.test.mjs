import { test } from "node:test";
import assert from "node:assert/strict";
import { calendar, inFlight, nextTime } from "../src/lib/schedules.ts";

const plan = {
  schedule: "weekly",
  at: "09:00",
  weekday: 0,
  status: "draft",
  timezone: "America/New_York",
  next_run_at: "2026-03-09T13:00:00Z",
};
test("按计划时区预览服务端触发时间，夏令时前后保持当地九点", () => {
  assert.equal(calendar(plan), "每周一 09:00");
  assert.equal(calendar({ ...plan, weekday: 6 }), "每周日 09:00");
  assert.match(nextTime(plan), /09:00 · America\/New_York/);
  assert.match(
    nextTime({ ...plan, next_run_at: "2026-03-02T14:00:00Z" }),
    /09:00 · America\/New_York/,
  );
  assert.match(
    nextTime({ ...plan, timezone: "Asia/Shanghai" }),
    /21:00 · 北京时间/,
  );
});
test("手动和停用状态不能展示自动触发时间", () => {
  assert.equal(nextTime({ ...plan, schedule: "manual" }), "仅手动触发");
  assert.equal(nextTime({ ...plan, status: "paused" }), "已暂停自动触发");
  assert.equal(nextTime({ ...plan, status: "cancelled" }), "已停止触发");
  assert.equal(
    nextTime({ ...plan, schedule: "once", next_run_at: null }),
    "暂无下次触发",
  );
});
test("已有在途运行时禁止试跑，终态允许下一次", () => {
  for (const status of [
    "queued",
    "running",
    "waiting_tool",
    "waiting_approval",
    "cancel_requested",
  ]) {
    assert.equal(
      inFlight({ ...plan, recent_runs: [{ status: "failed" }, { status }] }),
      true,
    );
  }
  for (const status of [
    "succeeded",
    "failed",
    "expired",
    "cancelled",
    "interrupted",
  ]) {
    assert.equal(inFlight({ ...plan, recent_runs: [{ status }] }), false);
  }
});
