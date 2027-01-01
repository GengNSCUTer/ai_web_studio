import type { Root, Table, TableCell, TableRow } from "mdast";

const entities: Record<string, string> = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " " };

function cellText(value: string) {
  return value.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim()
    .replace(/&(#x[\da-f]+|#\d+|[a-z]+);/gi, (source, name: string) => {
      if (!name.startsWith("#")) return Object.hasOwn(entities, name) ? entities[name] : source;
      const hex = name[1].toLowerCase() === "x";
      const point = Number.parseInt(name.slice(hex ? 2 : 1), hex ? 16 : 10);
      if (point <= 0 || point > 0x10ffff || (point >= 0xd800 && point <= 0xdfff)) return source;
      return String.fromCodePoint(point);
    });
}

// 只把独立的 HTML 表格转成纯文本单元格。异常结构或过大的展开量保留原文。
function parseTable(value: string): Table | null {
  if (value.length > 128_000 || !/^<table[\s>]/i.test(value) || !/<\/table>\s*$/i.test(value)) return null;
  const rows: TableRow[] = [];
  let columns = 0;
  let row: TableCell[] | null = null;
  let cell: { tag: string; start: number; span: number } | null = null;
  let cursor = 0;
  for (const token of value.matchAll(/<(\/?)(table|thead|tbody|tfoot|tr|td|th)\b([^<>]*)>/gi)) {
    if (!cell && value.slice(cursor, token.index).trim()) return null;
    cursor = token.index + token[0].length;
    const closing = token[1] === "/";
    const tag = token[2].toLowerCase();
    if (tag === "table") {
      if (closing ? (row || value.slice(cursor).trim()) : token.index !== 0) return null;
    } else if (tag === "tr") {
      if (closing) {
        if (!row?.length || cell) return null;
        columns = Math.max(columns, row.length);
        if (columns * (rows.length + 1) > 4096) return null;
        rows.push({ type: "tableRow", children: row });
        row = null;
      } else {
        if (row) return null;
        row = [];
      }
    } else if (tag === "td" || tag === "th") {
      if (!row) return null;
      if (closing) {
        if (cell?.tag !== tag) return null;
        const text = cellText(value.slice(cell.start, token.index));
        row.push({ type: "tableCell", children: [{ type: "text", value: text }] });
        for (let i = 1; i < cell.span; i++) row.push({ type: "tableCell", children: [] });
        cell = null;
      } else {
        if (cell) return null;
        const match = token[3].match(/\bcolspan\s*=\s*["']?(\d+)["']?(?=\s|$)/i);
        const span = Number(match?.[1] ?? 1);
        if (span < 1 || row.length + span > 64) return null;
        cell = { tag, start: cursor, span };
      }
    } else if (row) return null;
  }
  if (row || !rows.length) return null;
  return { type: "table", children: rows };
}

export function remarkHtmlTables() {
  return (tree: Root) => {
    for (const [index, node] of tree.children.entries()) {
      if (node.type !== "html") continue;
      const table = parseTable(node.value);
      if (table) tree.children[index] = table;
    }
  };
}
