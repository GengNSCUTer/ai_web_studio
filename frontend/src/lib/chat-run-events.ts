import type {
  CitationAudit,
  ContextGovernanceInfo,
  ExternalSource,
  ToolTraceEvent,
} from "@/lib/types";

export type RunProgress = {
  steps: { name: string; status: string }[];
  waits: { kind: string; id: string; status: string }[];
  artifact_ids: string[];
  usage: { input_tokens?: number; output_tokens?: number; estimated?: boolean };
};
export type GoalControl = {
  revision: number;
  phase: "active" | "pausing" | "paused" | "closed";
  turn: number;
  step: number;
  verified: number;
  total: number;
  pending: boolean;
  deadline_at?: string | null;
};

export function latestGoal(current?: GoalControl, next?: GoalControl) {
  if (!current) return next;
  if (!next || next.revision < current.revision) return current;
  if (next.revision === current.revision && (current.phase === "closed" ||
      next.turn < current.turn || (next.turn === current.turn && next.step < current.step)))
    return current;
  return next;
}

export type TeamBoard = {
  version: number;
  tasks: {
    id: string;
    member: string;
    status: "queued" | "running" | "completed" | "failed" | "blocked" | "cancelled";
    reason: string;
    attempt: number;
    depends_on: string[];
    evidence_count: number;
    sent_count?: number;
    delivered_count?: number;
    peer_read_count?: number;
    pending_verify_count?: number;
    recheck_read_count?: number;
    unconfirmed_count?: number;
  }[];
};

export function latestBoard(current?: TeamBoard | null, next?: TeamBoard | null) {
  return current && (!next || current.version > next.version) ? current : next;
}

export type ChatRunSnapshot = {
  team_mode?: boolean;
  team_board?: TeamBoard | null;
  goal_control?: GoalControl;
  handoff_available?: boolean;
  parallel_analysis?: boolean;
  execution_mode?: "interactive" | "background";
  source?: "chat" | "schedule";
  schedule_id?: string | null;
  scheduled_at?: string | null;
  progress?: RunProgress;
  id: string;
  conversation_id: string;
  assistant_message_id: string;
  status: string;
  phase?: string;
  waiting_tools?: ToolTraceEvent[];
  error_code?: string | null;
  history_mode?: "complete" | "current_turn_only";
  can_answer_current_turn?: boolean;
  content: string;
  reasoning_content: string;
  external_sources: ExternalSource[];
  context_info: ContextGovernanceInfo;
  citation_audit: CitationAudit | null;
  last_event_id: number;
};

export function chatRunFailureMessage(code?: string | null): string | null {
  if (code === "provider_empty_response")
    return "模型未返回有效正文，请重新生成。";
  if (code === "provider_busy")
    return "模型服务暂时繁忙，请稍后重试。";
  if (code === "provider_refused")
    return "模型拒绝回答本次请求，请调整问题后重试。";
  if (code === "provider_stream_invalid")
    return "模型返回了无法识别的响应，本轮未正常完成。";
  if (code === "provider_stream_incomplete")
    return "模型响应中断，未收到完整的结束信号。";
  if (code === "context_summary_rebuilding")
    return "较早对话正在后台恢复摘要，本轮尚未生成回答。请稍后重新生成。";
  if (code === "context_summary_rebuild_failed")
    return "历史摘要恢复失败，本轮未使用不完整历史回答。请重试摘要恢复，或检查模型设置。";
  if (code === "context_budget_exceeded")
    return "系统提示、当前问题或图片超过本轮输入预算。请缩短问题或系统提示、减少图片，或将大段材料作为文件附件上传。";
  if (code === "team_budget_exhausted")
    return "自主协作已达到共享请求、工具调用或时间上限。";
  if (code === "branch_budget_exhausted")
    return "本次并行审阅已达到模型请求、工具调用或时间上限。";
  if (code === "tool_runtime_changed")
    return "工具运行版本已变更，旧执行已中断，请核对原有成果后重新发起。";
  if (code === "knowledge_scope_changed")
    return "知识库权限或片段已变化，请重新核对资料后重试。";
  if (code === "tool_state_unavailable")
    return "工具执行状态无法安全恢复，请核对已有成果后重新发起任务。";
  if (code === "memory_scope_changed")
    return "记忆范围已变化，请核对授权后重试。";
  if (code === "schedule_scope_changed")
    return "计划资料或范围已变化，请重新核对计划。";
  if (code === "output_token_limit")
    return "模型达到本次输出 Token 上限，可查看已发布的部分正文。";
  if (code === "output_budget_exhausted")
    return "回答超过本次任务的保存上限，请缩小回答范围后重试。";
  if (code === "answer_review_budget_exhausted")
    return "回答超出可审核范围，本轮未发布未经核实的正文。";
  return null;
}

