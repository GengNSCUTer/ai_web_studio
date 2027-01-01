import { Check, CircleAlert, CircleDashed, CircleMinus, Clock3, Pause, RotateCcw, Zap } from "lucide-react";
import styles from "./activity.module.css";

const marks = {
  success: Check, error: CircleAlert, active: Zap, paused: Pause,
  waiting: Clock3, stopped: CircleMinus, retry: RotateCcw, neutral: CircleDashed,
};

function tone(status: string) {
  switch (status) {
    case "succeeded": case "completed": case "tool_succeeded": case "repair_repaired":
    case "success": case "approved": case "consumed": return "success";
    case "failed": case "expired": case "interrupted": case "blocked": case "rejected":
    case "tool_call_error": case "tool_call_timeout": case "repair_exhausted": return "error";
    case "running": case "generate": case "review": case "tool_call_start": return "active";
    case "waiting_tool": case "queued": case "pending": case "waiting_approval":
    case "awaiting_approval": case "tool_execution_pending": case "tool_confirmation_required":
    case "sandbox_confirmation_required": return "waiting";
    case "paused": return "paused";
    case "cancel_requested": case "cancelled": return "stopped";
    case "requeued": case "resumed": case "repair_scheduled": case "retry_busy": case "retry_empty": return "retry";
    default: return "neutral";
  }
}

export function ActivityMark({ status }: { status: string }) {
  const kind = tone(status);
  const Icon = marks[kind];
  return <span className={styles.mark} data-tone={kind} aria-hidden><Icon size={14} strokeWidth={2.25} /></span>;
}
