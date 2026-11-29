"use client";

import Link from "next/link";
import { useState } from "react";

import type { ExternalSource } from "@/lib/types";

function sourceMeta(source: ExternalSource, key: string) {
  const value = source.metadata?.[key];
  if (value === null || value === undefined) {
    return "";
  }
  return String(value).trim();
}

function sourceKindLabel(source: ExternalSource) {
  if (source.source_type === "mcp_resource") return "MCP资料";
  if (source.source_type === "durable_run") {
    return "后台任务";
  }
  if (source.source_type === "agent_artifact_file") return "文件产物";
  if (source.source_type === "document_task") return "文档任务";
  const tool = sourceMeta(source, "tool");
  if (source.source_type === "knowledge") {
    return "知识库";
  }
  if (source.source_type === "weather") {
    return "天气";
  }
  if (tool.includes("route")) {
    return "路线";
  }
  if (tool.includes("poi")) {
    return "地点";
  }
  if (tool.includes("district")) {
    return "行政区";
  }
  if (source.source_type === "map") {
    return "地图";
  }
  return "网页";
}

type ExternalSourceCardProps = {
  source: ExternalSource;
  index: number;
  sourceId?: string;
  canSaveArtifact?: boolean;
  onOpenKnowledgeSource?: (source: ExternalSource) => void;
};

export function ExternalSourceCard({
  source,
  index,
  sourceId,
  canSaveArtifact = false,
  onOpenKnowledgeSource,
}: ExternalSourceCardProps) {
  const label = source.citation_label ?? `[${index + 1}]`;
  const providerLabel = source.provider;
  const kindLabel = sourceKindLabel(source);
  const weather = sourceMeta(source, "weather");
  const temperature = sourceMeta(source, "temperature");
  const humidity = sourceMeta(source, "humidity");
  const windDirection = sourceMeta(source, "winddirection");
  const windPower = sourceMeta(source, "windpower");
  const reportTime = sourceMeta(source, "reporttime");
  const address = sourceMeta(source, "address") || sourceMeta(source, "formatted_address");
  const distance = sourceMeta(source, "distance");
  const mapType = sourceMeta(source, "type");
  const origin = sourceMeta(source, "origin");
  const destination = sourceMeta(source, "destination");
  const domain = sourceMeta(source, "domain");
  const knowledgeBaseName = sourceMeta(source, "knowledge_base_name");
  const knowledgeBaseId = sourceMeta(source, "knowledge_base_id");
  const documentId = sourceMeta(source, "document_id");
  const fileName = sourceMeta(source, "file_name");
  const chunkIndex = sourceMeta(source, "chunk_index");
  const rankSource = sourceMeta(source, "rank_source");
  const rerankScore = sourceMeta(source, "rerank_score");
  const vectorScore = sourceMeta(source, "vector_score");
  const toolDisplayName = sourceMeta(source, "tool_display_name");
  const callId = sourceMeta(source, "call_id");
  const contentPreview = source.display_text;
  const runId = ["durable_run", "document_task"].includes(source.source_type) ? sourceMeta(source, "run_id") : "";
  const artifactId = source.source_type === "agent_artifact_file" ? sourceMeta(source, "artifact_id") : "";
  const artifactHref = /^[0-9a-f-]{36}$/i.test(artifactId)
    ? `/api/backend/artifacts/${encodeURIComponent(artifactId)}/download`
    : null;
  const runHref = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(runId)
    ? `/tasks?${source.source_type === "document_task" ? "view=artifacts&" : ""}run=${encodeURIComponent(runId)}`
    : null;

  const cardBody =
    source.source_type === "knowledge" ? (
      <div className="mt-2 grid gap-1.5">
        <div>知识库：{knowledgeBaseName || "未知"}</div>
        {fileName ? <div>文档：{fileName}</div> : null}
        <div>
          Chunk：{chunkIndex || "--"}；排序：{rankSource || "--"}；分数：
          {rerankScore && rerankScore !== "None" ? rerankScore : vectorScore || source.score?.toFixed(4) || "--"}
        </div>
        <div className="line-clamp-3 leading-5">{contentPreview}</div>
      </div>
    ) : source.source_type === "mcp_resource" ? (
      <div className="mt-2 grid gap-1.5">
        <div>服务：{sourceMeta(source, "mcp_resource_server_name")}</div>
        <div className="break-all">资源：{sourceMeta(source, "resource_uri")}</div>
        <details><summary className="cursor-pointer">查看本轮使用的正文</summary>
          <pre className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap break-words font-sans">{contentPreview}</pre>
        </details>
      </div>
    ) : source.source_type === "weather" ? (
      <div className="mt-2 grid gap-1.5 sm:grid-cols-2">
        <div>天气：{weather || "未知"}</div>
        <div>气温：{temperature ? `${temperature}°C` : "未知"}</div>
        <div>湿度：{humidity ? `${humidity}%` : "未知"}</div>
        <div>
          风力：{windDirection || "未知"} {windPower || ""}
        </div>
        <div className="sm:col-span-2">发布时间：{reportTime || "未知"}</div>
      </div>
    ) : source.source_type === "map" ? (
      <div className="mt-2 grid gap-1.5">
        {origin || destination ? (
          <div>
            路线：{origin || "起点"} {"->"} {destination || "终点"}
          </div>
        ) : null}
        {address ? <div>地址：{address}</div> : null}
        {mapType ? <div>类型：{mapType}</div> : null}
        {distance ? <div>距离：{distance}</div> : null}
        <div className="line-clamp-3 leading-5">{contentPreview}</div>
      </div>
    ) : (
      <div className="mt-2 grid gap-1.5">
        {domain ? <div>域名：{domain}</div> : null}
        <div className="line-clamp-3 leading-5">{contentPreview}</div>
      </div>
    );

  return (
    <div
      id={sourceId}
      tabIndex={-1}
      className="rounded-xl border border-[var(--hairline)] bg-[var(--control-bg)] px-3 py-2 text-xs text-[var(--ink-soft)] transition hover:border-[var(--accent-strong)]"
    >
      <div className="flex items-center justify-between gap-3">
        <span className="font-medium text-[var(--ink-strong)]">
          {label} {source.title}
        </span>
        <span className="flex shrink-0 items-center gap-1.5">
          <span className="rounded-full bg-[var(--soft-bg)] px-2 py-0.5 text-[10px] text-[var(--ink-soft)]">
            {kindLabel}
          </span>
          <span className="rounded-full bg-[var(--soft-bg)] px-2 py-0.5 text-[10px] text-[var(--ink-soft)]">
            {providerLabel}
          </span>
        </span>
      </div>
      {cardBody}
      {source.metadata?.citation_body_truncated === true ? (
        <p className="mt-2 text-[var(--ink-muted)]">此来源为预算治理后的节选，未向模型提供完整原文。</p>
      ) : null}
      <div className="mt-2 flex flex-wrap gap-2">
        {artifactHref ? <a href={artifactHref} download className="text-[var(--accent-strong)] hover:underline">下载文件</a> : null}
        {runHref ? <Link href={runHref} className="text-[var(--accent-strong)] hover:underline">查看任务详情</Link> : null}
        {toolDisplayName ? (
          <span className="rounded-full bg-[var(--soft-bg)] px-2 py-0.5 text-[10px] text-[var(--ink-muted)]">
            工具：{toolDisplayName}
          </span>
        ) : null}
        {callId ? (
          <a
            href={`#tool-call-${callId}`}
            className="rounded-full bg-[var(--soft-bg)] px-2 py-0.5 text-[10px] text-[var(--ink-muted)] hover:text-[var(--accent-strong)]"
          >
            跳到工具调用
          </a>
        ) : null}
        {source.source_type === "knowledge" && knowledgeBaseId && documentId && onOpenKnowledgeSource ? (
          <button
            type="button"
            onClick={() => onOpenKnowledgeSource(source)}
            className="rounded-full bg-[var(--soft-bg)] px-2 py-0.5 text-[10px] text-[var(--ink-muted)] transition hover:text-[var(--accent-strong)]"
          >
            定位片段
          </button>
        ) : null}
        {source.url ? (
          <a
            href={source.url}
            target="_blank"
            rel="noreferrer"
            className="rounded-full bg-[var(--soft-bg)] px-2 py-0.5 text-[10px] text-[var(--ink-muted)] hover:text-[var(--accent-strong)]"
          >
            打开来源
          </a>
        ) : null}
      </div>
      {artifactHref && canSaveArtifact ? <SaveArtifactButton artifactId={artifactId} /> : null}
      <details className="mt-2 rounded-lg border border-[var(--hairline)] bg-[var(--soft-bg)] px-2 py-1">
        <summary className="cursor-pointer select-none text-[10px] font-medium text-[var(--ink-strong)]">
          查看原始结果
        </summary>
        <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap rounded-md bg-[var(--control-bg)] p-2 text-[10px] leading-4 text-[var(--ink-strong)]">
          {JSON.stringify({ ...source, metadata: source.metadata ?? {} }, null, 2)}
        </pre>
      </details>
    </div>
  );
}


