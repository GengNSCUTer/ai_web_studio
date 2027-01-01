import assert from "node:assert/strict";
import { test } from "node:test";
import {
  canPreviewHandoff,
  isProgressEvent,
  updateProgress,
  subscribeChatRun,
  runMessageStatus,
  chatRunFailureMessage,
} from "../src/lib/chat-run-events.ts";

class FakeEventSource extends EventTarget {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static instances = [];
  readyState = 0;
  closeCount = 0;
  constructor(url) {
    super();
    this.url = url;
    FakeEventSource.instances.push(this);
  }
  close() {
    this.readyState = 2;
    this.closeCount += 1;
  }
  emit(sequence, event, id = `r:${sequence}`) {
    this.readyState = 1;
    this.dispatchEvent(
      new MessageEvent("chat", {
        data: JSON.stringify({ ...event, event_id: sequence }),
        lastEventId: id,
      }),
    );
  }
  fail(state = 0) {
    this.readyState = state;
    this.dispatchEvent(new Event("error"));
  }
}

function nativeSource(t) {
  const original = globalThis.EventSource;
  globalThis.EventSource = FakeEventSource;
  FakeEventSource.instances = [];
  t.after(() => {
    globalThis.EventSource = original;
  });
  return () => FakeEventSource.instances.at(-1);
}

test("取消/失败与消息状态明确映射", () => {
  assert.equal(runMessageStatus("cancel_requested"), "streaming");
  assert.equal(runMessageStatus("cancelled"), "cancelled");
  assert.equal(runMessageStatus("interrupted"), "failed");
  assert.equal(runMessageStatus("succeeded"), "done");
});

test("刷新后保留知识库、工具和模型异常的具体提示", () => {
  for (const [code, reason] of [
    ["knowledge_scope_changed", "知识库权限或片段已变化"],
    ["tool_state_unavailable", "工具执行状态无法安全恢复"],
    ["provider_empty_response", "未返回有效正文"],
    ["provider_busy", "暂时繁忙"],
    ["provider_refused", "拒绝回答"],
    ["provider_stream_invalid", "无法识别"],
    ["provider_stream_incomplete", "未收到完整的结束信号"],
  ]) {
    const next = updateProgress(
      { id: "r", last_event_id: 0 },
      { type: "model_error", error_code: code, status: "failed", event_id: 1, run_id: "r" },
    );
    assert.equal(next.status, "failed");
    assert.ok(chatRunFailureMessage(next.error_code).includes(reason));
  }
  assert.equal(chatRunFailureMessage("not-a-known-code"), null);
});

test("超预算任务的快照保留输入调整提示", () => {
  assert.match(
    chatRunFailureMessage("context_budget_exceeded"),
    /作为文件附件上传/,
  );
});

test("只创建原生同源EventSource，不使用fetch/after或手写重连", async (t) => {
  const current = nativeSource(t);
  const original = globalThis.fetch;
  globalThis.fetch = () => {
    throw new Error("订阅不应调用fetch");
  };
  t.after(() => {
    globalThis.fetch = original;
  });
  let answer = "";
  const result = subscribeChatRun(
    "r",
    new AbortController().signal,
    (event) => {
      if (event.type === "answer_delta") answer += event.text;
    },
  );
  const source = current();
  assert.equal(source.url, "/api/backend/chat/runs/r/events");
  source.emit(1, { type: "answer_delta", text: "前" });
  source.fail();
  assert.equal(source.closeCount, 0);
  source.emit(1, { type: "answer_delta", text: "前" });
  source.emit(2, { type: "answer_delta", text: "后" });
  source.emit(3, { type: "done" });
  await result;
  assert.equal(answer, "前后");
  assert.equal(FakeEventSource.instances.length, 1);
  assert.equal(source.closeCount, 1);
});

test("已终态的同序号快照结束订阅，迟到事件不再更新UI", async (t) => {
  const current = nativeSource(t);
  const seen = [];
  const result = subscribeChatRun("r", new AbortController().signal, (event) =>
    seen.push(event.type),
  );
  const source = current();
  source.emit(0, { type: "run_snapshot", run: { status: "succeeded" } });
  await result;
  source.emit(1, { type: "answer_delta", text: "迟到" });
  assert.deepEqual(seen, ["run_snapshot"]);
  assert.equal(source.closeCount, 1);
});

