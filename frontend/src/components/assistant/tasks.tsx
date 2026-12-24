import Link from "next/link";
import { taskLink } from "@/lib/workspace";
import { publicSourceName } from "@/lib/assistant-evidence";
import { SourceEvidence } from "./evidence";
import { useState, useEffect } from "react";
import {
  handedOff,
  actions,
  request,
  schedules,
  statuses,
  time,
  type Task,
  type Grant,
  type ProjectChoice,
} from "@/lib/assistant";
import type { ProjectFile } from "@/lib/types";

export type Execute = (operation: () => Promise<void>) => void;
type Files = Pick<ProjectFile, "id" | "file_name">[];
export function useFiles(project: string) {
  const [result, set] = useState<{ project: string; files: Files | null }>();
  useEffect(() => {
    let ignore = false;
    if (project)
      request<Files>(`projects/${project}/files`)
        .then((files) => {
          if (!ignore) set({ project, files });
        })
        .catch(() => {
          if (!ignore) set({ project, files: null });
        });
    return () => {
      ignore = true;
    };
  }, [project]);
  return result?.project === project ? result.files : undefined;
}
function GrantHistory({
  grants,
  execute,
}: {
  grants: Grant[];
  execute: Execute;
}) {
  return (
    <section className="card">
      <h3>旧任务授权</h3>
      {!grants.length && <p className="muted">尚无预授权。</p>}
      {grants.map((g) => (
        <div className="entry" key={g.id}>
          <strong>
            {actions[g.action] || g.action} · {g.resource_id}
          </strong>
          <div className="row">
            <small>
              已用 {g.used}/{g.max_uses} 次 · {time(g.expires_at)} 到期
            </small>
            {g.revoked_at ? (
              "已撤销"
            ) : (
              <button
                onClick={() =>
                  execute(async () => {
                    await request(
                      `permission-grants/${encodeURIComponent(g.id)}/revoke`,
                      {},
                    );
                  })
                }
              >
                撤销
              </button>
            )}
          </div>
        </div>
      ))}
    </section>
  );
}
export function Detail({
  task,
  execute,
  grants,
  projects,
}: {
  task: Task;
  execute: Execute;
  grants: Grant[];
  projects: ProjectChoice[];
}) {
  const files = useFiles(task.project_id);
  const name = (id: string) => files?.find((f) => f.id === id)?.file_name || id;
  const report = task.report_file_id ? name(task.report_file_id) : "仅返回结果";
  return (
    <>
      <section className="card">
        <div className="row">
          <h3>{task.title}</h3>
          <span className="tag">
            原状态 · {statuses[task.status] || task.status}
          </span>
        </div>
        {handedOff(task) && (
          <div>
            <p>计划已移交，此处保留旧运行报告和授权记录。</p>
            <Link
              href={taskLink("schedules", task.project_id || "none", {
                schedule: task.id,
              })}
            >
              查看移交后的计划 →
            </Link>
          </div>
        )}
        <p className="prose">{task.goal}</p>
        <small>
          {projects.find((p) => p.id === task.project_id)?.name} ·{" "}
          {schedules[task.schedule]} {task.at} {task.at && "（北京时间）"}
        </small>
        {task.progress && <p>进度 · {task.progress}</p>}
        <details>
          <summary>来源与交付</summary>
          <p>输入文件 · {task.file_ids.map(name).join("、") || "无"}</p>
          <p>网页 · {task.urls.map(publicSourceName).join("、") || "无"}</p>
          <p>
            报告 ·{" "}
            {task.report_file_id ? (
              <a
                className="underline"
                download
                href={`/api/backend/projects/${task.project_id}/files/${task.report_file_id}/download`}
              >
                {report} ↓
              </a>
            ) : (
              report
            )}
            {task.notify_feishu && " · 飞书通知本人"}
          </p>
        </details>
      </section>
      <GrantHistory
        execute={execute}
        grants={grants.filter((g) => g.task_id === task.id)}
      />
      <section className="card">
        <h3>运行报告</h3>
        {!task.runs?.length && <p className="muted">暂无运行记录</p>}
        {task.runs?.map((run) => (
          <div key={run.id} className="entry">
            <small>
              {time(run.created_at)} · {statuses[run.status] || run.status}
            </small>
            {run.error && (
              <p className="prose text-[var(--danger-text)]">{run.error}</p>
            )}
            {run.summary && run.summary !== run.error && (
              <p className="prose">{run.summary}</p>
            )}
            {run.receipts?.map((item, i) =>
              item.status === "ok" &&
              ["read_file", "fetch"].includes(item.action) ? (
                <SourceEvidence
                  key={i}
                  data={item.data}
                  action={item.action}
                  fileName={
                    item.data.file_id ? name(item.data.file_id) : undefined
                  }
                />
              ) : null,
            )}
            {(!!run.receipts?.length ||
              run.usage?.model ||
              run.usage?.usage) && (
              <details>
                <summary>执行明细 · {run.receipts?.length || 0}</summary>
                {run.usage?.model && <p>模型 · {run.usage.model}</p>}
                {run.usage?.usage && (
                  <p>
                    Token · 输入 {run.usage.usage.input ?? "—"} / 输出{" "}
                    {run.usage.usage.output ?? "—"} / 合计{" "}
                    {run.usage.usage.total ?? "—"}
                  </p>
                )}
                {run.receipts?.map((item, index) => (
                  <div className="entry" key={index}>
                    <p>
                      {item.action} ·{" "}
                      {statuses[item.status] || item.status}{" "}
                    </p>
                    {item.data.revision_id && (
                      <small>
                        {item.action === "update_report" && item.data.unchanged
                          ? "内容未变化 · "
                          : ""}
                        修订 {item.data.revision_id}
                      </small>
                    )}
                    {item.data.job_id && (
                      <small>沙箱任务 {item.data.job_id}</small>
                    )}
                  </div>
                ))}
              </details>
            )}
          </div>
        ))}
      </section>
    </>
  );
}