async function requestApproval<T>(path: string, body?: Record<string, unknown>): Promise<T> {
  const response = await fetch(`/api/backend${path}`, {
    method: "POST",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const result = await response.json();
  if (!response.ok) {
    throw new Error(typeof result.detail === "string" ? result.detail : result.detail?.message ?? "保存失败，请重试。");
  }
  return result as T;
}

function SaveArtifactButton({ artifactId }: { artifactId: string }) {
  const [phase, setPhase] = useState<"idle" | "confirm" | "saving" | "saved">("idle");
  const [error, setError] = useState("");

  async function confirmSave() {
    setPhase("saving");
    setError("");
    try {
      const approval = await requestApproval<{ approval_id: string; status: string }>(
        `/artifacts/${encodeURIComponent(artifactId)}/workspace-save`,
      );
      if (approval.status !== "consumed") {
        const path = `/agent-runtime/approvals/${encodeURIComponent(approval.approval_id)}`;
        const challenge = await requestApproval<{ approval_token: string; state_version: number }>(`${path}/challenge`);
        await requestApproval(`${path}/apply`, {
          approval_token: challenge.approval_token,
          expected_state_version: challenge.state_version,
        });
      }
      setPhase("saved");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "保存失败，请重试。");
      setPhase("confirm");
    }
  }

  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      {phase === "idle" ? (
        <button type="button" className="text-[var(--accent-strong)] hover:underline" onClick={() => setPhase("confirm")}>
          保存到工作区
        </button>
      ) : phase === "confirm" ? (
        <>
          <button type="button" className="text-[var(--accent-strong)] hover:underline" onClick={() => void confirmSave()}>
            确认创建工作区文件
          </button>
          <button type="button" onClick={() => { setError(""); setPhase("idle"); }}>取消</button>
        </>
      ) : (
        <span role="status">{phase === "saving" ? "正在保存文件…" : "已保存到工作区"}</span>
      )}
      {error ? <span role="alert" className="text-[var(--danger-text)]">{error}</span> : null}
    </div>
  );
}
