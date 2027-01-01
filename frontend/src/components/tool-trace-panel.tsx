"use client";

import { memo, useEffect, useState } from "react";
import { ChevronRight, Wrench } from "lucide-react";
import { ActivityMark } from "./workspace/activity-mark";
import styles from "./workspace/activity.module.css";

import type { UILanguage } from "@/lib/settings";
import { shouldReplan, toolRunCards, traceReason } from "@/lib/tool-run-diagnostics";
import type { ExternalSource, ToolTraceEvent } from "@/lib/types";
import { citationAnchorId, revealCitationTarget } from "@/lib/citations";

function valueToText(value: unknown) {
  if (value === null || value === undefined || value === "") {
    return "-";
  }
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function selectedToolNames(event: ToolTraceEvent) {
  const tools = event.selected_tools ?? event.plan?.calls ?? [];
  return tools.map((tool) => tool.display_name || tool.tool_key || "tool").join("、");
}

export function toolEventKey(event: ToolTraceEvent, index: number) {
  if ("call_id" in event && event.call_id) {
    return `${event.type}-${event.call_id}-${index}`;
  }
  if (event.type === "tool_call_fallback" || event.type === "tool_fallback") {
    return `${event.type}-${event.from_call_id ?? "from"}-${event.to_call_id ?? "to"}-${index}`;
  }
  return `${event.type}-${index}`;
}

export function formatToolEvent(event: ToolTraceEvent, uiLanguage: UILanguage) {
  const isChinese = uiLanguage === "zh-CN";
  switch (event.type) {
    case "tool_agent_progress": {
      const continuing = event.decision === "replan";
      const count = event.new_usable_sources;
      const label = isChinese
        ? (continuing ? "根据进展继续补证" : "核查进展")
        : (continuing ? "Continuing to gather evidence" : "Evidence check");
      if (count == null) return label;
      return isChinese ? `${label} · 新增可用来源 ${count} 个` : `${label} · New usable sources: ${count}`;
    }
    case "tool_agent_terminal": return isChinese ? "工具运行结束" : "Tool run ended";
    case "tool_agent_budget_start": return isChinese ? "开始工具任务" : "Tool run started";
    case "tool_agent_budget_timeout": return isChinese ? "工具运行超时" : "Tool run timed out";
    case "tool_agent_decision": return isChinese ? "评估任务进展" : "Assessing progress";
    case "tool_agent_replan_required": return isChinese ? "按进展调整计划" : "Adjusting the plan based on progress";
    case "tool_agent_wait_resolved": return isChinese ? "等待结束" : "Wait resolved";
  }
  if (event.type === "tool_persistence") {
    return isChinese
      ? event.recovered ? "已恢复工具运行，复用已保存结果并继续未完成步骤" : "本轮工具计划和结果将持久化保存，支持Worker接管"
      : event.recovered ? "Tool run recovered from saved results" : "Tool plan and results are persisted for recovery";
  }
  if (event.type === "tool_result_reused") {
    return isChinese ? `复用已提交结果：${event.tool_key}（原时间点快照，未重新调用）` : `Reused committed result: ${event.tool_key} (original snapshot)`;
  }
  if (event.type === "tool_planner_start") {
    return isChinese
      ? `开始工具规划：${event.planner ?? "planner"}，候选工具 ${valueToText(event.available_tools_count)} 个`
      : `Tool planning started: ${event.planner ?? "planner"}, ${valueToText(event.available_tools_count)} candidate tool(s)`;
  }
  if (event.type === "tool_planner_llm_output") {
    return isChinese ? "LLM 工具规划已返回原始输出" : "LLM tool planner returned raw output";
  }
  if (event.type === "tool_agent_round_start") {
    return isChinese
      ? `工具规划第 ${valueToText(event.round)} 轮开始，已有观察 ${valueToText(event.observations_count)} 条`
      : `Tool round ${valueToText(event.round)} started with ${valueToText(event.observations_count)} observation(s)`;
  }
  if (event.type === "tool_agent_round_end") {
    const followUp = shouldReplan(event) ? (isChinese ? " · 继续规划" : " · Replanning") : "";
    return isChinese
      ? `工具规划第 ${valueToText(event.round)} 轮结束，来源 ${valueToText(event.sources_count)} 个${followUp}`
      : `Tool round ${valueToText(event.round)} finished, ${valueToText(event.sources_count)} source(s)${followUp}`;
  }
  if (event.type === "tool_candidate_selection") {
    return isChinese
      ? `候选工具选择完成：${valueToText(event.selected_count)} 个候选`
      : `Tool candidates selected: ${valueToText(event.selected_count)} candidate(s)`;
  }
  if (event.type === "tool_planner_end") {
    const tools = selectedToolNames(event);
    if (event.strategy === "disabled") {
      return isChinese ? "外部工具未启用，本轮不调用工具" : "External tools are disabled for this turn";
    }
    return isChinese
      ? `工具规划完成：${event.strategy ?? event.planner ?? "planner"}${tools ? `，选择 ${tools}` : "，未选择工具"}`
      : `Tool planning finished: ${event.strategy ?? event.planner ?? "planner"}${tools ? `, selected ${tools}` : ", no tool selected"}`;
  }
  if (event.type === "tool_schema_validation") {
    const status = event.status === "passed" ? (isChinese ? "通过" : "passed") : isChinese ? "失败" : "failed";
    return isChinese
      ? `参数 schema 校验${status}：${event.display_name ?? event.tool_key ?? "工具"}`
      : `Schema validation ${status}: ${event.display_name ?? event.tool_key ?? "tool"}`;
  }
  if (event.type === "tool_policy_check") {
    const status = event.status === "passed" ? (isChinese ? "通过" : "passed") : event.status === "denied" ? (isChinese ? "拒绝" : "denied") : isChinese ? "检查中" : "checking";
    return isChinese
      ? `工具权限检查${status}：${event.display_name ?? event.tool_key ?? "工具"}`
      : `Tool policy check ${status}: ${event.display_name ?? event.tool_key ?? "tool"}`;
  }
  if (event.type === "tool_confirmation_required") {
    return isChinese
      ? `需要用户确认：${event.display_name ?? event.tool_key ?? "工具"}${event.status === "waiting_approval" ? " 已生成持久化 Diff" : " 已被阻断"}`
      : `Confirmation required: ${event.display_name ?? event.tool_key ?? "tool"}${event.status === "waiting_approval" ? " has a durable Diff" : " was blocked"}`;
  }
  if (event.type === "tool_query_rewrite") {
    return isChinese
      ? `问题已改写：${event.rewritten_query ?? "未提供改写结果"}`
      : `Query rewritten: ${event.rewritten_query ?? "not provided"}`;
  }
  if (event.type === "tool_fallback") {
    return isChinese
      ? `工具规划回退：${event.from ?? "原规划器"} -> ${event.to ?? "兜底规划器"}`
      : `Tool planning fallback: ${event.from ?? "primary"} -> ${event.to ?? "fallback"}`;
  }
  if (event.type === "tool_plan") {
    const calls = event.plan?.calls ?? [];
    if (calls.length === 0) {
      return isChinese ? "本轮不需要调用外部工具" : "No external tool is needed for this turn";
    }
    const names = calls.map((call) => call.display_name || call.tool_key || "tool").join("、");
    return isChinese ? `已生成工具计划：${names}` : `Tool plan created: ${names}`;
  }
  if (event.type === "tool_workflow_start") {
    return isChinese
      ? `工具工作流开始：计划 ${valueToText(event.planned_calls)} 个，执行上限 ${valueToText(event.max_tool_calls)} 个`
      : `Tool workflow started: ${valueToText(event.planned_calls)} planned, max ${valueToText(event.max_tool_calls)}`;
  }
  if (event.type === "tool_workflow_batch") {
    return isChinese
      ? `工具执行批次 ${valueToText(event.step)}：${event.mode === "parallel" ? "并行" : "单步"}，${valueToText(event.tool_keys)}`
      : `Tool batch ${valueToText(event.step)}: ${event.mode === "parallel" ? "parallel" : "single"}, ${valueToText(event.tool_keys)}`;
  }
  if (event.type === "tool_workflow_step") {
    return isChinese
      ? `执行工具步骤 ${valueToText(event.step)}：${event.display_name ?? event.tool_key ?? "工具"}`
      : `Executing tool step ${valueToText(event.step)}: ${event.display_name ?? event.tool_key ?? "tool"}`;
  }
  if (event.type === "tool_workflow_step_skipped") {
    return isChinese
      ? `跳过工具步骤 ${valueToText(event.step)}：${event.reason ? traceReason(event.reason, uiLanguage, event.budget?.tool_calls_used) : "重复或无效调用"}`
      : `Skipped tool step ${valueToText(event.step)}: ${event.reason ? traceReason(event.reason, uiLanguage, event.budget?.tool_calls_used) : "duplicate or invalid call"}`;
  }
  if (event.type === "tool_workflow_end") {
    return isChinese
      ? `工具工作流结束：返回 ${valueToText(event.sources_count)} 个来源，耗时 ${valueToText(event.elapsed_ms)}ms`
      : `Tool workflow finished: ${valueToText(event.sources_count)} source(s), ${valueToText(event.elapsed_ms)}ms`;
  }
  if (event.type === "tool_call_start") {
    return isChinese
      ? `开始调用 ${event.display_name ?? event.tool_key ?? "工具"}`
      : `Calling ${event.display_name ?? event.tool_key ?? "tool"}`;
  }
  if (event.type === "tool_call_end") {
    const elapsed = typeof event.elapsed_ms === "number" ? `${event.elapsed_ms}ms` : "-";
    const count = typeof event.sources_count === "number" ? event.sources_count : 0;
    return isChinese
      ? `${event.display_name ?? event.tool_key ?? "工具"} 调用完成，耗时 ${elapsed}，返回 ${count} 个来源`
      : `${event.display_name ?? event.tool_key ?? "Tool"} finished in ${elapsed}, ${count} source(s)`;
  }
  if (event.type === "tool_call_error") {
    const elapsed = typeof event.elapsed_ms === "number" ? `${event.elapsed_ms}ms` : "-";
    return isChinese
      ? `${event.display_name ?? event.tool_key ?? "工具"} 调用失败，耗时 ${elapsed}：${event.error ?? "未知错误"}`
      : `${event.display_name ?? event.tool_key ?? "Tool"} failed in ${elapsed}: ${event.error ?? "unknown error"}`;
  }
  if (event.type === "tool_call_fallback") {
    return isChinese
      ? `工具回退：${event.from_tool_key ?? "原工具"} -> ${event.to_tool_key ?? "备用工具"}`
      : `Tool fallback: ${event.from_tool_key ?? "primary"} -> ${event.to_tool_key ?? "fallback"}`;
  }
  return isChinese ? "工具执行记录" : "Tool activity";
}

function toolEventDetails(event: ToolTraceEvent, uiLanguage: UILanguage) {
  const isChinese = uiLanguage === "zh-CN";
  const rows: Array<[string, unknown]> = [];
  if (event.type === "tool_agent_terminal") {
    const cards = toolRunCards({ tool_run_budget: {
      ...event.budget,
      terminal_reason: event.reason ?? event.budget?.terminal_reason,
      next_action: event.next_action ?? event.budget?.next_action,
    } }, uiLanguage);
    for (const card of cards) rows.push([card.label, card.value]);
  } else if (event.reason && event.type !== "tool_workflow_step_skipped" && event.decision !== "replan") {
    rows.push([isChinese ? "原因" : "Reason", traceReason(event.reason, uiLanguage, event.budget?.tool_calls_used)]);
  }
  if (event.planner) {
    rows.push([isChinese ? "规划器" : "Planner", event.planner]);
  }
  if (event.strategy) {
    rows.push([isChinese ? "策略" : "Strategy", event.strategy]);
  }
  if (event.candidates !== undefined) {
    rows.push([isChinese ? "候选工具" : "Candidates", event.candidates]);
  }
  if (event.selected_count !== undefined) {
    rows.push([isChinese ? "候选数量" : "Candidate count", event.selected_count]);
  }
  if (event.step !== undefined) {
    rows.push([isChinese ? "步骤" : "Step", event.step]);
  }
  if (event.workflow) {
    rows.push([isChinese ? "工作流" : "Workflow", event.workflow]);
  }
  if (event.risk_level) {
    rows.push([isChinese ? "风险等级" : "Risk", event.risk_level]);
  }
  if (event.run_id) {
    rows.push(["Agent Run", event.run_id]);
  }
  if (event.approval_id) {
    rows.push([isChinese ? "审批 ID" : "Approval ID", event.approval_id]);
  }
  if (event.file_name) {
    rows.push([isChinese ? "文件" : "File", event.file_name]);
  }
  if (event.diff_text) {
    rows.push(["Diff", event.diff_text]);
  }
  if (typeof event.read_only === "boolean") {
    rows.push([isChinese ? "只读工具" : "Read only", event.read_only ? (isChinese ? "是" : "yes") : isChinese ? "否" : "no"]);
  }
  if (event.credential_source) {
    rows.push([isChinese ? "凭据来源" : "Credential source", event.credential_source]);
  }
  if (event.original_query || event.rewritten_query) {
    rows.push([isChinese ? "原问题" : "Original query", event.original_query]);
    rows.push([isChinese ? "改写后" : "Rewritten query", event.rewritten_query]);
  }
  if (event.raw_arguments !== undefined) {
    rows.push([isChinese ? "原始参数" : "Raw args", event.raw_arguments]);
  }
  if (event.normalized_arguments !== undefined) {
    rows.push([isChinese ? "归一化参数" : "Normalized args", event.normalized_arguments]);
  }
  if (event.arguments !== undefined) {
    rows.push([isChinese ? "调用参数" : "Arguments", event.arguments]);
  }
  if (event.adapter !== undefined) {
    rows.push([isChinese ? "适配器" : "Adapter", event.adapter]);
  }
  if (event.raw_preview !== undefined) {
    rows.push([isChinese ? "LLM 原始输出" : "LLM output", event.raw_preview]);
  }
  return rows;
}

function ChatToolRunDetails({ runId, legacyRunId, english }: { runId?: string; legacyRunId?: string; english: boolean }) {
  const [result, setResult] = useState<{ status: string; steps: Array<{ id: string; tool_key: string; status: string; attempts: number }> } | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  async function refresh() {
    setLoading(true);
    setError("");
    try {
      const path = runId
        ? `/api/backend/chat/runs/${encodeURIComponent(runId)}/tool-invocations`
        : `/api/backend/agent-runtime/runs/${encodeURIComponent(legacyRunId ?? "")}`;
      const response = await fetch(path, { cache: "no-store" });
      if (!response.ok) throw new Error(english ? "Cannot read tool run" : "暂时无法读取工具运行记录");
      const snapshot = await response.json();
      setResult(runId ? snapshot : {
        status: snapshot.run.status,
        steps: snapshot.steps.filter((step: { sequence: number }) => step.sequence > 0),
      });
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "读取失败");
    } finally {
      setLoading(false);
    }
  }
  return <div className="mt-2 grid gap-1 break-words">
    <button type="button" disabled={loading} onClick={() => void refresh()} className="justify-self-start rounded-lg border border-[var(--hairline)] px-2 py-1 hover:bg-[var(--soft-bg)] disabled:opacity-50">
      {loading ? (english ? "Loading..." : "读取中…") : result ? (english ? "Refresh saved steps" : "刷新持久化步骤") : (english ? "View saved steps" : "查看持久化步骤")}
    </button>
    {error ? <p role="alert">{error}</p> : null}
    {result ? <><p>{english ? "Tool run" : "工具运行"}：{result.status}</p>
      <ul>{result.steps.map((step) => <li key={step.id}>{step.tool_key} · {step.status} · {english ? "Attempts" : "实际尝试"} {step.attempts}</li>)}</ul>
    </> : null}
  </div>;
}