test("工具步骤的终态不结束Chat订阅，后续正文与done仍可收到", async (t) => {
  const current = nativeSource(t);
  const seen = [];
  const result = subscribeChatRun("r", new AbortController().signal, (event) =>
    seen.push(event.type),
  );
  const source = current();
  const outcomes = [
    { type: "tool_workflow_end", status: "succeeded" },
    { type: "tool_planner_end", status: "failed" },
    ...["cancelled", "expired", "interrupted"].map((status) => ({
      type: "tool_workflow_step_outcome",
      status,
    })),
  ];
  for (const [index, event] of outcomes.entries()) {
    source.emit(index + 1, event);
    assert.equal(source.closeCount, 0, `工具${event.status}不能终止整个Chat`);
  }
  source.emit(6, { type: "answer_delta", text: "基于成功分支继续回答" });
  source.emit(7, { type: "done" });
  await result;
  assert.equal(seen.length, 7);
  assert.equal(seen.at(-2), "answer_delta");
  assert.equal(source.closeCount, 1);
});

test("Chat自身的run_status终态仍关闭订阅", async (t) => {
  const current = nativeSource(t);
  for (const status of [
    "succeeded",
    "failed",
    "cancelled",
    "expired",
    "interrupted",
  ]) {
    const result = subscribeChatRun(
      "r",
      new AbortController().signal,
      () => {},
    );
    const source = current();
    source.emit(1, { type: "run_status", status: "running" });
    assert.equal(source.closeCount, 0);
    source.emit(2, { type: "run_status", status });
    await result;
    assert.equal(source.closeCount, 1);
  }
});

test("生成重启快照替换旧片段，后续仅追加新正文", async (t) => {
  const current = nativeSource(t);
  let answer = "";
  const result = subscribeChatRun(
    "r",
    new AbortController().signal,
    (event) => {
      if (event.type === "run_snapshot") answer = event.run.content;
      else if (event.type === "answer_delta") answer += event.text;
    },
  );
  current().emit(1, { type: "answer_delta", text: "旧回答半句" });
  current().emit(2, {
    type: "run_snapshot",
    run: { status: "running", content: "" },
  });
  current().emit(3, { type: "answer_delta", text: "新回答" });
  current().emit(4, { type: "done" });
  await result;
  assert.equal(answer, "新回答");
});

test("提前abort不建连接，活跃abort仅关闭订阅且移除监听", async (t) => {
  const current = nativeSource(t);
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(
    subscribeChatRun("r", controller.signal, () => {}),
    { name: "AbortError" },
  );
  assert.equal(FakeEventSource.instances.length, 0);
  const active = new AbortController();
  let count = 0;
  const result = subscribeChatRun("r", active.signal, () => {
    count += 1;
  });
  const source = current();
  active.abort();
  await assert.rejects(result, { name: "AbortError" });
  source.emit(1, { type: "answer_delta", text: "迟到" });
  assert.equal(count, 0);
  assert.equal(source.closeCount, 1);
});

test("永久关闭立即失败，不创建替代连接", async (t) => {
  const current = nativeSource(t);
  const result = subscribeChatRun("r", new AbortController().signal, () => {});
  current().fail(FakeEventSource.CLOSED);
  await assert.rejects(result, /订阅已中断/);
  assert.equal(FakeEventSource.instances.length, 1);
});

test("无业务进展的连续五次错误结束原生订阅，进展会重置计数", async (t) => {
  const current = nativeSource(t);
  const result = subscribeChatRun("r", new AbortController().signal, () => {});
  const source = current();
  for (let i = 0; i < 4; i += 1) source.fail();
  source.emit(1, { type: "answer_delta", text: "进展" });
  for (let i = 0; i < 4; i += 1) source.fail();
  assert.equal(source.closeCount, 0);
  source.fail();
  await assert.rejects(result, /订阅已中断/);
  assert.equal(source.closeCount, 1);
  assert.equal(FakeEventSource.instances.length, 1);
});

