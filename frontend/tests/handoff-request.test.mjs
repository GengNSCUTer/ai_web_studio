import assert from "node:assert/strict";
import { test } from "node:test";
import { finishHandoff, handoffKey, reserveHandoff } from "../src/lib/handoff-request.ts";

test("刷新后重试沿用原标识，明确另开后旧响应不能清除新请求", (t) => {
  const data = new Map();
  const prior = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
    setItem: (key, value) => data.set(key, value),
    getItem: (key) => data.get(key) ?? null,
    removeItem: (key) => data.delete(key),
  }});
  t.after(() => {
    if (prior) Object.defineProperty(globalThis, "sessionStorage", prior);
    else delete globalThis.sessionStorage;
  });
  const key = handoffKey("u", "p", "r");
  const id = reserveHandoff(key, null, false);
  assert.deepEqual([...data], [[key, id]]);
  for (const other of [["b", "p", "r"], ["u", "b", "r"], ["u", "p", "b"]])
    assert.equal(data.has(handoffKey(...other)), false);
  assert.throws(() => reserveHandoff(key, null, false));
  assert.equal(reserveHandoff(key, data.get(key), false), id);
  const fresh = reserveHandoff(key, id, true);
  assert.notEqual(fresh, id);
  finishHandoff(key, id);
  assert.equal(data.get(key), fresh);
  finishHandoff(key, fresh);
  assert.equal(data.size, 0);
  sessionStorage.setItem = () => { throw Error("存储已满"); };
  assert.throws(() => reserveHandoff(key, null, false));
});
