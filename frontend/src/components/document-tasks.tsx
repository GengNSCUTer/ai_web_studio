"use client";

import Link from "next/link";
import { useState } from "react";
import { MessageMarkdown } from "@/components/message-markdown";

export type DocumentTask = { id: string; project_id: string; conversation_id: string | null; file_name: string;
  status: string; current_step: number; generation_status: string; workspace_save_status: string;
  completion?: { status: string; missing: string[]; assessment_stage: string } | null;
  steps: { id: string; stage: string; status: string; attempts: number; error_message: string | null }[];
  artifacts: { id: string; stage: string; preview: string; download_url: string | null }[];
};

async function request<T>(path: string): Promise<T> {
  const response = await fetch(`/api/backend${path}`);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "操作失败，请刷新状态。");
  return data as T;
}
const STAGES: Record<string, string> = { evidence: "取证", draft: "生成草稿", export: "导出", delivery: "保存到工作区（可选）" };
const SAVE_STATES: Record<string, string> = { planned: "未保存", waiting_approval: "等待保存确认", pending: "保存排队中", running: "正在保存", succeeded: "已保存", failed: "保存失败，仍可下载", dead_letter: "保存失败，待处理", cancelled: "保存已取消，仍可下载" };

export function DocumentTasks({ initialTasks, initialRunId, embedded = false }: { embedded?: boolean; initialTasks: DocumentTask[]; initialRunId: string | null }) {
  const [selectedId, setSelectedId] = useState(initialRunId ?? initialTasks[0]?.id ?? null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<string | null>(null);
  const selected = initialTasks.find((x) => x.id === selectedId);
  async function act(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true); setError("");
    try { await action(); } catch (e) { setError(e instanceof Error ? e.message : "操作失败"); }
    finally { setBusy(false); }
  }

  return <main className="min-h-screen bg-[var(--page-bg)] px-4 py-8 text-[var(--ink-strong)]">
    <div className="mx-auto max-w-6xl space-y-5">
      <header className="flex flex-wrap items-center justify-between gap-3"><div><h1 className="text-2xl font-semibold">任务产物</h1>
        <p className="mt-2 text-sm text-[var(--ink-muted)]">查看历史文档的预览和导出文件。新产物请在对应聊天中查看。</p></div>
        {!embedded && <nav className="flex gap-4 text-sm"><Link href="/chat">问答台</Link><Link href="/plugins">插件中心</Link><Link href="/tasks">工具任务</Link></nav>}</header>
      {error ? <p role="alert" className="rounded-xl bg-red-50 p-3 text-sm text-red-800">{error}</p> : null}
      <div className="grid gap-5 md:grid-cols-[240px_minmax(0,1fr)]"><aside className="space-y-2">
        {initialTasks.map((t) => <button key={t.id} className={`block w-full break-words rounded-xl border p-3 text-left text-sm ${selectedId === t.id ? "border-[var(--accent-strong)]" : "border-[var(--hairline)]"}`} onClick={() => { setSelectedId(t.id); setPreview(null); }}>
          {t.file_name}<span className="mt-1 block text-xs text-[var(--ink-muted)]">{t.generation_status === "succeeded" ? "文档已生成" : t.status} · {SAVE_STATES[t.workspace_save_status] || t.workspace_save_status}</span></button>)}</aside>
        <section className="min-w-0 rounded-2xl border border-[var(--hairline)] p-4">
          {selected ? <><h2 className="font-semibold">{selected.file_name}</h2>
            <p className="mt-2 text-sm">文档：{selected.generation_status === "succeeded" ? "已生成，可预览下载" : selected.generation_status}</p>
            <p className="mt-1 text-sm">工作区：{SAVE_STATES[selected.workspace_save_status] || selected.workspace_save_status}</p>
            {selected.completion ? <p className="mt-2 break-words text-sm text-[var(--ink-muted)]">
              {selected.completion.status === "complete" ? selected.completion.assessment_stage === "after_document_export" ? "交付检查通过：章节、来源清单与导出文件已核对。" : "草稿结构检查通过，等待导出检查。" : `交付检查未通过：${selected.completion.missing.join("、")}`}
            </p> : null}
            <div className="mt-4 grid gap-2 sm:grid-cols-2">{selected.steps.map((s) => <div key={s.id} className="rounded-xl bg-[var(--soft-bg)] p-3 text-sm"><p>{STAGES[s.stage] || s.stage} · {s.status}</p>
              <p className="mt-1 text-xs">尝试 {s.attempts} 次</p>{s.error_message ? <p className="mt-1 break-words text-xs text-red-800">{s.error_message}</p> : null}</div>)}</div>
            <div className="mt-5 space-y-3">{selected.artifacts.map((a) => <article key={a.id} className="rounded-xl border border-[var(--hairline)] p-3 text-sm"><p>{a.stage.replace("document_", "")} · 已保存产物</p>
              <p className="mt-1 line-clamp-3 whitespace-pre-wrap break-words text-xs text-[var(--ink-muted)]">{a.preview}</p>
              <div className="mt-2 flex gap-3"><button className="text-[var(--accent-strong)]" disabled={busy} onClick={() => void act(async () => {
                const result = await request<{ content: { text?: string; sources?: { title: string; content: string }[]; file_name?: string } }>(`/document-tasks/${selected.id}/artifacts/${a.id}`);
                setPreview(result.content.text || result.content.sources?.map((x) => `## ${x.title}\n\n${x.content}`).join("\n\n") || result.content.file_name || "阶段结果已保存");
              })}>打开产物</button>{a.download_url ? <a href={a.download_url.replace(/^\/api\//, "/api/backend/")} className="text-[var(--accent-strong)]">下载导出文件</a> : null}</div></article>)}</div>
            {preview ? <div className="mt-5 max-h-[560px] overflow-auto rounded-xl bg-[var(--soft-bg)] p-4"><MessageMarkdown content={preview} /></div> : null}
          </> : <p className="text-sm text-[var(--ink-muted)]">从左侧选择历史任务，查看已生成的产物。</p>}
        </section></div>
    </div></main>;
}