function DurableHandoffActions({
  event,
  uiLanguage,
  projectId,
  conversationId,
  assistantMessageId,
  skillKey,
  onConversationMessagesChanged,
}: {
  event: ToolTraceEvent;
  uiLanguage: UILanguage;
  projectId: string | null;
  conversationId: string | null;
  assistantMessageId: string;
  skillKey: string | null;
  onConversationMessagesChanged?: (conversationId: string | null) => Promise<void>;
}) {
  const [state, setState] = useState<"idle" | "previewing" | "confirming" | "queued" | "error">("idle");
  const [preview, setPreview] = useState<{
    token: string;
    tools: Array<{ display_name: string; tool_key: string; depends_on: string[] }>;
    expires_at: string;
    existing_run_id?: string | null;
    existing_run_status?: string | null;
    existing_artifact_count?: number;
  } | null>(null);
  const [run, setRun] = useState<{
    id: string;
    status: string;
    current_step: number;
    max_steps: number;
    steps?: Array<{ tool_key: string; status: string; error_message?: string | null }>;
    artifacts?: Array<{ artifact_type: string; preview: string }>;
  } | null>(null);
  const [message, setMessage] = useState("");
  const plan = event.plan;
  const calls = plan?.calls ?? [];
  if (event.type !== "tool_plan" || !plan?.should_use_tools || calls.length === 0 || !projectId) {
    return null;
  }

  async function requestJson(path: string, init: RequestInit) {
    const response = await fetch(path, { ...init, cache: "no-store" });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = payload?.detail?.message || payload?.detail || `HTTP ${response.status}`;
      throw new Error(String(detail));
    }
    return payload;
  }

  async function createPreview() {
    setState("previewing");
    setMessage("");
    try {
      const payload = await requestJson("/api/backend/agent-runtime/tool-handoffs/preview", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          project_id: projectId,
          conversation_id: conversationId,
          assistant_message_id: assistantMessageId,
          skill_key: skillKey,
          calls: calls.map((call, index) => ({
            call_id: call.call_id || `step-${index + 1}`,
            tool_key: call.tool_key,
            arguments: call.arguments || {},
            depends_on: call.depends_on || [],
            result_bindings: call.result_bindings || [],
          })),
        }),
      });
      setPreview({
        token: payload.handoff_token,
        tools: payload.tool_calls || [],
        expires_at: payload.expires_at,
        existing_run_id: payload.existing_run_id,
        existing_run_status: payload.existing_run_status,
        existing_artifact_count: payload.existing_artifact_count || 0,
      });
      setState("idle");
    } catch (error) {
      setState("error");
      setMessage(error instanceof Error ? error.message : "无法生成可恢复任务预览");
    }
  }

  async function confirmPreview() {
    if (!preview) return;
    setState("confirming");
    setMessage("");
    try {
      const payload = await requestJson("/api/backend/agent-runtime/tool-handoffs/confirm", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ handoff_token: preview.token }),
      });
      // confirm 返回运行摘要；紧接着读取快照，复用已有 Run 时也能立即
      // 展示 Artifact 和每个 Step，而不是要求用户再手动刷新一次。
      const snapshot = await requestJson(`/api/backend/agent-runtime/runs/${encodeURIComponent(payload.id)}`, {
        method: "GET",
      });
      setRun({
        ...snapshot.run,
        steps: snapshot.steps || [],
        artifacts: snapshot.artifacts || [],
      });
      setState("queued");
      setPreview(null);
      if (
        onConversationMessagesChanged &&
        conversationId &&
        ["succeeded", "failed", "dead_letter", "cancelled"].includes(snapshot.run?.status)
      ) {
        await onConversationMessagesChanged(conversationId);
      }
    } catch (error) {
      setState("error");
      setMessage(error instanceof Error ? error.message : "无法确认可恢复任务");
    }
  }

  async function refreshRun() {
    if (!run) return;
    try {
      const payload = await requestJson(`/api/backend/agent-runtime/runs/${encodeURIComponent(run.id)}`, {
        method: "GET",
      });
      setRun({
        ...payload.run,
        steps: payload.steps || [],
        artifacts: payload.artifacts || [],
      });
      if (
        onConversationMessagesChanged &&
        conversationId &&
        ["succeeded", "failed", "dead_letter", "cancelled"].includes(payload.run?.status)
      ) {
        await onConversationMessagesChanged(conversationId);
      }
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "无法读取任务状态");
    }
  }

  return (
    <div className="mt-2 rounded-lg border border-[var(--hairline)] bg-[var(--soft-bg)] p-2">
      {plan?.execution_mode === "durable_candidate" ? (
        <p className="mb-2 text-[11px] leading-4 text-[var(--ink-strong)]">
          {uiLanguage === "zh-CN" ? "Planner 建议：这组步骤适合可恢复任务。" : "Planner suggestion: these steps may suit a durable task."}
          {plan.execution_reason ? ` ${plan.execution_reason}` : ""}
        </p>
      ) : null}
      <p className="mb-2 text-[10px] leading-4 text-[var(--ink-soft)]">
        {uiLanguage === "zh-CN"
          ? "本轮 Chat 工具步骤已持久化保存。下方可预览独立后台重执行，只接受低风险只读步骤；已有成功后台任务会复用结果，失败后需再次确认才重试查询。"
          : "Chat tool steps are persisted. You may preview a separate low-risk, read-only background execution below; successful background plans reuse results, while failed plans need confirmation to retry."}
      </p>
      {!preview && !run && state !== "error" ? (
        <button
          type="button"
          onClick={() => void createPreview()}
          disabled={state === "previewing" || state === "confirming"}
          className="rounded-full border border-[var(--accent-strong)] px-3 py-1 text-[10px] text-[var(--accent-strong)] disabled:opacity-50"
        >
          {state === "previewing" ? "正在生成预览…" : uiLanguage === "zh-CN" ? "预览后台重执行" : "Preview durable rerun"}
        </button>
      ) : null}
      {preview ? (
        <div className="grid gap-2">
          <div className="text-[11px] font-medium text-[var(--ink-strong)]">将执行的只读步骤</div>
          <div className="text-[10px] leading-4 text-[var(--ink-soft)]">
            {preview.tools.map((tool) => tool.display_name || tool.tool_key).join("、")}
          </div>
          {preview.existing_run_id ? (
            <div className="rounded-md border border-[var(--hairline)] bg-[var(--control-bg)] p-2 text-[10px] leading-4 text-[var(--ink-soft)]">
              {preview.existing_run_status === "succeeded"
                ? `发现同一计划已完成（Run ${preview.existing_run_id}，已有 ${preview.existing_artifact_count || 0} 个结果）。确认后只复用已有结果，不会重复调用工具。`
                : `发现同一计划已有 Run（${preview.existing_run_status || "unknown"}）。排队或运行中的任务会复用；失败任务需要再次确认才会重试。`}
            </div>
          ) : null}
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => void confirmPreview()}
              disabled={state === "confirming"}
              className="rounded-full bg-[var(--accent-strong)] px-3 py-1 text-[10px] text-white disabled:opacity-50"
            >
              {state === "confirming"
                ? "正在确认…"
                : preview.existing_run_status === "succeeded"
                  ? "查看已有结果"
                  : preview.existing_run_id
                    ? "确认复用 / 重试"
                    : "确认并后台执行"}
            </button>
            <button type="button" onClick={() => setPreview(null)} className="rounded-full border px-3 py-1 text-[10px]">
              取消
            </button>
          </div>
        </div>
      ) : null}
      {run ? (
        <div className="grid gap-2 text-[10px] text-[var(--ink-soft)]">
          <div className="flex flex-wrap items-center gap-2">
            <span>Durable Run：{run.status}</span>
            <span>步骤 {run.current_step}/{run.max_steps}</span>
            <button type="button" onClick={() => void refreshRun()} className="rounded-full border px-2 py-1">
              刷新状态
            </button>
          </div>
          {run.steps && run.steps.length > 0 ? (
            <div className="grid gap-1">
              {run.steps.map((step) => (
                <div key={`${step.tool_key}-${step.status}`} className="flex flex-wrap gap-2">
                  <span>{step.tool_key}</span>
                  <span>{step.status}</span>
                  {step.error_message ? <span className="text-[var(--danger-text)]">{step.error_message}</span> : null}
                </div>
              ))}
            </div>
          ) : null}
          {run.artifacts && run.artifacts.length > 0 ? (
            <div className="rounded-md border border-[var(--hairline)] bg-[var(--control-bg)] p-2">
              {run.artifacts.map((artifact, index) => (
                <div key={`${artifact.artifact_type}-${index}`} className="whitespace-pre-wrap leading-4">
                  {artifact.preview}
                </div>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
      {message ? <p className="mt-1 text-[10px] text-[var(--danger-text)]">{message}</p> : null}
    </div>
  );
}

function ApprovalActions({ event, uiLanguage }: { event: ToolTraceEvent; uiLanguage: UILanguage }) {
  const [state, setState] = useState<"loading" | "pending" | "working" | "applied" | "rejected" | "expired" | "error">("loading");
  const [message, setMessage] = useState("");
  const approvalId = typeof event.approval_id === "string" ? event.approval_id : "";
  const active = event.type === "tool_confirmation_required" && Boolean(approvalId) && event.status === "waiting_approval";
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    // 按审批ID读取数据库当前状态，不把历史Trace里的waiting_approval当作事实。
    void fetch(`/api/backend/agent-runtime/approvals/${encodeURIComponent(approvalId)}`, {
      cache: "no-store", signal: controller.signal,
    }).then(async (response) => {
      if (!response.ok) throw new Error("approval_status_unavailable");
      const approval = await response.json();
      if (controller.signal.aborted) return;
      const status = approval.status === "consumed" ? "applied"
        : approval.status === "rejected" ? "rejected"
        : approval.status === "pending" && Date.parse(approval.expires_at) > Date.now() ? "pending" : "expired";
      setState((current) => current === "working" ? current : status);
    }).catch(() => {
      if (!controller.signal.aborted) setState("error");
    });
    return () => controller.abort();
  }, [active, approvalId]);
  if (!active) {
    return null;
  }

  async function request(path: string, init?: RequestInit) {
    const response = await fetch(path, { ...init, cache: "no-store" });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = payload?.detail?.message || payload?.detail || `HTTP ${response.status}`;
      throw new Error(String(detail));
    }
    return payload;
  }

  async function approve() {
    setState("working");
    setMessage("");
    try {
      const challenge = await request(`/api/backend/agent-runtime/approvals/${approvalId}/challenge`, {
        method: "POST",
      });
      await request(`/api/backend/agent-runtime/approvals/${approvalId}/apply`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ approval_token: challenge.approval_token, expected_state_version: challenge.state_version }),
      });
      setState("applied");
      setMessage(uiLanguage === "zh-CN" ? "已通过版本 CAS 应用修改" : "Edit applied with revision CAS");
    } catch (error) {
      setState("error");
      setMessage(error instanceof Error ? error.message : "Approval failed");
    }
  }

  async function reject() {
    setState("working");
    setMessage("");
    try {
      await request(`/api/backend/agent-runtime/approvals/${approvalId}/reject`, { method: "POST" });
      setState("rejected");
      setMessage(uiLanguage === "zh-CN" ? "已拒绝修改" : "Edit rejected");
    } catch (error) {
      setState("error");
      setMessage(error instanceof Error ? error.message : "Rejection failed");
    }
  }

  return (
    <div className="mt-2 rounded-lg border border-[var(--hairline)] bg-[var(--soft-bg)] p-2">
      {state === "loading" ? <p className="text-[10px]">{uiLanguage === "zh-CN" ? "正在核对审批状态…" : "Checking approval…"}</p> : null}
      {state === "pending" || state === "working" ? (
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            disabled={state === "working"}
            onClick={() => void approve()}
            className="rounded-full bg-[var(--accent-strong)] px-3 py-1 text-[10px] text-white disabled:opacity-50"
          >
            {uiLanguage === "zh-CN" ? "确认并应用 Diff" : "Approve and apply"}
          </button>
          <button
            type="button"
            disabled={state === "working"}
            onClick={() => void reject()}
            className="rounded-full border border-[var(--hairline)] px-3 py-1 text-[10px] disabled:opacity-50"
          >
            {uiLanguage === "zh-CN" ? "拒绝" : "Reject"}
          </button>
        </div>
      ) : null}
      {message || state === "applied" || state === "rejected" || state === "expired" || state === "error" ? (
        <p className={`mt-1 text-[10px] ${state === "error" ? "text-[var(--danger-text)]" : ""}`}>
          {message || (state === "applied" ? (uiLanguage === "zh-CN" ? "已通过版本 CAS 应用修改" : "Edit applied with revision CAS")
            : state === "rejected" ? (uiLanguage === "zh-CN" ? "已拒绝修改" : "Edit rejected")
            : state === "expired" ? (uiLanguage === "zh-CN" ? "审批已失效，请重新查看任务" : "Approval expired; review the task")
            : (uiLanguage === "zh-CN" ? "无法核对审批状态，请刷新后重试" : "Cannot check approval; reload to retry"))}
        </p>
      ) : null}
    </div>
  );
}

