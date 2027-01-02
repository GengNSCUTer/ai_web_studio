"use client";
import Link from "next/link";
import { ActivityMark } from "./activity-mark";
import { useEffect, useState } from "react";
import { request, statuses, time } from "@/lib/assistant";
import { taskLink } from "@/lib/workspace";
import type { Branch, BranchReport } from "@/lib/parallel-analysis";

const reasons: Record<string, string> = {
  branch_timeout: "审阅超时",
  parent_cancelled: "父任务已取消",
  parent_failed: "父任务失败",
  parent_expired: "父任务超时",
  branch_disabled: "并行审阅已停用",
  branch_interrupted: "审阅已中断",
  branch_failed: "子任务执行失败",
  unsupported_conclusion: "结论无法与原文核对",
  parent_interrupted: "父任务已中断",
  branch_budget_exhausted: "已超时或预算不可用",
  source_unavailable: "来源已不可用",
};
function Evidence({ item }: { item: Branch }) {
  if (item.kind === "unavailable")
    return <p>原始资料已失效或访问范围已变化，无法核验本项结论。</p>;
  const jobPath =
    item.job_id && "/plugins/sandbox/jobs/" + encodeURIComponent(item.job_id);
  return (
    <div className="grid gap-2">
      {item.status === "succeeded" &&
        (item.quote && item.quote === item.conclusion ? (
          <blockquote className="whitespace-pre-wrap border-l-2 border-[var(--accent-strong)] pl-3 text-[var(--ink-soft)]">
            核对过的原文 · {item.quote}
          </blockquote>
        ) : (
          <p>当前没有可核验的摘录。</p>
        ))}
      {item.error_code && (
        <p className="text-[var(--danger-text)]">
          未采纳此项 · {reasons[item.error_code] || item.error_code}
        </p>
      )}
      <div className="meta grid gap-1">
        {(item.estimated_input_tokens != null ||
          item.estimated_output_tokens != null) && (
          <p>
            估算 Token · 输入 {item.estimated_input_tokens ?? "—"} · 输出{" "}
            {item.estimated_output_tokens ?? "—"}
          </p>
        )}
        {item.file_id && <p>来源文件 · {item.file_id}</p>}
        {item.revision_id && <p>依据修订 · {item.revision_id}</p>}
        {item.release_id && <p>脚本发行 · {item.release_id}</p>}
        {item.job_id && (
          <Link
            className="text-[var(--accent-strong)]"
            href={"/plugins?job=" + encodeURIComponent(item.job_id)}
          >
            查看作业与产物 · {item.job_id} →
          </Link>
        )}
        {jobPath && !!item.artifact_count && (
          <div className="run-links">
            {Array.from({ length: item.artifact_count }, (_, index) => (
              <a
                key={index}
                download
                href={"/api/backend" + jobPath + "/artifacts/" + index}
              >
                下载产物 {index + 1}
              </a>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

export function Branches({
  run,
  project,
  active,
  selected,
}: {
  run: string;
  project: string | null;
  active: boolean;
  selected?: string;
}) {
  const [report, show] = useState<BranchReport>();
  const [error, fail] = useState(false);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    let stale = false;
    let timer: number | undefined;
    async function update() {
      try {
        const next = await request<BranchReport>(
          "chat/runs/" + encodeURIComponent(run) + "/branches",
        );
        if (stale) return;
        show(next);
        fail(false);
        if (active)
          timer = window.setTimeout(update, document.hidden ? 12000 : 3000);
      } catch {
        if (!stale) {
          show(undefined);
          fail(true);
        }
      }
    }
    void update();
    return () => {
      stale = true;
      window.clearTimeout(timer);
    };
  }, [run, active, attempt]);
  if (error)
    return (
      <p>
        暂时无法核实子任务。{" "}
        <button onClick={() => retry((n) => n + 1)}>重新读取</button>
      </p>
    );
  if (!report) return <p>读取审阅记录…</p>;
  const { budget, items } = report;
  const link = (branch?: string) =>
    taskLink("runs", project || "none", { source: "chat", run, branch });
  const visible = selected
    ? items.filter((item) => item.id === selected)
    : items;
  return (
    <section
      aria-label="并行审阅记录"
      className="mt-3 grid grid-cols-1 gap-3 border-t border-[var(--hairline)] pt-4"
    >
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-semibold">并行审阅 · {items.length} 项</h3>
        {selected && (
          <Link href={link()} className="text-[var(--accent-strong)]">
            ← 返回父任务
          </Link>
        )}
      </header>
      <p className="meta">
        累计用量 · 模型请求 {budget.requests_used}{budget.requests_limit != null && `/${budget.requests_limit}`} ·
        工具调用 {budget.tools_used}{budget.tools_limit != null && `/${budget.tools_limit}`}
        {budget.deadline_at &&
          " · 截止 " + time(budget.deadline_at) + "（北京时间）"}
      </p>
      {!visible.length && (
        <p>
          {selected
            ? "此子任务不可用或不属于当前运行。"
            : active
              ? "等待可用资料，少于两份时不启动子任务。"
              : "没有可展示的子任务。"}
        </p>
      )}
      {visible.map((item) => (
        <article
          key={item.id}
          className="grid min-w-0 gap-2 rounded-lg bg-[var(--soft-bg)] p-3"
        >
          <div className="flex items-start justify-between gap-2">
            <ActivityMark status={item.kind === "unavailable" ? "blocked" : item.status} />
            <h4 className="mr-auto min-w-0 font-medium">
              {item.label}{" "}
              {item.kind !== "unavailable" &&
                (item.source_name || (item.job_id ? "脚本产物" : "资料审阅"))}
            </h4>
            <span
              className="state"
              data-status={
                item.kind === "unavailable" ? "unavailable" : item.status
              }
            >
              {item.kind === "unavailable"
                ? "无法核验"
                : statuses[item.status] || item.status}
            </span>
          </div>
          <Evidence item={item} />
          {selected ? (
            <p className="meta">子任务编号 · {item.id}</p>
          ) : (
            <Link
              href={link(item.id)}
              className="justify-self-start text-[var(--accent-strong)]"
              prefetch={false}
            >
              定位子任务 →
            </Link>
          )}
        </article>
      ))}
      <p className="meta">子任务只读。正式交付和审批由父任务统一处理。</p>
    </section>
  );
}