test("非法JSON/跨Run/负数或字符串游标显式失败并关闭", async (t) => {
  const current = nativeSource(t);
  for (const [sequence, id] of [
    [1, "other:1"],
    [-1, "r:-1"],
    ["1", "r:1"],
  ]) {
    const result = subscribeChatRun(
      "r",
      new AbortController().signal,
      () => {},
    );
    const source = current();
    source.emit(sequence, { type: "answer_delta", text: "不可信" }, id);
    await assert.rejects(result, /游标无效/);
    assert.equal(source.closeCount, 1);
  }
  const result = subscribeChatRun("r", new AbortController().signal, () => {});
  const source = current();
  source.dispatchEvent(
    new MessageEvent("chat", { data: "{broken", lastEventId: "r:1" }),
  );
  await assert.rejects(result, SyntaxError);
  assert.equal(source.closeCount, 1);
});

test("模型错误事件后继续接收真实终态，UI回调异常也不跳过继续", async (t) => {
  const current = nativeSource(t);
  const seen = [];
  const result = subscribeChatRun("r", new AbortController().signal, (event) =>
    seen.push(event.type),
  );
  current().emit(1, { type: "model_error", error: "受控失败" });
  assert.equal(current().closeCount, 0);
  current().emit(2, { type: "run_status", status: "interrupted" });
  await result;
  assert.deepEqual(seen, ["model_error", "run_status"]);
  const failed = subscribeChatRun("r", new AbortController().signal, () => {
    throw new Error("UI失败");
  });
  current().emit(1, { type: "answer_delta", text: "不会丢弃后继续" });
  await assert.rejects(failed, /UI失败/);
  assert.equal(current().closeCount, 1);
});

test("缺口不拼接乱序文本，按服务器快照续传，不发送业务请求", async (t) => {
  const current = nativeSource(t);
  const original = globalThis.fetch;
  const gets = [];
  globalThis.fetch = async (path, init) => {
    gets.push([path, init.method || "GET"]);
    return Response.json({
      id: "r",
      status: "running",
      last_event_id: 8,
      content: "快照",
    });
  };
  t.after(() => {
    globalThis.fetch = original;
  });
  let answer = "原文";
  const result = subscribeChatRun(
    "r",
    new AbortController().signal,
    (e) => {
      if (e.type === "run_snapshot") answer = e.run.content;
      else if (e.type === "answer_delta") answer += e.text;
    },
    4,
  );
  const old = current();
  assert.match(old.url, /after=4$/);
  old.emit(6, { type: "answer_delta", text: "跳号" });
  old.emit(5, { type: "answer_delta", text: "迟到" });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(old.closeCount, 1);
  assert.match(current().url, /after=8$/);
  current().emit(8, { type: "answer_delta", text: "重复" });
  current().emit(9, { type: "answer_delta", text: "后文" });
  current().emit(10, { type: "done" });
  await result;
  assert.deepEqual(gets, [["/api/backend/chat/runs/r", "GET"]]);
  assert.equal(answer, "快照后文");
});
test("剪裁后跳序快照只替换一次，终态快照关闭订阅", async (t) => {
  const current = nativeSource(t);
  const seen = [];
  const result = subscribeChatRun(
    "r",
    new AbortController().signal,
    (e) => seen.push(e.run.last_event_id),
    3,
  );
  current().emit(52, {
    type: "run_snapshot",
    run: { id: "r", status: "running", last_event_id: 51 },
  });
  current().emit(52, {
    type: "run_snapshot",
    run: { id: "r", status: "running" },
  });
  current().emit(65, {
    type: "run_snapshot",
    run: { id: "r", status: "succeeded" },
  });
  await result;
  assert.deepEqual(seen, [52, 65]);
});
test("事件外层游标正确时仍校验运行归属", async (t) => {
  const current = nativeSource(t);
  for (const event of [
    { type: "run_progress", run_id: "s" },
    { type: "run_snapshot", run: { id: "s", status: "running" } },
  ]) {
    const result = subscribeChatRun("r", new AbortController().signal, () =>
      assert.fail(),
    );
    current().emit(1, event);
    await assert.rejects(result, /游标无效/);
  }
});
test("运行进度保持过期、中断等真实终态，忽略迟到数据", () => {
  for (const status of ["interrupted", "expired", "failed"]) {
    const run = { id: "r", status: "running", last_event_id: 1 };
    const next = updateProgress(run, {
      type: "model_error",
      run_id: "r",
      event_id: 2,
      status,
    });
    assert.equal(next.status, status);
    assert.equal(
      updateProgress(next, {
        type: "run_status",
        run_id: "r",
        event_id: 1,
        status: "failed",
      }),
      next,
    );
    assert.equal(
      updateProgress(next, {
        type: "run_status",
        run_id: "s",
        event_id: 3,
        status: "failed",
      }),
      next,
    );
  }
});