// 保留每个调用的定位锚点，只有打开详情时才展开和序列化参数。
const EventDetails = memo(function EventDetails({ event, language }: { event: ToolTraceEvent; language: UILanguage }) {
  const [open, setOpen] = useState(false);
  const rows = toolEventDetails(event, language);
  if (!rows.length) return null;
  return (
    <details className="mt-1" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary className="w-fit cursor-pointer text-xs text-[var(--ink-muted)]">
        {language === "zh-CN" ? "查看详情" : "Details"}
      </summary>
      {open && (
        <div className="mt-2 grid grid-cols-1 gap-2 rounded-lg bg-[var(--soft-bg)] p-3">
          {rows.map(([label, value]) => (
            <div key={label} className="grid min-w-0 grid-cols-1 gap-1">
              <div className="text-xs font-medium">{label}</div>
              <pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded-md bg-[var(--control-bg)] p-2 text-xs leading-5 text-[var(--ink-strong)]">
                {valueToText(value)}
              </pre>
            </div>
          ))}
        </div>
      )}
    </details>
  );
});

export function ToolTracePanel({
  events,
  title,
  uiLanguage,
  projectId,
  conversationId,
  assistantMessageId,
  finalSources = [],
  openForApproval = false,
  onConversationMessagesChanged,
}: {
  events: ToolTraceEvent[];
  title: string;
  uiLanguage: UILanguage;
  projectId: string | null;
  conversationId: string | null;
  assistantMessageId: string;
  finalSources?: ExternalSource[];
  openForApproval?: boolean;
  onConversationMessagesChanged?: (conversationId: string | null) => Promise<void>;
}) {
  if (events.length === 0) {
    return null;
  }
  const activatedSkill = events.find((event) => event.type === "skill_activation");
  const traceSkillKey = typeof activatedSkill?.skill_key === "string" ? activatedSkill.skill_key : null;
  const sourceTargets = new Map<string, string>();
  for (const source of finalSources) {
    const callId = source.metadata?.call_id;
    if (typeof callId === "string" && source.citation_label && !sourceTargets.has(callId)) {
      sourceTargets.set(callId, `#${citationAnchorId(assistantMessageId, source.citation_label)}`);
    }
  }

  return (
    <details open={openForApproval || undefined} className={`reasoning-panel ${styles.trace}`}>
      <summary className={styles.summary}>
        <ChevronRight size={15} className={styles.arrow} aria-hidden />
        <Wrench size={15} aria-hidden />{title} · {events.length}
      </summary>
      <ol className={styles.flow}>
        {events.map((event, index) => (
          <li
            key={toolEventKey(event, index)}
            id={event.call_id ? `tool-call-${event.call_id}` : undefined}
          >
            <ActivityMark status={event.type === "tool_call_end" ? event.status || "" : event.type} />
            <div className="flex flex-wrap items-center gap-2">
              <span>{formatToolEvent(event, uiLanguage)}</span>
              {event.call_id && sourceTargets.has(event.call_id) && (event.type === "tool_call_end" || event.type === "tool_call_error") ? (
                <a
                  href={sourceTargets.get(event.call_id)}
                  onClick={(click) => {
                    if (revealCitationTarget(sourceTargets.get(event.call_id!)!)) click.preventDefault();
                  }}
                  className="rounded-full bg-[var(--soft-bg)] px-2 py-0.5 text-[10px] text-[var(--ink-muted)] hover:text-[var(--accent-strong)]"
                >
                  {uiLanguage === "zh-CN" ? "看来源" : "Source"}
                </a>
              ) : null}
            </div>
            {event.type === "tool_persistence" && (event.chat_run_id || event.agent_run_id) ? (
              <ChatToolRunDetails key={event.chat_run_id ?? event.agent_run_id} runId={event.chat_run_id}
                legacyRunId={event.agent_run_id} english={uiLanguage !== "zh-CN"} />
            ) : null}
            <EventDetails event={event} language={uiLanguage} />
            <DurableHandoffActions
              event={event}
              uiLanguage={uiLanguage}
              projectId={projectId}
              conversationId={conversationId}
              assistantMessageId={assistantMessageId}
              skillKey={traceSkillKey}
              onConversationMessagesChanged={onConversationMessagesChanged}
            />
            <ApprovalActions event={event} uiLanguage={uiLanguage} />
            {(event.type === 'sandbox_confirmation_required' || event.type === 'tool_execution_pending') && typeof event.job_id === 'string' ? (
              <a className="mt-2 inline-block rounded-lg border px-3 py-2 text-xs" href={`/plugins?job=${encodeURIComponent(event.job_id)}`}>
                {event.status === "awaiting_approval" ? "查看并批准沙箱任务" : "查看已授权的沙箱任务"}
              </a>
            ) : null}
          </li>
        ))}
      </ol>
    </details>
  );
}
