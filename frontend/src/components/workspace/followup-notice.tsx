"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { request } from "@/lib/assistant";
import { query, taskLink } from "@/lib/workspace";

export function FollowupNotice({ project, english }: { project: string; english: boolean }) {
  const [href, show] = useState<string>();
  useEffect(() => {
    let pending: AbortController | undefined;
    async function refresh() {
      pending?.abort();
      if (document.hidden) return;
      const controller = new AbortController();
      pending = controller;
      try {
        const { items } = await request<{ items: { task_id: string; run_id: string }[] }>(
          "workspace/followups?" + query({ project_id: project, limit: "1" }), undefined, "GET", controller.signal,
        );
        if (controller.signal.aborted) return;
        const item = items[0];
        show(item && taskLink("schedules", project, { schedule: item.task_id, run: item.run_id }));
      } catch {
        if (!controller.signal.aborted) show(undefined);
      }
    }
    void refresh();
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      pending?.abort();
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [project]);
  return href ? (
    <Link href={href} prefetch={false} className="mt-1 self-center rounded-full bg-[var(--soft-bg)] px-3 py-1 text-xs font-medium text-[var(--accent-strong)]">
      {english ? "Suggestion to review →" : "有待看建议 →"}
    </Link>
  ) : null;
}
