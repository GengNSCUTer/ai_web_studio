import {
  publicSourceName,
  sandboxPreview,
  reportPreview,
  sourceDescription,
  type Evidence,
} from "@/lib/assistant-evidence";
import type { Letter } from "@/lib/assistant";

const limitNames: Record<string, string> = {
  cpus: "CPU",
  memory: "内存",
  seconds: "时限（秒）",
  input_bytes: "输入（字节）",
  output_bytes: "输出（字节）",
  artifact_bytes: "产物（字节）",
  disk_bytes: "磁盘（字节）",
};
export function ApprovalBody({ letter }: { letter: Letter }) {
  const report = reportPreview(letter);
  if (report)
    return (
      <div className="space-y-3">
        <p>目标文件 · {report.fileId}</p>
        <small>基准修订 · {report.revisionId}</small>
        <p>
          <strong>原请求写入全文</strong>
        </p>
        <pre className="max-h-80 overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere]">
          {report.content}
        </pre>
        <details>
          <summary>查看原始请求</summary>
          <pre className="whitespace-pre-wrap [overflow-wrap:anywhere]">
            {letter.body}
          </pre>
        </details>
      </div>
    );
  const p = letter.kind === "approval" ? sandboxPreview(letter.body) : null;
  if (!p) return <p className="prose">{letter.body}</p>;
  return (
    <div className="space-y-3">
      <p>
        <strong>沙箱执行预览</strong> ·{" "}
        {p.kind === "script" ? "已发布脚本" : "代码"} · {p.runtime}
      </p>
      <p>
        有效期至{" "}
        {new Date(p.expires_at).toLocaleString("zh-CN", {
          timeZone: "Asia/Shanghai",
        })}
        （北京时间）
      </p>
      <small>
        作业 {p.job_id} · 工作区 {p.project_id}
      </small>
      {p.kind === "script" && (
        <p>
          脚本 {String(p.plugin_key)}@{String(p.release_id)}:
          {String(p.script_key)}
        </p>
      )}
      <p>镜像 {p.image}</p>
      <p>
        资源限制 ·{" "}
        {Object.entries(p.limits)
          .map(([k, v]) => (limitNames[k] || k) + " " + String(v))
          .join(" / ")}
      </p>
      <p>输入文件 · {p.files.length} 个</p>
      {p.files.map((f) => (
        <details key={f.id}>
          <summary>
            {f.name} · {f.bytes} 字节
          </summary>
          <small>
            文件 ID {f.id}
            <br />
            修订 {String(f.revision_id || f.revision)}
            <br />
            正文摘要 {f.revision}
            <br />
            原件摘要 {f.digest}
          </small>
        </details>
      ))}
      <p>原请求代码</p>
      <pre
        className="max-h-72 overflow-auto rounded-xl bg-[var(--soft-bg)] p-3 text-sm whitespace-pre-wrap [overflow-wrap:anywhere]"
        dir="ltr"
      >
        {p.code}
      </pre>
    </div>
  );
}

export function SourceEvidence({
  action,
  data,
  fileName,
}: {
  fileName?: string;
  action: string;
  data: Evidence;
}) {
  return (
    <div>
      <p>
        {action === "fetch" ? "网页" : "文件"} · {sourceDescription(data)}
      </p>
      {(data.url || data.file_id) && (
        <small>
          {data.url ? publicSourceName(data.url) : fileName || data.file_id}
        </small>
      )}
    </div>
  );
}
