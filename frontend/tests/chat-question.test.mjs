import assert from "node:assert/strict";
import { test } from "node:test";
import { isSavedQuestion } from "../src/lib/chat-question.ts";

test("只允许已保存的普通本人问题定位或预填计划", () => {
  const sent = { role: "user", origin: "chat", status: "done", content: "跟进离线识别" };
  assert.equal(isSavedQuestion(sent), true);
  for (const patch of [
    { role: "system" }, { role: "assistant" }, { origin: "schedule" },
    { origin: "personal_history" }, { origin: undefined }, { status: "failed" },
    { status: "streaming" }, { isEphemeral: true }, { content: "  " },
  ]) assert.equal(isSavedQuestion({ ...sent, ...patch }), false);
});
