import assert from "node:assert/strict";
import { test } from "node:test";
import { belongs, runLink, workspacePath } from "../src/lib/workspace.ts";

test("相同编号的运行通过来源区分，关联审批使用主运行", () => {
  const row = { id: "same", kind: "personal" };
  assert.equal(runLink(row), "/tasks?view=runs&source=personal&run=same");
  assert.notEqual(runLink(row), runLink({ ...row, kind: "agent" }));
  assert.equal(
    runLink(
      {
        kind: "agent_approval",
        id: "approval",
        run_kind: "chat",
        run_id: "same",
      },
      "project",
    ),
    "/tasks?view=runs&project_id=project&source=chat&run=same",
  );
});
test("项目和游标不被重写，精确查询不复用分页参数", () => {
  const params = { cursor: "aa+/=", run: "id &", source: "personal" };
  assert.equal(
    workspacePath("pending", "none", params),
    "/api/workspace/pending?project_id=none&cursor=aa%2B%2F%3D",
  );
  assert.equal(
    workspacePath("runs", "a", params),
    "/api/workspace/runs?project_id=a&run=id+%26&source=personal",
  );
  assert.equal(belongs("none", null), true);
  assert.equal(belongs("none", "p"), false);
  assert.equal(belongs("p", "q"), false);
  assert.equal(belongs("", "p"), true);
});
