import { test } from "node:test";
import assert from "node:assert/strict";
import { legacyEnabled, handedOff } from "../src/lib/assistant.ts";

test("legacy executor requires owner access and accepts pre-switch APIs", () => {
  assert.equal(legacyEnabled(), false);
  assert.equal(
    legacyEnabled({ enabled: false, legacy_execution: true }),
    false,
  );
  assert.equal(legacyEnabled({ enabled: true }), true);
  assert.equal(legacyEnabled({ enabled: true, legacy_execution: true }), true);
  assert.equal(
    legacyEnabled({ enabled: true, legacy_execution: false }),
    false,
  );
});
test("legacy controls stay frozen until the task has been handed back", () => {
  assert.equal(handedOff({}), false);
  assert.equal(handedOff({ scheduler: "workspace" }), true);
  assert.equal(handedOff({ handoff: true }), true);
  assert.equal(handedOff({ scheduler: "legacy", handoff: false }), false);
});
