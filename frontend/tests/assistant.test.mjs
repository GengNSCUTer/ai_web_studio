import assert from "node:assert/strict";
import { test } from "node:test";
import { publicApiPath } from "../src/lib/public-api.ts";
import { shanghai } from "../src/lib/assistant.ts";

test("浏览器代理拒绝内部接口、二次编码及路径穿越", () => {
  for (const parts of [
    ["internal", "assistant"],
    ["%69nternal"],
    ["internal/assistant"],
    ["internal%252Fassistant"],
    ["chat", "..", "internal"],
    ["chat", "..\\internal"],
    ["in\tternal"],
    ["chat", "?x"],
  ])
    assert.equal(publicApiPath(parts), null);
  assert.equal(
    publicApiPath(["personal-tasks", "123", "pause"]),
    "/api/personal-tasks/123/pause",
  );
});
test("计划和预授权按北京时间转换，拒绝过去的时间", () => {
  assert.equal(shanghai("2100-01-01T07:30"), "2099-12-31T23:30:00.000Z");
  assert.throws(() => shanghai("2000-01-01T07:30"));
});

test("事件流只取 id 行作为刷新游标，忽略正文并保持单调", async (t) => {
  const { eventCursor } = await import("../src/lib/assistant.ts");
  const fetchMock = t.mock.method(
    globalThis,
    "fetch",
    async () =>
      new Response(
        "retry: 3000\n\nid: 8\ndata: id: 88\n\nid: 12\r\ndata: {}\r\n",
      ),
  );
  assert.equal(await eventCursor(5), 12);
  assert.equal(
    fetchMock.mock.calls[0].arguments[0],
    "/api/backend/assistant/events?after=5",
  );
  assert.equal(await eventCursor(20), 20);
});

test("完整对照才展示全文结论，旧记录和截断来源仅比较可见内容", async () => {
  const { sourceDescription } =
    await import("../src/lib/assistant-evidence.ts");
  assert.equal(sourceDescription({ unchanged: true }), "覆盖范围未知");
  assert.equal(
    sourceDescription({
      coverage: "complete",
      unchanged: true,
      truncated: true,
      visible_changed: false,
    }),
    "仅有节选 · 可见内容未变化",
  );
  assert.equal(
    sourceDescription({ coverage: "unknown", visible_changed: true }),
    "覆盖范围未知 · 可见内容有变化",
  );
  assert.equal(
    sourceDescription({ coverage: "complete", unchanged: false }),
    "已读取全文 · 全文有变化",
  );
});
test("审批预览只认独立的沙箱作业计划", async () => {
  const { sandboxPreview } = await import("../src/lib/assistant-evidence.ts");
  const preview = {
    job_id: "job",
    project_id: "p",
    kind: "code",
    code: "print(1)",
    image: "img",
    runtime: "office",
    files: [],
    limits: { seconds: 10 },
    expires_at: "2026-12-24T11:00:00Z",
  };
  assert.equal(
    sandboxPreview(JSON.stringify({ arguments: { preview } })),
    null,
  );
  assert.equal(
    sandboxPreview(JSON.stringify({ arguments: { code: "print(2)" }, preview }))
      .code,
    "print(1)",
  );
});
test("来源展示隐藏用户信息、查询参数和片段", async () => {
  const { publicSourceName } = await import("../src/lib/assistant-evidence.ts");
  assert.equal(
    publicSourceName("https://abc@example.org/doc?q=value#s"),
    "https://example.org/doc",
  );
  assert.equal(publicSourceName("unknown"), "地址不可用");
});

test("只将匹配原报告审批结构的记录渲染为写入预览，完整保留正文", async () => {
  const { reportPreview } = await import("../src/lib/assistant-evidence.ts");
  const content = "第一段\n  第二段\n";
  const data = {
    resource: "file",
    arguments: { expected_revision_id: "base", content },
  };
  const letter = {
    kind: "approval",
    title: "report.write · 示例",
    body: JSON.stringify(data),
  };
  assert.deepEqual(reportPreview(letter), {
    fileId: "file",
    revisionId: "base",
    content,
  });
  assert.equal(reportPreview({ ...letter, kind: "skill" }), null);
  assert.equal(reportPreview({ ...letter, title: "未知" }), null);
  assert.equal(
    reportPreview({ ...letter, body: JSON.stringify({ ...data, extra: 1 }) }),
    null,
  );
  assert.equal(reportPreview({ ...letter, body: "原始旧记录" }), null);
});