export function runMessageStatus(status: string) {
  if (status === "succeeded") return "done";
  if (status === "cancelled") return "cancelled";
  if (["failed", "expired", "interrupted"].includes(status)) return "failed";
  return "streaming";
}

export type ProgressView = Pick<
  ChatRunSnapshot,
  | "id"
  | "status"
  | "phase"
  | "context_info"
  | "error_code"
  | "source"
  | "goal_control"
  | "handoff_available"
  | "team_mode"
  | "team_board"
  | "parallel_analysis"
  | "execution_mode"
  | "progress"
  | "schedule_id"
  | "scheduled_at"
  | "last_event_id"
>;
export function canPreviewHandoff(run: ProgressView) {
  return (
    run.handoff_available === true &&
    run.source === "chat" &&
    !run.schedule_id &&
    !run.parallel_analysis &&
    runMessageStatus(run.status) !== "streaming"
  );
}

const progressEvents = new Set([
  "context_info", "run_status", "run_snapshot", "run_mode", "run_progress", "run_phase",
  "goal_control", "team_board", "done", "model_error",
]);

// 详情页还要提示轨迹有新节点。正文和思考片段仅推进订阅游标，不重绘进度面板。
const timelineEvents = new Set([
  "tool_agent_progress", "tool_agent_plan_repair", "tool_call_start", "tool_call_end",
  "tool_call_error", "tool_call_timeout", "tool_result_reused", "provider_retry", "provider_usage",
]);

export function isProgressEvent(event: Record<string, unknown>, includeTimeline = false) {
  const type = event.type;
  return typeof type === "string" && (progressEvents.has(type) || (includeTimeline && timelineEvents.has(type)));
}

export function updateProgress(
  current: ProgressView,
  event: Record<string, unknown>,
): ProgressView {
  if (
    event.run_id !== current.id ||
    Number(event.event_id) < current.last_event_id
  )
    return current;
  if (event.type === "run_snapshot") {
    const snapshot = event.run as ChatRunSnapshot;
    if (snapshot.id !== current.id) return current;
    return {
      ...snapshot,
      ...(current.goal_control && { goal_control: latestGoal(current.goal_control, snapshot.goal_control) }),
      ...(current.team_board && { team_board: latestBoard(current.team_board, snapshot.team_board) }),
    };
  }
  const next = { ...current, last_event_id: Number(event.event_id) };
  if (event.type === "run_phase" && current.status === "running"
      && (event.phase === "generate" || event.phase === "review"))
    next.phase = event.phase;
  if (event.type === "team_board" && current.team_mode)
    next.team_board = latestBoard(current.team_board, event.team_board as TeamBoard);
  if (event.type === "goal_control")
    next.goal_control = latestGoal(current.goal_control, event.goal_control as GoalControl);
  if (event.type === "context_info")
    next.context_info = event.info as ContextGovernanceInfo;
  if (
    (event.type === "model_error" || event.type === "run_status") &&
    typeof event.error_code === "string"
  )
    next.error_code = event.error_code;
  if (event.type === "run_mode" && event.execution_mode === "background")
    next.execution_mode = "background";
  if (event.type === "run_progress")
    next.progress = event.progress as RunProgress;
  if (event.type === "run_status" && typeof event.status === "string") {
    if (event.status !== current.status) delete next.phase;
    next.status = event.status;
  }
  if (event.type === "done") next.status = "succeeded";
  if (event.type === "model_error" && typeof event.status === "string")
    next.status = event.status;
  return next;
}

