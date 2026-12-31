"use client";

import { useRef, useState } from "react";
import { request, RequestError } from "@/lib/assistant";
import { latestBoard, type ProgressView, type TeamBoard } from "@/lib/chat-run-events";

const statusText = {
  queued: "等待中", running: "核查中", completed: "已完成",
  failed: "失败", blocked: "已阻断", cancelled: "已取消",
};
const reasons: Record<string, string> = {
  dependency_failed: "依赖未完成", budget_exhausted: "额度不足", timeout: "超时",
  no_evidence: "没有找到证据", access_denied: "权限不足", interrupted: "执行中断",
  planning_failed: "规划失败", partial: "仅完成部分核查",
};

export function TeamProgress({ run, active, disabled }: {
  run: ProgressView;
  active: boolean;
  disabled: boolean;
}) {
  const [receipt, setReceipt] = useState<TeamBoard>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const sending = useRef(false);
  const board = latestBoard(receipt, run.team_board);
  const tasks = board?.tasks ?? [];
  const path = "chat/runs/" + encodeURIComponent(run.id);

  async function cancel(taskId: string) {
    if (sending.current || !active || disabled || !board ||
        !confirm("取消子任务 " + taskId + "？依赖它的任务可能无法继续，已发出的请求仍可能计费。")) return;
    sending.current = true;
    setBusy(true);
    setError("");
    try {
      setReceipt(await request<TeamBoard>(path + "/team/cancel", { version: board.version, task_id: taskId }));
    } catch (e) {
      if (e instanceof RequestError && e.status === 409) {
        try {
          const snapshot = await request<ProgressView>(path, undefined, "GET");
          if (snapshot.id === run.id && snapshot.team_board) setReceipt(snapshot.team_board);
          setError("任务板已变化，请确认最新进度后重试。");
        } catch {
          setError("无法同步最新进度，请刷新后核对。");
        }
      } else {
        setError("未确认取消结果，请核对任务进度。");
      }
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  if (!tasks.length)
    return <p className="mt-2 text-[var(--ink-soft)]">自主协作 · {active ? "按需分工，暂无子任务" : "本轮未分工"}</p>;

  return (
    <section aria-label="协作任务板" className="mt-2 rounded-xl border border-[var(--hairline)] px-3 py-2">
      <h4 className="font-medium" role="status">
        自主协作 · 已完成 {tasks.filter((task) => task.status === "completed").length}/{tasks.length} 项
      </h4>
      <ul className="mt-1 max-h-[22dvh] overflow-y-auto divide-y divide-[var(--hairline)]">
        {tasks.map((task) => (
          <li key={task.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1.5 tabular-nums">
            <span className="font-medium">{task.id} · 成员 {task.member}</span>
            <span>{statusText[task.status]}{reasons[task.reason] && " · " + reasons[task.reason]}</span>
            <span className="text-[var(--ink-soft)]">
              尝试 {task.attempt} 次 · 证据线索 {task.evidence_count} 条
              {!!task.sent_count && ` · 发出 ${task.sent_count} 条`}
              {!!task.unconfirmed_count && `（未确认 ${task.unconfirmed_count} 条）`}
              {!!task.delivered_count && ` · 收到 ${task.delivered_count} 条`}
              {!!task.pending_verify_count && ` · 待核对 ${task.pending_verify_count} 条`}
              {!!task.recheck_read_count && ` · 本次完成补查 ${task.recheck_read_count} 条`}
              {!!task.peer_read_count && ` · 本次另行查读 ${task.peer_read_count} 条`}
              {task.depends_on.length > 0 && " · 依赖 " + task.depends_on.join("、")}
            </span>
            {active && (task.status === "queued" || task.status === "running") && (
              <button type="button" className="ml-auto text-[var(--danger-text)] hover:underline disabled:opacity-50"
                disabled={disabled || busy} onClick={() => cancel(task.id)}>取消 {task.id}</button>
            )}
          </li>
        ))}
      </ul>
      {tasks.some((task) => task.sent_count) && (
        <p className="text-[var(--ink-soft)]">收到表示线索已进入成员规划。另行查读表示成员也读过相应原文，仍须核验结论。</p>
      )}
      {error && <p role="alert" className="text-[var(--danger-text)]">{error}</p>}
    </section>
  );
}
