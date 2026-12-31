"use client";
import { RefreshCw } from "lucide-react";
import { useRouter } from "next/navigation";
import { useTransition } from "react";
import type { ProjectChoice } from "@/lib/assistant";
import { taskLink } from "@/lib/workspace";
export function Scope({
  project,
  projects,
  view,
}: {
  project: string;
  projects: ProjectChoice[];
  view: string;
}) {
  const router = useRouter();
  const [busy, start] = useTransition();
  const current = projects.find((p) => p.id === project);
  return (
    <div className="mb-5 flex flex-wrap items-center justify-between gap-3 text-sm">
      <select
        aria-label="筛选工作区"
        title={current?.name}
        value={project}
        onChange={(e) => router.push(taskLink(view, e.currentTarget.value))}
        className="min-w-0 w-[min(70%,16rem)] rounded-xl border border-[var(--control-border)] bg-[var(--control-bg)] px-3 py-2"
      >
        <option value="">全部工作区</option>
        <option value="none">无项目</option>
        {projects.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
          </option>
        ))}
        {project &&
          project !== "none" &&
          !projects.some((p) => p.id === project) && (
            <option value={project}>工作区不可用</option>
          )}
      </select>
      {view !== "tools" && (
        <button
          type="button"
          className="inline-flex items-center gap-2 rounded-lg border border-[var(--hairline)] px-3 py-2 text-[var(--ink-soft)] hover:bg-[var(--soft-bg)]"
          disabled={busy}
          onClick={() => start(() => router.refresh())}
        >
          <RefreshCw size={15} className={busy ? "animate-spin" : ""} aria-hidden />
          {busy ? "刷新中…" : "刷新"}
        </button>
      )}
      {current && current.name.length > 14 && (
        <small className="w-full break-all text-[var(--ink-muted)]">
          {current.name}
        </small>
      )}
    </div>
  );
}
