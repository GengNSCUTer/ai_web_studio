"use client";

import { useRef, useState } from "react";
import { Pause, Play, SlidersHorizontal } from "lucide-react";
import styles from "./activity.module.css";
import { request, RequestError, time } from "@/lib/assistant";
import { latestGoal, type GoalControl, type ProgressView } from "@/lib/chat-run-events";

type Command = "pause" | "resume" | "steer";
const actionClass = "font-medium text-[var(--accent-strong)] hover:underline disabled:opacity-50";

export function GoalControls({ run, control, disabled }: {
  run: ProgressView;
  control: GoalControl;
  disabled: boolean;
}) {
  const [receipt, setReceipt] = useState<GoalControl>();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const sending = useRef(false);
  // 回执和事件可能乱序。相同版本以事件流的核验进度为准，不用操作回执覆盖运行快照。
  const goal = latestGoal(receipt, control) ?? control;
  const paused = goal.phase === "paused";
  const closed = goal.phase === "closed" || !["queued", "running", "waiting_tool", "waiting_approval"].includes(run.status);
  const waiting = run.status === "waiting_approval" || (run.status === "waiting_tool" && !paused);
  const editable = !closed && !waiting;
  const blocked = disabled || busy;
  const path = "chat/runs/" + encodeURIComponent(run.id) + "/goal";

  async function send(action: Command) {
    if (sending.current || blocked || !editable) return;
    const instruction = draft.trim();
    if (action === "steer" && (!instruction || goal.pending)) return;
    sending.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await request<GoalControl>(path, {
        action,
        revision: goal.revision,
        ...(action === "steer" && { instruction }),
      });
      setReceipt(result);
      if (action === "steer") {
        setDraft("");
        setEditing(false);
      }
    } catch (e) {
      if (e instanceof RequestError && e.status === 409) {
        try {
          setReceipt(await request<GoalControl>(path, undefined, "GET"));
          setError("状态已变化，操作未提交。请核对最新进度后重试。");
        } catch {
          setError("无法同步最新进度，请刷新后核对。");
        }
      } else {
        setError(e instanceof RequestError ? e.message : "未收到操作回执，请先核对进度。");
      }
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  return (
    <section aria-label="规划控制" aria-busy={busy} className={styles.goal}>
      <div className={styles.bar}>
        <span className="tabular-nums" role="status">
          <span>{closed ? "规划已结束" : paused ? "规划已暂停" : goal.phase === "pausing" ? "正在暂停" : "自动规划"}
          {" · 第 "}{goal.turn} 阶段 · {goal.step} 步</span>
          {goal.total > 0 && (
            <>
              <span className={styles.meter} aria-hidden>
                <span style={{ width: `${100 * goal.verified / goal.total}%` }} />
              </span>
              <span>已核验 {goal.verified}/{goal.total} 项</span>
            </>
          )}
        </span>
        {editable && goal.phase !== "pausing" && (
          <button type="button" className={actionClass} disabled={blocked}
            onClick={() => send(paused ? "resume" : "pause")}>
            {paused ? <Play size={14} aria-hidden /> : <Pause size={14} aria-hidden />}
            {paused ? "恢复规划" : "暂停规划"}
          </button>
        )}
        {editable && !goal.pending && (
          <button type="button" className={actionClass} aria-expanded={editing} disabled={blocked}
            onClick={() => setEditing(!editing)}>
            <SlidersHorizontal size={14} aria-hidden />{editing ? "收起" : "调整规划重点"}
          </button>
        )}
      </div>
      {!closed && goal.phase === "pausing" && <p>将在下一次规划前暂停，已提交的操作仍会继续。</p>}
      {!closed && (goal.deadline_at || paused) && (
        <p className={styles.caption}>
          {goal.deadline_at && <>总截止时间 {time(goal.deadline_at)}（北京时间） · </>}暂停不延长总时限。
        </p>
      )}
      {goal.pending && <p role="status">{closed ? "本次规划已结束，补充内容未送达。" : "已收到补充，等待下一次规划读取。"}</p>}
      {editable && editing && !goal.pending && (
        <form className="grid min-w-0 gap-2 rounded-xl bg-[var(--soft-bg)] p-3"
          onSubmit={(event) => { event.preventDefault(); void send("steer"); }}>
          <label className="grid gap-1">
            <span>下一步优先核对什么？</span>
            <textarea value={draft} onChange={(event) => setDraft(event.target.value)}
              disabled={blocked} maxLength={160} rows={2} required
              className="w-full min-w-0 resize-y rounded-lg border border-[var(--control-border)] p-2"
              placeholder="例如，先对照两份资料中的时间差异" />
          </label>
          <p>仅调整原任务内的规划重点，不增加授权。下一次规划时读取，暂停后需恢复。请勿填写个人信息、链接或凭据。</p>
          <div className="flex justify-between">
            <span className="tabular-nums">{draft.length}/160</span>
            <button type="submit" disabled={blocked || !draft.trim()} className={actionClass}>提交重点</button>
          </div>
        </form>
      )}
      {error && <p role="alert" className="text-[var(--danger-text)]">{error}</p>}
    </section>
  );
}
