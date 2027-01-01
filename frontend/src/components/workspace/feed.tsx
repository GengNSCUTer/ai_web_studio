import Link from "next/link";
import { ListChecks } from "lucide-react";
import { fetchBackendJsonOrNull } from "@/lib/server-backend";
import { chatRunFailureMessage } from "@/lib/chat-run-events";
import { statuses, time, type ProjectChoice } from "@/lib/assistant";
import {
  taskLink,
  runLink,
  workspacePath,
  type Query,
  type Row,
} from "@/lib/workspace";
import { LiveRun } from "./run-progress";
import { Review } from "./review";

const names = {
  chat: "聊天",
  agent: "工具",
  personal: "旧计划",
  agent_approval: "文件审批",
  sandbox_job: "沙箱",
};
const labels: Record<string, string> = {
  ...statuses,
  awaiting_approval: "待审批",
  waiting_tool: "等待工具",
  interrupted: "已中断",
  cancel_requested: "正在取消",
  user_cancelled: "用户已停止运行",
  branch_budget_exhausted: "本次并行审阅已达到请求、工具或时间上限",
  tool_runtime_changed: "工具版本已变化",
  source_unavailable: "来源已失效或不可访问",
  branch_timeout: "审阅超时",
};
type Props = {
  token: string;
  project: string;
  projects: ProjectChoice[];
  params: Query;
  view: string;
};
export async function WorkspaceFeed({
  token,
  view,
  project,
  projects,
  params,
}: Props) {
  const pending = view === "pending";
  const result = await fetchBackendJsonOrNull<{
    items: Row[];
    next_cursor: string | null;
  }>(workspacePath(view, project, params), token);
  const exact = !pending && !!params.run;
  const root = taskLink(view, project);
  return (
    <div className="grid min-w-0 grid-cols-1">
      {(params.cursor || exact) && (
        <Link className="mb-3 w-fit py-1 text-sm text-[var(--ink-soft)] hover:text-[var(--accent-strong)]" href={root}>
          {exact ? "← 全部运行" : "返回第一页"}
        </Link>
      )}
      {!result ? (
        <p role="alert">无法读取记录，请刷新重试。</p>
      ) : !result.items.length ? (
        <p className="border-t border-[var(--hairline)] py-20 text-center text-sm text-[var(--ink-muted)]">
          <ListChecks className="mx-auto mb-4" size={30} aria-hidden />
          {exact
            ? "当前范围内未找到这次运行。"
            : pending
              ? "暂无待办。"
              : "暂无运行记录。"}
        </p>
      ) : (
        result.items.map((row) => (
          <article key={row.kind + ":" + row.id} className="run-card">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0 flex-1 [overflow-wrap:anywhere]">
                <p className="meta flex flex-wrap items-center gap-x-4 gap-y-1">
                  <span>
                    {row.thread_id
                      ? "旧助手对话"
                      : row.run_source === "schedule"
                        ? "计划运行"
                        : row.execution_mode === "background"
                          ? "后台运行"
                          : names[row.kind]}{" "}
                    ·{" "}
                    {row.project_id
                      ? projects.find((p) => p.id === row.project_id)?.name ||
                        "原工作区"
                      : "无项目"}{" "}
                    · {time(row.updated_at)}
                  </span>
                  {exact && (
                    <span className="text-xs sm:ml-auto">
                      运行编号 · <span className="select-all font-mono">{row.id}</span>
                    </span>
                  )}
                </p>
                <h2 className="mt-1 font-medium">
                  <span className={exact ? "text-xl font-semibold tracking-tight sm:text-2xl" : undefined}>
                    {row.title || "未命名任务"}
                  </span>
                </h2>
              </div>
              {(!exact || row.kind !== "chat") && (
                <span data-status={row.status} className="state">
                  {row.kind === "personal" && "原状态 · "}
                  {labels[row.status] || row.status}
                </span>
              )}
            </div>
            {row.reason && row.reason !== row.status && (
              <p className="meta">
                {(row.kind === "chat" && chatRunFailureMessage(row.reason)) ||
                  labels[row.reason] || row.reason}
              </p>
            )}
            {pending ? (
              <Review row={row} />
            ) : exact ? (
              <RunDetails row={row} branch={params.branch} />
            ) : null}
            <div className="run-links">
              {!exact && (!pending || row.run_id) && (
                <Link href={runLink(row, project)} prefetch={false}>
                  {pending ? "查看关联运行" : "运行详情"}
                </Link>
              )}
              {row.conversation_id && (
                <Link
                  href={
                    "/chat?conversation=" +
                    encodeURIComponent(row.conversation_id)
                  }
                >
                  原会话
                </Link>
              )}
              {row.thread_id ? (
                <Link
                  href={"/chat?thread=" + encodeURIComponent(row.thread_id)}
                >
                  查看旧对话
                </Link>
              ) : (
                row.task_id && (
                  <Link
                    href={taskLink("plans", project, { task: row.task_id })}
                  >
                    旧计划与授权
                  </Link>
                )
              )}
              {!pending &&
                row.kind !== "personal" &&
                row.status === "waiting_approval" && (
                  <Link href={taskLink("pending", row.project_id || "none")}>
                    查看待办
                  </Link>
                )}
              {row.kind === "agent" && (
                <Link
                  href={taskLink(
                    row.runtime_kind === "document_workflow"
                      ? "artifacts"
                      : "tools",
                    project,
                    { run: row.id },
                  )}
                >
                  原任务
                </Link>
              )}
              {!exact &&
                row.downloadable_ids?.map((id, i) => (
                  <a
                    key={id}
                    download
                    href={
                      "/api/backend/artifacts/" +
                      encodeURIComponent(id) +
                      "/download"
                    }
                  >
                    下载成果 {i + 1}
                  </a>
                ))}
            </div>
          </article>
        ))
      )}
      {result?.next_cursor && (
        <Link
          href={taskLink(view, project, { cursor: result.next_cursor })}
          className="mx-auto rounded-xl border border-[var(--control-border)] px-5 py-2 text-sm"
        >
          下一页 →
        </Link>
      )}
    </div>
  );
}
function RunDetails({ row, branch }: { row: Row; branch?: string }) {
  return (
    <div className="grid gap-2 text-sm">
      {row.kind !== "chat" && !!row.artifact_ids?.length && (
        <p>成果编号 · {row.artifact_ids.join("、")}</p>
      )}
      {!!row.revision_ids?.length && (
        <p>文件修订 · {row.revision_ids.join("、")}</p>
      )}
      {row.kind === "chat" && (
        <LiveRun
          branch={branch}
          key={row.id}
          id={row.id}
          project={row.project_id}
        />
      )}
    </div>
  );
}
