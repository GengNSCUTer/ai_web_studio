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
