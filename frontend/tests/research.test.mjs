import assert from "node:assert/strict";
import test from "node:test";
import { researchInput, grantState, planTiming } from "../src/lib/schedules.ts";
import { reviewed, source, toolEnabled } from "../src/lib/catalog.ts";
function draft(data) {
  const form = new FormData();
  for (const [key, value] of Object.entries(data)) form.set(key, value);
  return form;
}
test("启用的手动跟进只显示一次触发方式，暂停及停止仍能看到状态", () => {
  const plan = { delivery: "followup", schedule: "manual", status: "active" };
  assert.equal(planTiming(plan), "仅手动触发");
  assert.equal(planTiming({ ...plan, status: "paused" }), "手动 · 已暂停跟进");
  assert.equal(
    planTiming({ ...plan, status: "cancelled" }),
    "手动 · 已停止触发",
  );
  assert.equal(
    planTiming({ ...plan, schedule: "daily", at: "09:00" }),
    "每天 09:00 · 暂无下次触发",
  );
});
test("持续跟进只保留选择的资料和条件，切换交付后清除旧选项", () => {
  const form = draft({
    delivery: "followup",
    criteria: "  只看稳定版 ",
    prior_decision: "  尚不能离线识别  ",
    public_query: "原公开主题",
    urls: "https://example.org/news",
    target: "报告文件",
  });
  assert.deepEqual(researchInput(form, ["selected"]), {
    delivery: "followup",
    followup_spec: { criteria: "只看稳定版", prior_decision: "尚不能离线识别" },
    network: false,
    report_file_id: null,
    public_query: null,
    urls: [],
  });
  form.set("calendar_review", "on");
  const calendar = researchInput(form, ["selected"]);
  assert.equal(calendar.followup_spec.calendar_review, true);
  assert.equal(calendar.network, false);
  assert.equal(calendar.report_file_id, null);
  assert.throws(() => researchInput(form, []), /资料/);
  form.set("network", "on");
  assert.equal(researchInput(form, []).public_query, "原公开主题");
  assert.deepEqual(researchInput(form, ["selected"]).urls, [
    "https://example.org/news",
  ]);
  form.set("public_query", "");
  assert.throws(() => researchInput(form, ["selected"]), /公开主题/);
  form.delete("network");
  form.set("criteria", " ");
  assert.throws(() => researchInput(form, ["selected"]), /变化/);
  form.set("delivery", "conversation");
  assert.equal("followup_spec" in researchInput(form, []), false);
});
test("只用本地资料时不提交残留主题、链接或目标", () => {
  assert.deepEqual(
    researchInput(
      draft({
        delivery: "attachment",
        target: "old",
        public_query: "old",
        urls: "https://example.org",
      }),
      [],
    ),
    {
      delivery: "attachment",
      network: false,
      report_file_id: null,
      public_query: null,
      urls: [],
    },
  );
});
test("报告目标独立于输入文件，公开来源需要主题和纯 HTTPS 地址", () => {
  const base = {
    network: "on",
    delivery: "report",
    target: "target",
    public_query: "回收趋势",
    urls: "https://example.org/solar",
  };
  assert.throws(() => researchInput(draft(base), ["target"]), /输入文件/);
  for (const fields of [
    { target: "" },
    { public_query: " " },
    { urls: "https://test:secret@example.org" },
    { urls: "http://example.org" },
    { urls: Array(9).fill(base.urls).join("\n") },
  ])
    assert.throws(() => researchInput(draft({ ...base, ...fields }), []));
  assert.deepEqual(researchInput(draft(base), ["a"]).urls, [base.urls]);
});
test("撤销、过期和次数耗尽优先于可用授权", () => {
  const grant = { max_uses: 1, used: 0, expires_at: "2026-12-24T00:00:01Z" };
  const now = Date.parse("2026-12-24T00:00:00Z");
  assert.equal(grantState(grant, now), "有效");
  assert.equal(grantState({ ...grant, expires_at: "bad" }, now), "已过期");
  assert.equal(grantState(grant, now + 1000), "已过期");
  assert.equal(grantState({ ...grant, used: 1 }, now), "已用完");
  assert.equal(
    grantState({ ...grant, revoked_at: "then" }, now + 1500),
    "已撤销",
  );
});
test("已审核只读 MCP、个人说明、市场发行和项目覆盖优先级", () => {
  const tool = {
    onboarding_review_status: "approved",
    risk_reviewed: true,
    risk_level: "low",
    read_only: true,
  };
  assert.equal(reviewed(tool), true);
  for (const patch of [
    { read_only: false },
    { risk_reviewed: false },
    { onboarding_review_status: "invalidated" },
    { risk_level: "high" },
  ])
    assert.equal(reviewed({ ...tool, ...patch }), false);
  assert.equal(source({ source_kind: "personal_guide" }), "guide");
  assert.equal(source({ source_kind: "market_private" }), "market");
  assert.equal(
    toolEnabled(
      {
        workspace_settings: [{ tool_key: "read", is_enabled: false }],
        tools: [{ tool_key: "read", enabled_by_default: true }],
      },
      "read",
    ),
    false,
  );
});
