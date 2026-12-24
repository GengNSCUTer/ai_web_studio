import { test } from "node:test";
import assert from "node:assert/strict";
import { canRevokeGuide, handedOff } from "../src/lib/assistant.ts";

test("只允许撤回已批准的旧说明", () => {
  assert.equal(canRevokeGuide({ kind: "skill", status: "approved" }), true);
  for (const status of ["pending", "expired", "revoked", "rejected"])
    assert.equal(canRevokeGuide({ kind: "skill", status }), false);
  for (const kind of ["approval", "result"])
    assert.equal(canRevokeGuide({ kind, status: "approved" }), false);
});
test("仅已移交的历史记录链接至对应工作区计划", () => {
  assert.equal(handedOff({}), false);
  assert.equal(handedOff({ scheduler: "workspace" }), true);
  assert.equal(handedOff({ handoff: true }), true);
  assert.equal(handedOff({ scheduler: "legacy", handoff: false }), false);
});
