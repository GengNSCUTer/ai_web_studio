"use client";
import Link from "next/link";
import { ChevronRight, ListOrdered } from "lucide-react";
import { ActivityMark } from "./activity-mark";
import styles from "./activity.module.css";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { request, statuses, time } from "@/lib/assistant";
import {
  canPreviewHandoff,
  isProgressEvent,
  chatRunFailureMessage,
  runMessageStatus,
  subscribeChatRun,
  updateProgress,
  type ChatRunSnapshot,
  type ProgressView,
} from "@/lib/chat-run-events";
import { Branches } from "./branches";
import { TeamProgress } from "./team-progress";
import { GoalControls } from "./goal-controls";
import { RunHandoff } from "./run-handoff";
import { RunTimeline } from "./run-timeline";
import { Deliveries } from "../deliveries/deliveries";
import { contextReport } from "@/lib/run-context";
import { taskLink } from "@/lib/workspace";

const states: Record<string, string> = {
  ...statuses,
  waiting_tool: "等待工具",
  interrupted: "已中断",
  cancel_requested: "正在取消",
  awaiting_approval: "待审批",
};
export function RunProgressPanel({
  run,
  project,
  inline = false,
  branch,
  onChange,
}: {
  run: ProgressView;
  project: string | null;
  inline?: boolean;
  branch?: string;
  onChange: (run: ProgressView) => void;
}) {
  const [busy, lock] = useState(false);
  const [error, fail] = useState("");
  const active = [
    "queued",
    "running",
    "waiting_tool",
    "waiting_approval",
  ].includes(run.status);
  const background = run.execution_mode === "background";
  const progress = run.progress;
  const usage = progress?.usage;
  const paused = run.goal_control?.phase === "paused" && (run.status === "waiting_tool" || run.status === "running");
  const phase = !paused && run.status === "running" && (
    run.phase === "review" ? "复核回答" : run.phase === "generate" ? "生成回答" : null
  );
  const { warnings, lines } = contextReport(run.context_info, run.error_code);
  if (run.error_code === "knowledge_scope_changed" || run.error_code === "tool_state_unavailable") {
    const message = chatRunFailureMessage(run.error_code);
    if (message) warnings.push(message);
  }
  async function act(mode: "cancel" | "background") {
    if (
      busy ||
      !active ||
      !confirm(
        mode === "cancel"
          ? run.parallel_analysis || run.team_mode
            ? "停止父任务及所有子任务？请核对已提交的作业。"
            : "停止这次运行？已提交的操作仍需核对。"
          : "将本次运行转到后台？运行不会重新开始，关闭页面后可在任务中心继续查看。",
      )
    )
      return;
    lock(true);
    fail("");
    try {
      const next = await request<ChatRunSnapshot>(
        "chat/runs/" + encodeURIComponent(run.id) + "/" + mode,
        mode === "cancel" ? {} : { background_confirmed: true },
      );
      onChange(next);
    } catch (e) {
      fail(e instanceof Error ? e.message : "操作未确认，请刷新运行。");
    } finally {
      lock(false);
    }
  }
  const detail = (
    <div className={styles.detail}>
      {run.schedule_id && (
        <Link
          href={taskLink("schedules", project || "none", {
            schedule: run.schedule_id,
            run: run.id,
          })}
        >
          来源计划 ·{" "}
          {run.scheduled_at
            ? time(run.scheduled_at) + "（北京时间）"
            : "手动运行"}{" "}
          →
        </Link>
      )}
      {!!progress?.steps?.length && (
        <ol className={styles.flow} aria-label="最近步骤">
          {progress.steps.map((step, i) => (
            <li key={i}>
              <ActivityMark status={step.status} />
              {i + 1}. {run.schedule_id && step.name === "等待确认写回" ? "已提交写回申请" : step.name}
              {!(run.schedule_id && step.status === "succeeded") &&
                " · " + (states[step.status] || step.status)}
            </li>
          ))}
        </ol>
      )}
      {progress?.waits?.map((wait) => (
        <div className="flex items-center gap-2" key={wait.kind + wait.id}>
          <ActivityMark status={wait.status} />
          <span>{wait.kind === "approval" ? "审批" : wait.kind === "branch" ? "子任务" : "沙箱"}
            {" · "}{states[wait.status] || wait.status} · {wait.id}</span>
        </div>
      ))}
      {active && !!progress?.artifact_ids?.length && (
        <p>成果 · {progress.artifact_ids.join("、")}</p>
      )}
      {usage && (usage.input_tokens != null || usage.output_tokens != null) && (
        <p>
          Token{usage.estimated ? " 估算" : ""} · 输入{" "}
          {usage.input_tokens ?? "—"} · 输出 {usage.output_tokens ?? "—"}
        </p>
      )}
      {lines.length > 0 && (
        <div className="grid gap-1 border-t border-[var(--hairline)] pt-2">
          <h4 className="font-medium">上下文范围</h4>
          {lines.map((line) => (
            <p key={line}>{line}</p>
          ))}
          {!run.schedule_id && (
            <Link
              className="text-[var(--accent-strong)]"
              href="/settings?tab=memory"
            >
              管理长期记忆 →
            </Link>
          )}
        </div>
      )}
      <p className={styles.caption}>进度记录截至事件 {run.last_event_id}</p>
    </div>
  );
  return (
    <section
      className={styles.panel}
      data-inline={inline || undefined}
      aria-label="运行进度"
    >
      <div className={styles.header}>
        <span role="status">
          <ActivityMark status={paused ? "paused" : run.status} />
          <span>
            {run.parallel_analysis && "父任务 · "}
            {background ? "后台" : "对话"} ·{" "}
            {paused
              ? "已暂停"
              : run.status === "succeeded"
              ? run.schedule_id
                ? "计划执行已结束"
                : "运行已完成"
              : states[run.status] || run.status}
            {phase && " · " + phase}
          </span>
        </span>
        {active &&
          !background &&
          !run.schedule_id &&
          run.status !== "waiting_approval" && (
            <button
              className="font-medium text-[var(--accent-strong)] hover:underline"
              type="button"
              disabled={busy}
              onClick={() => act("background")}
            >
              转后台
            </button>
          )}
        {(!inline || run.schedule_id) && active && (
          <button
            className="font-medium text-[var(--danger-text)] hover:underline"
            type="button"
            disabled={busy}
            onClick={() => act("cancel")}
          >
            {run.parallel_analysis ? "停止父任务" : "停止运行"}
          </button>
        )}
        {active && run.goal_control?.phase !== "paused" && (run.status === "waiting_approval" || progress?.waits?.some((wait) => wait.kind !== "branch")) && (
          <Link
            className="text-[var(--accent-strong)]"
            href={taskLink("pending", project || "none")}
          >
            查看待办
          </Link>
        )}
        {inline && (
          <Link
            className="text-[var(--accent-strong)]"
            href={taskLink("runs", project || "none", {
              source: "chat",
              run: run.id,
            })}
          >
            任务详情 →
          </Link>
        )}
      </div>
      {run.goal_control && (
        <GoalControls key={run.id} run={run} control={run.goal_control} disabled={busy} />
      )}
      {run.team_mode && (
        <TeamProgress key={run.id} inline={inline} run={run} active={active} disabled={busy} />
      )}
      {warnings.map((warning) => (
        <p key={warning} className="mt-1 text-[var(--danger-text)]">
          {warning}
        </p>
      ))}
      {!inline && project && canPreviewHandoff(run) && (
        <RunHandoff key={JSON.stringify([project, run.id])} run={run.id} project={project} />
      )}
      <details className="mt-1">
        <summary className={styles.summary}>
          <ChevronRight size={15} className={styles.arrow} aria-hidden />
          <ListOrdered size={16} aria-hidden />步骤、上下文与用量
          {!!progress?.steps?.length && <span className={styles.caption}>最近 {progress.steps.length} 条</span>}
        </summary>
        {detail}
      </details>
      {!inline && <RunTimeline key={run.id} run={run.id} latest={run.last_event_id} />}
      {!inline && run.parallel_analysis && (
        <Branches
          key={run.id}
          run={run.id}
          project={project}
          active={runMessageStatus(run.status) === "streaming"}
          selected={branch}
        />
      )}
      {!inline && runMessageStatus(run.status) !== "streaming" && (
        <Deliveries
          key={run.id}
          project={project}
          run={run.id}
          expected={progress?.artifact_ids}
        />
      )}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}
export function LiveRun({
  id,
  branch,
  project,
}: {
  id: string;
  branch?: string;
  project: string | null;
}) {
  const [run, setRun] = useState<ProgressView>();
  const [error, fail] = useState("");
  const [attempt, retry] = useState(0);
  const router = useRouter();
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    async function load() {
      const snapshot = await request<ChatRunSnapshot>(
        "chat/runs/" + encodeURIComponent(id),
      );
      if (signal.aborted) return;
      if (snapshot.id !== id) throw Error("运行编号不一致");
      setRun(snapshot);
      fail("");
      if (runMessageStatus(snapshot.status) !== "streaming") return;
      await subscribeChatRun(
        id,
        signal,
        (event) => {
          if (!signal.aborted && isProgressEvent(event, true))
            setRun((current) => current && updateProgress(current, event));
        },
        snapshot.last_event_id,
      );
      if (signal.aborted) return;
      router.refresh();
      // 终态事件只含进度，需从最终快照读取是否可续办。
      if (project && snapshot.source === "chat" && !snapshot.parallel_analysis) {
        const final = await request<ChatRunSnapshot>(
          "chat/runs/" + encodeURIComponent(id), undefined, "GET", signal,
        );
        if (!signal.aborted && final.id === id)
          setRun((old) => !old || final.last_event_id >= old.last_event_id ? final : old);
      }
    }
    void load().catch((e) => {
      if (!signal.aborted) fail(e.message);
    });
    return () => controller.abort();
  }, [id, attempt, project, router]);
  if (error)
    return (
      <p role="alert">
        {error} <button onClick={() => retry((n) => n + 1)}>重新连接</button>
      </p>
    );
  return run?.id === id ? (
    <RunProgressPanel
      key={id}
      run={run}
      branch={branch}
      project={project}
      onChange={(next) =>
        setRun((old) =>
          !old || next.last_event_id >= old.last_event_id ? next : old,
        )
      }
    />
  ) : (
    <p>读取运行进度…</p>
  );
}
