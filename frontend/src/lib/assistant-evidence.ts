export type Evidence = {
  coverage?: "complete" | "excerpt" | "unknown";
  truncated?: boolean | null;
  visible_changed?: boolean;
  unchanged?: boolean;
  revision_id?: string;
  job_id?: string;
  url?: string;
  file_id?: string;
};

export function sourceDescription(data: Evidence) {
  const coverage =
    data.truncated === true ? "excerpt" : (data.coverage ?? "unknown");
  const label =
    coverage === "complete"
      ? "已读取全文"
      : coverage === "excerpt"
        ? "仅有节选"
        : "覆盖范围未知";
  if (coverage === "complete" && typeof data.unchanged === "boolean")
    return label + " · " + (data.unchanged ? "全文未变化" : "全文有变化");
  if (typeof data.visible_changed === "boolean")
    return (
      label +
      " · " +
      (data.visible_changed ? "可见内容有变化" : "可见内容未变化")
    );
  return label;
}

type Preview = {
  job_id: string;
  project_id: string;
  kind: string;
  code: string;
  plugin_key: string;
  release_id: string;
  script_key: string;
  files: {
    id: string;
    name: string;
    bytes: number;
    digest: string;
    revision: string;
    revision_id?: string;
  }[];
  image: string;
  runtime: string;
  limits: Record<string, string | number>;
  expires_at: string;
};

// 只解析审批记录中的服务端预览。模型提交的 arguments 不能充当待执行计划。
export function sandboxPreview(body: string): Preview | null {
  try {
    const p = JSON.parse(body)?.preview;
    if (
      !p ||
      ![
        p.job_id,
        p.project_id,
        p.kind,
        p.code,
        p.image,
        p.runtime,
        p.expires_at,
      ].every((v) => typeof v === "string" && v.length > 0) ||
      !Number.isFinite(Date.parse(p.expires_at)) ||
      !Array.isArray(p.files) ||
      !p.files.every(
        (f: Preview["files"][number]) =>
          f &&
          [f.id, f.name, f.digest, f.revision].every(
            (v) => typeof v === "string",
          ) &&
          Number.isFinite(f.bytes),
      ) ||
      !p.limits ||
      typeof p.limits !== "object"
    )
      return null;
    return p;
  } catch {
    return null;
  }
}

export function publicSourceName(raw: string) {
  try {
    const url = new URL(raw);
    if (["https:", "http:"].includes(url.protocol))
      return url.origin + url.pathname;
  } catch {}
  return "地址不可用";
}

export function reportPreview(letter: {
  kind: string;
  title: string;
  body: string;
}) {
  if (letter.kind !== "approval" || !letter.title.startsWith("report.write · "))
    return null;
  try {
    const raw = JSON.parse(letter.body);
    const args = raw.arguments;
    if (
      Object.keys(raw).length !== 2 ||
      Object.keys(args).length !== 2 ||
      ![raw.resource, args.content, args.expected_revision_id].every(
        (value) => typeof value === "string" && value.length > 0,
      )
    )
      return null;
    return {
      fileId: String(raw.resource),
      revisionId: String(args.expected_revision_id),
      content: String(args.content),
    };
  } catch {
    return null;
  }
}