test("工具版本变化后提示核对原成果再重新执行", () => {
  assert.match(chatRunFailureMessage("tool_runtime_changed"), /核对原有成果/);
});

test("续办入口只接受服务端标记的终态普通对话任务", () => {
  const run = { id: "r", last_event_id: 5, source: "chat", status: "cancelled" };
  assert.equal(canPreviewHandoff(run), false);
  const next = updateProgress(run, {
    type: "run_snapshot", run_id: "r", event_id: 6,
    run: { ...run, handoff_available: true },
  });
  assert.equal(canPreviewHandoff(next), true);
  for (const change of [
    { status: "running" }, { status: "waiting_approval" }, { source: "schedule" },
    { parallel_analysis: true }, { schedule_id: "s" }, { handoff_available: false },
  ]) assert.equal(canPreviewHandoff({ ...next, ...change }), false);
});

test("规划控制按版本合并，保留同版本的步骤进展，忽略其他运行和滞后快照", () => {
  const goal = { phase: "active", revision: 2, turn: 1, step: 1, verified: 0, total: 3, pending: true };
  const state = { id: "r", last_event_id: 1, goal_control: goal };
  const event = { run_id: "r", event_id: 2, type: "goal_control", goal_control: { ...goal, step: 2, verified: 1 } };
  assert.equal(updateProgress(state, { ...event, run_id: "other" }), state);
  const advanced = updateProgress(state, event);
  assert.equal(advanced.goal_control.verified, 1);
  const delayed = updateProgress(advanced, { type: "run_snapshot", run_id: "r", event_id: 3,
    run: { ...state, last_event_id: 3, goal_control: { ...goal, revision: 1 } } });
  assert.equal(delayed.goal_control.step, 2);
  const paused = updateProgress(delayed, { ...event, event_id: 4,
    goal_control: { ...goal, phase: "paused", revision: 3 } });
  assert.equal(paused.goal_control.phase, "paused");
  assert.equal(updateProgress(paused, { ...event, event_id: 5 }).goal_control.phase, "paused");
});

test("对话和详情消费协作与审核进度，增量正文不触发面板更新", async (t) => {
  const source = nativeSource(t);
  let run = { id: "r", status: "running", team_mode: true, last_event_id: 0 };
  const result = subscribeChatRun("r", new AbortController().signal, (event) => {
    if (isProgressEvent(event)) run = updateProgress(run, event);
  });
  const board = { version: 2, tasks: [{ id: "T1", status: "running" }] };
  source().emit(1, { type: "team_board", team_board: board });
  source().emit(2, { type: "team_board", team_board: { version: 1, tasks: [] } });
  assert.deepEqual(run.team_board, board);
  source().emit(3, { type: "run_phase", phase: "generate" });
  source().emit(4, { type: "run_phase", phase: "不应展示" });
  assert.equal(run.phase, "generate");
  source().emit(5, { type: "run_phase", phase: "review" });
  source().emit(6, { type: "answer_delta", text: "片段" });
  source().emit(7, { type: "reasoning_delta", text: "片段" });
  assert.equal(run.phase, "review");
  assert.equal(run.last_event_id, 5);
  source().emit(8, { type: "run_snapshot", run: { ...run, phase: "prepare" } });
  assert.equal(run.phase, "prepare");
  source().emit(9, { type: "run_status", status: "failed" });
  await result;
  assert.equal(run.phase, undefined);
  assert.equal(updateProgress(run, {run_id: "r", event_id: 10, type: "run_phase", phase: "review"}).phase, undefined);
  assert.equal(isProgressEvent({ type: "tool_call_end" }), false);
  assert.equal(isProgressEvent({ type: "tool_call_end" }, true), true);
  assert.equal(isProgressEvent({ type: "answer_delta" }, true), false);
});
