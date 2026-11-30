import type { CitationAudit, ContextGovernanceInfo, ExternalSource, ToolTraceEvent } from "@/lib/types";

export type ChatRunSnapshot = {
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
  if (code === "context_summary_rebuilding") return "较早对话正在后台恢复摘要，本轮尚未生成回答。请稍后重新生成。";
  if (code === "context_summary_rebuild_failed") return "历史摘要恢复失败，本轮未使用不完整历史回答。请重试摘要恢复，或检查模型设置。";
  if (code === "context_budget_exceeded") return "系统提示、当前问题或图片超过本轮输入预算。请缩短问题或系统提示、减少图片，或将大段材料作为文件附件上传。";
  if (code === "output_token_limit") return "模型达到本次输出 Token 上限，可查看已发布的部分正文。";
  if (code === "output_budget_exhausted") return "回答超过本次任务的保存上限，请缩小回答范围后重试。";
  if (code === "answer_review_budget_exhausted") return "回答超出可审核范围，本轮未发布未经核实的正文。";
  return null;
}

export function runMessageStatus(status: string) {
  if (status === "succeeded") return "done";
  if (status === "cancelled") return "cancelled";
  if (["failed", "expired", "interrupted"].includes(status)) return "failed";
  return "streaming";
}

export async function subscribeChatRun(
  runId: string,
  signal: AbortSignal,
  onEvent: (event: Record<string, unknown>) => void,
) {
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  return new Promise<void>((resolve, reject) => {
    // 同源Cookie由Next代理转换鉴权；SSE分帧、断线重连和Last-Event-ID由浏览器负责。
    const source = new EventSource(`/api/backend/chat/runs/${encodeURIComponent(runId)}/events`);
    let lastHandled = 0, consecutiveErrors = 0, settled = false;

    function finish(error?: unknown) {
      if (settled) return;
      settled = true;
      source.close();
      source.removeEventListener("chat", handleMessage);
      source.removeEventListener("error", handleError);
      signal.removeEventListener("abort", abort);
      if (error) reject(error);
      else resolve();
    }

    function abort() { finish(new DOMException("Aborted", "AbortError")); }

    function handleMessage(message: Event) {
      try {
        const frame = message as MessageEvent<string>;
        const event = JSON.parse(frame.data) as Record<string, unknown>;
        const sequence = event?.event_id;
        if (!Number.isSafeInteger(sequence) || Number(sequence) < 0 || frame.lastEventId !== `${runId}:${sequence}`) {
          throw new Error("订阅事件游标无效");
        }
        // 此序号只做业务去重；续传游标由EventSource保存，不用它手动重建连接。
        if (Number(sequence) < lastHandled || (sequence === lastHandled && event.type !== "run_snapshot")) return;
        onEvent(event);
        lastHandled = Number(sequence);
        consecutiveErrors = 0;
        // 工具步骤也有succeeded/failed，不能据此提前关闭整条Chat订阅。
        const isRunState = event.type === "run_snapshot" || event.type === "run_status";
        const state = event.type === "run_snapshot" ? (event.run as ChatRunSnapshot).status : String(event.status ?? "");
        if (event.type === "done" || event.type === "model_error" || (isRunState && runMessageStatus(state) !== "streaming")) finish();
      } catch (error) {
        // 原生游标可能已前进，坏事件不能忽略后继续，须显式失败后由页面恢复。
        finish(error);
      }
    }

    function handleError() {
      consecutiveErrors += 1;
      // 不手写重试/退避；仅防止没有业务进展时无限占用界面。
      if (source.readyState === EventSource.CLOSED || consecutiveErrors >= 5) {
        finish(new Error("聊天订阅已中断，请检查登录或网络后重新打开会话。"));
      }
    }

    source.addEventListener("chat", handleMessage);
    source.addEventListener("error", handleError);
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) abort();
  });
}
