import assert from "node:assert/strict";
import { test } from "node:test";
import { passedCitationText } from "../src/lib/citations.ts";

test("只有确认复核的回答才显示模型复核或修订提示", () => {
  for (const revised of [true, false]) {
    const audit = { status: "passed", support_checked: true, answer_review_status: revised ? "revised" : "passed" };
    const zh = passedCitationText(audit, false);
    const en = passedCitationText(audit, true);
    assert.match(zh, /引用标签有效.*模型已.*复核.*对照原文/);
    assert.match(en, /Citation labels valid.*model .*reviewed.*against the sources/);
    assert.equal(zh.includes("修订"), revised);
    assert.equal(en.includes("revised"), revised);
  }
});

test("仅核对标签、历史记录和不一致的字段不会被误报为已复核", () => {
  const labels = { status: "passed", support_checked: false, answer_review_status: "citation_only" };
  assert.match(passedCitationText(labels, false), /仅核验了引用标签/);
  assert.match(passedCitationText(labels, true), /Only citation labels/);
  for (const fields of [{}, { support_checked: true }, { answer_review_status: "revised", support_checked: false },
    { answer_review_status: "passed", support_checked: "true" }, { answer_review_status: "unavailable", support_checked: true }]) {
    const audit = { status: "passed", ...fields };
    assert.match(passedCitationText(audit, false), /无可确认的模型复核记录/);
    assert.match(passedCitationText(audit, true), /No confirmed model review/);
  }
});