export async function subscribeChatRun(
  runId: string,
  signal: AbortSignal,
  onEvent: (event: Record<string, unknown>) => void,
  after = 0,
) {
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  const path = "/api/backend/chat/runs/" + encodeURIComponent(runId);
  return new Promise<void>((resolve, reject) => {
    let source: EventSource;
    let lastHandled = after,
      consecutiveErrors = 0,
      settled = false;
    let lastSnapshot = -1;
    function connect() {
      source = new EventSource(
        path + "/events" + (lastHandled ? "?after=" + lastHandled : ""),
      );
      source.addEventListener("chat", handleMessage);
      source.addEventListener("error", handleError);
    }
    function disconnect() {
      source.removeEventListener("chat", handleMessage);
      source.removeEventListener("error", handleError);
      source.close();
    }
    function finish(error?: unknown) {
      if (settled) return;
      settled = true;
      if (source.readyState !== EventSource.CLOSED) disconnect();
      signal.removeEventListener("abort", abort);
      if (error) reject(error);
      else resolve();
    }
    function abort() {
      finish(new DOMException("Aborted", "AbortError"));
    }
    function apply(event: Record<string, unknown>, sequence: number) {
      const snapshot =
        event.type === "run_snapshot"
          ? (event.run as ChatRunSnapshot)
          : undefined;
      if (
        event.type === "run_snapshot" &&
        (!snapshot ||
          typeof snapshot.status !== "string" ||
          (snapshot.id !== undefined && snapshot.id !== runId))
      )
        throw Error("快照游标无效");
      // 早期重启事件在序号递增前生成快照，外层事件序号才是正确的续传位置。
      if (snapshot) event.run = { ...snapshot, last_event_id: sequence };
      if (snapshot) lastSnapshot = sequence;
      onEvent({ ...event, run_id: runId });
      lastHandled = sequence;
      consecutiveErrors = 0;
      const status =
        snapshot?.status ??
        (event.type === "run_status" ? String(event.status) : "");
      if (event.type === "done" || runMessageStatus(status) !== "streaming")
        finish();
    }
    // 普通断线由浏览器原生续传。序号有缺口时，原生游标已越过缺口，先从同一运行读取权威快照。
    async function fillGap(sequence: number) {
      disconnect();
      const response = await fetch(path, { cache: "no-store", signal });
      if (!response.ok) throw Error("运行快照暂不可用，请刷新后重试。");
      const run: ChatRunSnapshot = await response.json();
      if (settled) return;
      if (
        run.id !== runId ||
        !Number.isSafeInteger(run.last_event_id) ||
        run.last_event_id < sequence
      )
        throw Error("运行快照落后于事件游标。");
      apply(
        {
          type: "run_snapshot",
          run_id: runId,
          event_id: run.last_event_id,
          run,
        },
        run.last_event_id,
      );
      if (!settled) connect();
    }
    function handleMessage(message: Event) {
      try {
        const frame = message as MessageEvent<string>;
        const event = JSON.parse(frame.data) as Record<string, unknown>;
        const sequence = event?.event_id;
        if (
          typeof sequence !== "number" ||
          !Number.isSafeInteger(sequence) ||
          sequence < 0 ||
          frame.lastEventId !== runId + ":" + sequence ||
          (event.run_id !== undefined && event.run_id !== runId)
        )
          throw Error("订阅事件游标无效");
        const snapshot = event.type === "run_snapshot";
        if (
          sequence < lastHandled ||
          (sequence === lastHandled && (!snapshot || sequence === lastSnapshot))
        )
          return;
        if (!snapshot && sequence > lastHandled + 1) {
          void fillGap(sequence).catch(finish);
          return;
        }
        apply(event, sequence);
      } catch (error) {
        finish(error);
      }
    }
    function handleError() {
      if (
        source.readyState === EventSource.CLOSED ||
        ++consecutiveErrors >= 5
      ) {
        finish(new Error("聊天订阅已中断，请检查登录或网络后重新打开会话。"));
      }
    }
    connect();
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) abort();
  });
}
