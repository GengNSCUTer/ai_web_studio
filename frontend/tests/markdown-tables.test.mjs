import assert from "node:assert/strict";
import { test } from "node:test";
import { unified } from "unified";
import remarkParse from "remark-parse";
import { remarkHtmlTables } from "../src/lib/markdown-tables.ts";

function parse(markdown) {
  const processor = unified().use(remarkParse).use(remarkHtmlTables);
  return processor.runSync(processor.parse(markdown)).children[0];
}

test("只转换独立表格，不改写有语言、无语言、行内或缩进代码", () => {
  const html = '<table><tr><td colspan="2">A &amp; B</td><td>&#x1f600;</td></tr></table>';
  const table = parse(html);
  assert.equal(table.type, "table");
  assert.deepEqual(table.children[0].children.map(cell => cell.children[0]?.value), ["A & B", undefined, "😀"]);
  for (const code of ["```html\n"+html+"\n```", "~~~\n"+html+"\n~~~", "    "+html]) {
    assert.equal(parse(code).value, html);
  }
  assert.equal(parse("`"+html+"`").children[0].value, html);
});

test("无效字符实体保留文字，超大跨度和残缺表格不展开", () => {
  const table = parse("<table><tr><td>&#1114112; &#xD800; &#0;</td></tr></table>");
  assert.equal(table.children[0].children[0].children[0].value, "&#1114112; &#xD800; &#0;");
  for (const body of ['<tr><td colspan="9999999999">x</td></tr>', "<tr><td>x", '<tr><td colspan="64">x</td></tr>'.repeat(65)]) {
    const raw = "<table>" + body + "</table>";
    assert.equal(parse(raw).value, raw);
  }
});
