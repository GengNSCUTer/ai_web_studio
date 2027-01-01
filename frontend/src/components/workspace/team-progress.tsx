"use client";

import { useRef, useState } from "react";
import { ChevronRight, GitFork, UsersRound } from "lucide-react";
import { ActivityMark } from "./activity-mark";
import styles from "./activity.module.css";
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

export function TeamProgress({ run, active, disabled, inline }: {
  inline: boolean;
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

  const done = tasks.filter((task) => task.status === "completed").length;
  const running = tasks.filter((task) => task.status === "running").length;
  const issues = tasks.filter((task) => task.status === "failed" || task.status === "blocked").length;
  return (
    <section aria-label="协作任务板" className={styles.team}>
      <details open={!inline || undefined}>
        <summary>
          <ChevronRight size={15} className={styles.arrow} aria-hidden />
          <UsersRound size={16} aria-hidden />
          <span role="status">自主协作 · 已完成 {done}/{tasks.length} 项</span>
          {!!running && <span className="text-[var(--accent-strong)]">{running} 项核查中</span>}
          {!!issues && <span className="text-[var(--danger-text)]">{issues} 项失败或阻断</span>}
        </summary>
        <ul className={styles.members}>
          {tasks.map((task) => (
            <li key={task.id} data-status={task.status}>
              <div className={styles.bar}>
                <ActivityMark status={task.status} />
                <strong>{task.id} · 成员 {task.member}</strong>
                <span>{statusText[task.status]}</span>
              </div>
              {Object.hasOwn(reasons, task.reason) && <p>{reasons[task.reason]}</p>}
              <p>
                尝试 {task.attempt} 次 · 证据线索 {task.evidence_count} 条
                {!!task.sent_count && ` · 发出 ${task.sent_count} 条`}
                {!!task.unconfirmed_count && `（未确认 ${task.unconfirmed_count} 条）`}
                {!!task.delivered_count && ` · 收到 ${task.delivered_count} 条`}
                {!!task.pending_verify_count && ` · 待核对 ${task.pending_verify_count} 条`}
                {!!task.recheck_read_count && ` · 本次完成补查 ${task.recheck_read_count} 条`}
                {!!task.peer_read_count && ` · 本次另行查读 ${task.peer_read_count} 条`}
              </p>
              <div className={styles.bar}>
                {task.depends_on.length > 0 && (
                  <p className="flex items-center gap-1">
                    <GitFork size={14} aria-hidden />依赖 {task.depends_on.join("、")}
                  </p>
                )}
                {active && (task.status === "queued" || task.status === "running") && (
                  <button type="button" className="mt-2 ml-auto text-xs text-[var(--danger-text)] hover:underline disabled:opacity-50"
                    disabled={disabled || busy} onClick={() => cancel(task.id)}>取消 {task.id}</button>
                )}
              </div>
            </li>
          ))}
        </ul>
        <p className={styles.caption}>
          {tasks.some((task) => task.sent_count) && "收到表示线索已进入成员规划。另行查读表示成员也读过相应原文，仍须核验结论。"}
          成员完成不代表结论已核实，请核对最终回答的引用。
        </p>
      </details>
      {error && <p role="alert" className="text-[var(--danger-text)]">{error}</p>}
    </section>
  );
}
